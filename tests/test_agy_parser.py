"""Golden tests over real ``agy`` stream-json captures.

Fixtures in ``tests/fixtures/agy_jsonl`` were captured from agy 1.5.31 (macOS, 2026-12-15)
with ``agy --output-format stream-json --disable-slash-commands ... --print=<prompt>`` and
sanitized: conversation ids, paths, and tool lists were replaced with placeholders.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from oauthpy import CommandExecutionError, EventKind, ProtocolError
from oauthpy.providers import agy as agy_mod


@pytest.fixture(autouse=True)
def fake_installed_agy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda _binary: "/usr/bin/agy")

    def blocked(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("test attempted a real agy subprocess")

    for name in ("run", "run_interactive", "stream_lines"):
        monkeypatch.setattr(agy_mod._subprocess, name, blocked)


def _replay(
    monkeypatch: pytest.MonkeyPatch, fixtures: Path, name: str, returncode: int = 0
) -> list[list[str]]:
    lines = (fixtures / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    stderr_file = fixtures / f"{name}.stderr.txt"
    stderr = stderr_file.read_text(encoding="utf-8") if stderr_file.exists() else ""
    calls: list[list[str]] = []

    async def fake_stream_lines(argv: list[str], **_kwargs: Any) -> AsyncIterator[str]:
        calls.append(list(argv))
        for line in lines:
            yield line
        if returncode != 0:
            raise CommandExecutionError(
                f"'agy' exited with code {returncode}", returncode=returncode, stderr=stderr
            )

    monkeypatch.setattr(agy_mod._subprocess, "stream_lines", fake_stream_lines)
    return calls


async def test_simple_message(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    _replay(monkeypatch, agy_fixtures_dir, "simple_message")
    result = await agy_mod.AgyProvider().run("p")
    assert result.text == "oauthpy-agy-smoke"
    assert result.transport == "agy-cli-jsonl"
    assert result.usage is not None
    assert (result.usage.input_tokens, result.usage.output_tokens) == (10350, 41)
    assert result.usage.total_tokens == 10391
    kinds = [event.kind for event in result.events]
    assert kinds.count(EventKind.DONE) == 1
    assert kinds[-1] is EventKind.DONE
    assert result.events[-1].raw["result"]["conversation_id"].startswith("00000000-")


async def test_streamed_deltas_join_to_response(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    _replay(monkeypatch, agy_fixtures_dir, "streamed_deltas")
    result = await agy_mod.AgyProvider().run("p")
    deltas = "".join(
        event.text for event in result.events if event.kind is EventKind.MESSAGE and event.text
    )
    assert deltas.rstrip("\n") == result.text
    assert result.text.startswith("1 2 3 ")
    assert result.text.endswith(" 299 300")


async def test_tool_calls_map_to_command_file_change_and_tool(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    _replay(monkeypatch, agy_fixtures_dir, "with_tool_calls")
    result = await agy_mod.AgyProvider().run("p")
    by_kind = {
        kind: [event.text for event in result.events if event.kind is kind]
        for kind in (EventKind.TOOL, EventKind.COMMAND, EventKind.FILE_CHANGE, EventKind.ERROR)
    }
    # One event per tool call, emitted when the step completes (not on the ACTIVE row).
    assert by_kind[EventKind.TOOL] == ["read_file"]
    assert by_kind[EventKind.COMMAND] == ["echo oauthpy-agy", "cat missing.txt"]
    assert by_kind[EventKind.FILE_CHANGE] == ["/work/out.txt"]
    # A command that exits non-zero is a completed tool call, not a tool error.
    assert by_kind[EventKind.ERROR] == []
    assert result.text == "done"


async def test_file_edits(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    _replay(monkeypatch, agy_fixtures_dir, "file_edits")
    result = await agy_mod.AgyProvider().run("p")
    file_changes = [event.text for event in result.events if event.kind is EventKind.FILE_CHANGE]
    assert file_changes == ["/work/hello.txt", "/outside/denied.txt"]
    commands = [event.text for event in result.events if event.kind is EventKind.COMMAND]
    assert commands == ["echo oauthpy-denied"]


async def test_structured_output(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    _replay(monkeypatch, agy_fixtures_dir, "structured_output")
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    result = await agy_mod.AgyProvider().run(
        "p", provider_options={"output_format": {"type": "json_schema", "schema": schema}}
    )
    assert result.text == '{"answer":"Four"}'


async def test_agent_error_exit_3(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    calls = _replay(monkeypatch, agy_fixtures_dir, "agent_error", returncode=3)
    seen: list[EventKind] = []
    with pytest.raises(ProtocolError) as excinfo:
        async for event in agy_mod.AgyProvider().stream(
            "p", provider_options={"max_retries": 2, "retry_backoff_s": 0, "retry_jitter_s": 0}
        ):
            seen.append(event.kind)
    assert "print timeout" in str(excinfo.value)
    assert EventKind.ERROR in seen
    assert EventKind.DONE not in seen
    assert len(calls) == 1


async def test_invalid_model_exit_1(
    monkeypatch: pytest.MonkeyPatch, agy_fixtures_dir: Path, clean_env: None
) -> None:
    calls = _replay(monkeypatch, agy_fixtures_dir, "invalid_model", returncode=1)
    seen: list[EventKind] = []
    with pytest.raises(ProtocolError) as excinfo:
        async for event in agy_mod.AgyProvider().stream(
            "p",
            model="oauthpy-no-such-model",
            provider_options={"max_retries": 2, "retry_backoff_s": 0, "retry_jitter_s": 0},
        ):
            seen.append(event.kind)
    # Startup failures arrive as a lone result row; it is held back, not yielded.
    assert seen == []
    assert "invalid model selection" in str(excinfo.value)
    assert len(calls) == 1
