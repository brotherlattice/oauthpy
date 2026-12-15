"""Tests for :class:`oauthpy.providers.agy.AgyProvider` with fully faked subprocesses."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from oauthpy import (
    AuthRequiredError,
    CommandExecutionError,
    EventKind,
    OauthPyError,
    ProtocolError,
    ProviderNotInstalledError,
    TimeoutExceededError,
)
from oauthpy._subprocess import CompletedProcess
from oauthpy.providers import agy as agy_mod

FIXTURES = Path(__file__).parent / "fixtures" / "agy_jsonl"
NO_BACKOFF = {"retry_backoff_s": 0, "retry_jitter_s": 0}


@pytest.fixture(autouse=True)
def no_real_agy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Every spawn must be faked explicitly: a real, signed-in agy may be installed."""

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    def blocked(name: str) -> Any:
        def _raise(*args: object, **_kwargs: object) -> Any:
            raise AssertionError(f"test attempted real {name} for {args[:1]!r}")

        return _raise

    for name in ("which", "run", "run_interactive", "stream_lines"):
        monkeypatch.setattr(agy_mod._subprocess, name, blocked(name))


def _installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda _binary: "/usr/bin/agy")


def _lines(name: str) -> list[str]:
    return (FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()


def _row(event: str, payload: dict[str, Any]) -> str:
    return json.dumps({"event": event, event: payload})


def _replay(
    monkeypatch: pytest.MonkeyPatch,
    *attempts: tuple[list[str], int, str],
) -> list[dict[str, Any]]:
    """Fake stream_lines: each call replays one attempt, yielding all lines, then failing.

    Mirrors the real helper, which raises CommandExecutionError only after stdout EOF.
    """

    calls: list[dict[str, Any]] = []

    async def fake_stream_lines(argv: list[str], **kwargs: Any) -> AsyncIterator[str]:
        lines, returncode, stderr = attempts[min(len(calls), len(attempts) - 1)]
        calls.append({"argv": list(argv), **kwargs})
        for line in lines:
            yield line
        if returncode != 0:
            raise CommandExecutionError(
                f"'agy' exited with code {returncode}", returncode=returncode, stderr=stderr
            )

    monkeypatch.setattr(agy_mod._subprocess, "stream_lines", fake_stream_lines)
    return calls


def _fake_status(
    monkeypatch: pytest.MonkeyPatch, *, returncode: int, stdout: str = "", stderr: str = ""
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def fake_run(argv: list[str], **kwargs: Any) -> CompletedProcess:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return CompletedProcess(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(agy_mod._subprocess, "run", fake_run)
    return captured


# --- auth_status -------------------------------------------------------------------------


async def test_auth_status_no_binary(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda _binary: None)
    status = await agy_mod.AgyProvider().auth_status()
    assert status.provider == "agy"
    assert status.installed is False
    assert status.authenticated is False
    assert status.mode == "unknown"
    assert status.details["reason"] == "binary_missing"
    assert status.details["binary"] == "agy"


async def test_auth_status_oauthpy_source_is_unsupported(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, tmp_path: Path
) -> None:
    _installed(monkeypatch)
    provider = agy_mod.AgyProvider(auth_source="oauthpy", oauthpy_home=tmp_path)
    status = await provider.auth_status()
    assert status.installed is True
    assert status.authenticated is False
    assert status.details["source"] == "oauthpy"
    assert status.details["reason"] == "isolated_auth_unsupported"
    assert status.details["provider_home"] == str(tmp_path / "agy")


@pytest.mark.parametrize("source", ["auto", "external"])
async def test_auth_status_signed_in_with_google_oauth_hides_email(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, source: str
) -> None:
    _installed(monkeypatch)
    captured = _fake_status(
        monkeypatch,
        returncode=0,
        stdout="Signed in as alice@example.com (Google OAuth).\n",
        stderr="Signed in as alice@example.com (Google OAuth).\n",
    )
    status = await agy_mod.AgyProvider(auth_source=source).auth_status()  # type: ignore[arg-type]
    assert captured["argv"] == ["/usr/bin/agy", "login", "--status"]
    assert captured["kwargs"]["timeout"] == 10.0
    assert captured["kwargs"]["env"] == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert status.installed is True
    assert status.authenticated is True
    assert status.mode == "oauth"
    assert status.details["auth_method"] == "google-oauth"
    assert status.details["exit_code"] == 0
    assert status.details["source"] == "external"
    assert status.details["requested_source"] == source
    assert status.details["reason"] == "authenticated"
    assert "alice" not in json.dumps(status.details)
    assert "alice" not in repr(status)


@pytest.mark.parametrize(
    ("line", "mode", "auth_method"),
    [
        ("Signed in via Gemini API key (GEMINI_API_KEY).", "api-key", "gemini-api-key"),
        ("Signed in via Application Default Credentials.", "cloud", "adc"),
        ("Signed in.", "unknown", "unknown"),
    ],
)
async def test_auth_status_other_auth_labels(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, line: str, mode: str, auth_method: str
) -> None:
    _installed(monkeypatch)
    _fake_status(monkeypatch, returncode=0, stdout=line)
    status = await agy_mod.AgyProvider().auth_status()
    assert status.authenticated is True
    assert status.mode == mode
    assert status.details["auth_method"] == auth_method


async def test_auth_status_signed_out(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)
    _fake_status(monkeypatch, returncode=1, stdout="Not signed in.\n")
    status = await agy_mod.AgyProvider().auth_status()
    assert status.authenticated is False
    assert status.mode == "unknown"
    assert status.details["exit_code"] == 1
    assert status.details["reason"] == "not_authenticated"


async def test_auth_status_unexpected_exit_code_is_status_failed(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    _fake_status(monkeypatch, returncode=2, stderr="flag provided but not defined: -status")
    status = await agy_mod.AgyProvider().auth_status()
    assert status.authenticated is False
    assert status.details["exit_code"] == 2
    assert status.details["reason"] == "status_failed"


@pytest.mark.parametrize(
    "error",
    [
        TimeoutExceededError("command timed out after 10.0s"),
        CommandExecutionError("failed to start agy for bob@example.com"),
    ],
)
async def test_auth_status_status_command_failure(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, error: Exception
) -> None:
    _installed(monkeypatch)

    async def fake_run(argv: list[str], **_kwargs: Any) -> CompletedProcess:
        raise error

    monkeypatch.setattr(agy_mod._subprocess, "run", fake_run)
    status = await agy_mod.AgyProvider().auth_status()
    assert status.installed is True
    assert status.authenticated is False
    assert status.details["reason"] == "status_failed"
    assert "bob@example.com" not in json.dumps(status.details)


async def test_available(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)
    _fake_status(monkeypatch, returncode=0, stdout="Signed in as a@b.io (Google OAuth).")
    assert await agy_mod.AgyProvider().available() is True
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda _binary: None)
    assert await agy_mod.AgyProvider().available() is False


# --- login -------------------------------------------------------------------------------


async def test_login_missing_binary_raises(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda _binary: None)
    with pytest.raises(ProviderNotInstalledError) as excinfo:
        await agy_mod.AgyProvider().login()
    assert "OAUTHPY_AGY_BINARY" in str(excinfo.value)
    assert "antigravity.google" in str(excinfo.value)


async def test_login_oauthpy_source_raises(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    with pytest.raises(OauthPyError) as excinfo:
        await agy_mod.AgyProvider(auth_source="oauthpy").login()
    assert not isinstance(excinfo.value, ProviderNotInstalledError)


@pytest.mark.parametrize("source", ["auto", "external"])
async def test_login_runs_agy_login(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, source: str
) -> None:
    _installed(monkeypatch)
    captured: dict[str, Any] = {}

    async def fake_run_interactive(argv: list[str], **kwargs: Any) -> CompletedProcess:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return CompletedProcess(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(agy_mod._subprocess, "run_interactive", fake_run_interactive)
    await agy_mod.AgyProvider(auth_source=source).login()  # type: ignore[arg-type]
    assert captured["argv"] == ["/usr/bin/agy", "login"]
    assert captured["kwargs"] == {"env": None, "timeout": None}


async def test_login_nonzero_exit_raises(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)

    async def fake_run_interactive(argv: list[str], **_kwargs: Any) -> CompletedProcess:
        return CompletedProcess(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(agy_mod._subprocess, "run_interactive", fake_run_interactive)
    with pytest.raises(CommandExecutionError) as excinfo:
        await agy_mod.AgyProvider().login()
    assert excinfo.value.returncode == 1
    assert "agy login" in str(excinfo.value)


# --- child env -----------------------------------------------------------------------------


def test_agy_env_adds_auto_update_opt_out_without_mutating_input(clean_env: None) -> None:
    caller_env = {"FOO": "1"}
    assert agy_mod._agy_env(caller_env) == {"FOO": "1", "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert caller_env == {"FOO": "1"}
    assert agy_mod._agy_env(None) == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def test_agy_env_keeps_explicit_caller_value(clean_env: None) -> None:
    env = {"AGY_CLI_DISABLE_AUTO_UPDATE": "false"}
    assert agy_mod._agy_env(env) == {"AGY_CLI_DISABLE_AUTO_UPDATE": "false"}


def test_agy_env_keeps_process_env_value(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", "0")
    assert agy_mod._agy_env(None) == {}


# --- argv ----------------------------------------------------------------------------------


async def test_run_default_argv_kwargs_and_result(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    result = await agy_mod.AgyProvider().run("say hi", cwd="/tmp/work")
    assert calls[0]["argv"] == [
        "agy",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--effort",
        "low",
        "--print=say hi",
    ]
    assert calls[0]["cwd"] == "/tmp/work"
    assert calls[0]["timeout"] is None
    assert calls[0]["env"] == {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert result.provider == "agy"
    assert result.transport == "agy-cli-jsonl"
    assert result.text == "oauthpy-agy-smoke"
    kinds = [event.kind for event in result.events]
    assert kinds.count(EventKind.DONE) == 1
    assert kinds[-1] is EventKind.DONE


async def test_model_disables_default_effort(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    result = await agy_mod.AgyProvider().run("p", model="gemini-4-neon-high")
    argv = calls[0]["argv"]
    assert argv[4:6] == ["--model", "gemini-4-neon-high"]
    assert "--effort" not in argv
    assert result.model == "gemini-4-neon-high"


async def test_explicit_effort_without_model(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run("p", provider_options={"reasoning_effort": "max"})
    argv = calls[0]["argv"]
    assert argv[argv.index("--effort") + 1] == "max"


async def test_model_and_effort_are_both_forwarded(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run(
        "p", model="gemini-4-neon-high", provider_options={"reasoning_effort": "low"}
    )
    argv = calls[0]["argv"]
    assert ["--model", "gemini-4-neon-high", "--effort", "low"] == argv[4:8]


@pytest.mark.parametrize("prompt", ["-h", "--help", "/review this", "multi\nline prompt"])
async def test_prompt_is_the_last_print_value(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, prompt: str
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run(prompt)
    argv = calls[0]["argv"]
    assert argv[-1] == f"--print={prompt}"
    assert "--disable-slash-commands" in argv


async def test_option_flags(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run(
        "p",
        provider_options={
            "mode": "plan",
            "dangerously_skip_permissions": True,
            "sandbox": True,
            "add_dir": ["/a", Path("/b")],
            "extra_argv": ["--conversation", "abc"],
        },
    )
    argv = calls[0]["argv"]
    assert argv[argv.index("--mode") + 1] == "plan"
    assert "--dangerously-skip-permissions" in argv
    assert "--sandbox" in argv
    add_dirs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--add-dir"]
    assert add_dirs == ["/a", os.fspath(Path("/b"))]  # native separators on Windows
    assert argv[-3:] == ["--conversation", "abc", "--print=p"]


async def test_false_flags_and_single_add_dir(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run(
        "p",
        provider_options={"dangerously_skip_permissions": False, "sandbox": False, "add_dir": "/x"},
    )
    argv = calls[0]["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert "--sandbox" not in argv
    assert argv[argv.index("--add-dir") + 1] == "/x"


async def test_retry_options_are_not_forwarded(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 1, **NO_BACKOFF})
    assert not any("retry" in arg for arg in calls[0]["argv"])


async def test_unknown_option_raises_without_spawning(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    with pytest.raises(ProtocolError) as excinfo:
        await agy_mod.AgyProvider().run("p", provider_options={"yolo": True})
    assert "yolo" in str(excinfo.value)
    assert "extra_argv" in str(excinfo.value)


async def test_json_schema_output_format(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, (_lines("structured_output"), 0, ""))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    result = await agy_mod.AgyProvider().run(
        "What is 2+2?",
        provider_options={"output_format": {"type": "json_schema", "schema": schema}},
    )
    argv = calls[0]["argv"]
    assert argv[argv.index("--json-schema") + 1] == json.dumps(schema, separators=(",", ":"))
    assert result.text == '{"answer":"Four"}'


@pytest.mark.parametrize(
    "output_format",
    ["json", {"type": "text"}, {"type": "json_schema"}, {"type": "json_schema", "schema": "x"}],
)
async def test_invalid_output_format_raises_without_spawning(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, output_format: Any
) -> None:
    _installed(monkeypatch)
    with pytest.raises(ProtocolError):
        await agy_mod.AgyProvider().run("p", provider_options={"output_format": output_format})


async def test_binary_env_override(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    monkeypatch.setenv("OAUTHPY_AGY_BINARY", "/custom/agy")
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda binary: binary)
    calls = _replay(monkeypatch, (_lines("simple_message"), 0, ""))
    await agy_mod.AgyProvider().run("p")
    assert calls[0]["argv"][0] == "/custom/agy"


async def test_run_missing_binary_raises(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    monkeypatch.setattr(agy_mod._subprocess, "which", lambda _binary: None)
    with pytest.raises(ProviderNotInstalledError):
        await agy_mod.AgyProvider().run("p")


async def test_run_oauthpy_source_raises(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)
    with pytest.raises(AuthRequiredError):
        await agy_mod.AgyProvider(auth_source="oauthpy").run("p")


# --- errors, retries and the effort fallback ----------------------------------------------


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: authentication required. Run 'agy login' to log in, then retry.",
        "Error: authentication failed: invalid_grant",
        "error: not signed in",
    ],
)
async def test_auth_failures_raise_auth_required_without_retry(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, stderr: str
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, ([], 1, stderr))
    with pytest.raises(AuthRequiredError):
        await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 2, **NO_BACKOFF})
    assert len(calls) == 1


async def test_token_refresh_network_failure_is_transient(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(
        monkeypatch,
        ([], 1, "token refresh failed: dial tcp: i/o timeout"),
        (_lines("simple_message"), 0, ""),
    )
    result = await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 1, **NO_BACKOFF})
    assert len(calls) == 2
    assert result.text == "oauthpy-agy-smoke"
    assert result.raw["retry"]["retry_count"] == 1


async def test_transient_failure_before_events_retries(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    calls = _replay(
        monkeypatch,
        ([], 1, "read: connection reset by peer"),
        (_lines("simple_message"), 0, ""),
    )
    result = await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 1, **NO_BACKOFF})
    assert len(calls) == 2
    assert result.text == "oauthpy-agy-smoke"


async def test_failure_after_events_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    init = _lines("simple_message")[0]
    calls = _replay(monkeypatch, ([init], 3, "error: connection reset"))
    with pytest.raises(ProtocolError):
        await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 2, **NO_BACKOFF})
    assert len(calls) == 1


@pytest.mark.parametrize(
    "stderr",
    [
        "error: invalid model selection: model x is not recognized",
        "error: RESOURCE_EXHAUSTED: quota exceeded after connection reset",
        "flag provided but not defined: -disable-slash-commands",
        "error: something unexpected happened",
    ],
)
async def test_non_transient_failures_before_events_are_not_retried(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, stderr: str
) -> None:
    _installed(monkeypatch)
    calls = _replay(monkeypatch, ([], 1, stderr))
    with pytest.raises(ProtocolError):
        await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 2, **NO_BACKOFF})
    assert len(calls) == 1


@pytest.mark.parametrize(("retry_on_timeout", "expected_calls"), [(True, 2), (False, 1)])
async def test_timeout_before_events_follows_retry_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
    clean_env: None,
    retry_on_timeout: bool,
    expected_calls: int,
) -> None:
    _installed(monkeypatch)
    calls: list[int] = []
    success = _lines("simple_message")

    async def fake_stream_lines(argv: list[str], **_kwargs: Any) -> AsyncIterator[str]:
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutExceededError("command timed out after 1s")
        for line in success:
            yield line

    monkeypatch.setattr(agy_mod._subprocess, "stream_lines", fake_stream_lines)
    options = {"max_retries": 1, "retry_on_timeout": retry_on_timeout, **NO_BACKOFF}
    if retry_on_timeout:
        result = await agy_mod.AgyProvider().run("p", timeout=1, provider_options=options)
        assert result.text == "oauthpy-agy-smoke"
    else:
        with pytest.raises(TimeoutExceededError):
            await agy_mod.AgyProvider().run("p", timeout=1, provider_options=options)
    assert len(calls) == expected_calls


async def test_transient_startup_failure_row_is_held_and_retried(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    """agy reports startup failures as a lone result row before any init row."""

    _installed(monkeypatch)
    error = "failed to load models: read tcp: connection reset by peer"
    startup = [_row("result", {"status": "ERROR", "error": error, "finished_reason": "error"})]
    calls = _replay(
        monkeypatch,
        (startup, 1, f"error: {error}"),
        (_lines("simple_message"), 0, ""),
    )
    result = await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 1, **NO_BACKOFF})
    assert len(calls) == 2
    assert result.text == "oauthpy-agy-smoke"
    assert all(event.kind is not EventKind.ERROR for event in result.events)


@pytest.mark.parametrize(
    "network_error",
    [
        "dial tcp: lookup oauth2.googleapis.com: no such host",
        "dial tcp 142.250.0.1:443: connect: connection refused",
        "dial tcp 142.250.0.1:443: connect: network is unreachable",
    ],
)
async def test_go_network_errors_during_token_refresh_are_transient(
    monkeypatch: pytest.MonkeyPatch, clean_env: None, network_error: str
) -> None:
    _installed(monkeypatch)
    stderr = (
        f'error: token refresh failed: Post "https://oauth2.googleapis.com/token": {network_error}'
    )
    calls = _replay(monkeypatch, ([], 1, stderr), (_lines("simple_message"), 0, ""))
    result = await agy_mod.AgyProvider().run("p", provider_options={"max_retries": 1, **NO_BACKOFF})
    assert len(calls) == 2
    assert result.text == "oauthpy-agy-smoke"


async def test_schema_run_without_result_row_raises_without_done(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    lines = [
        _lines("simple_message")[0],
        _row(
            "step_update",
            {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Four.",
            },
        ),
    ]
    _replay(monkeypatch, (lines, 0, ""))
    seen: list[EventKind] = []
    with pytest.raises(ProtocolError):
        async for event in agy_mod.AgyProvider().stream(
            "p",
            provider_options={
                "output_format": {"type": "json_schema", "schema": {"type": "object"}}
            },
        ):
            seen.append(event.kind)
    assert EventKind.DONE not in seen


async def test_option_errors_are_not_retried(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    with pytest.raises(ProtocolError) as excinfo:
        await agy_mod.AgyProvider().run(
            "p", provider_options={"yolo": True, "max_retries": 2, **NO_BACKOFF}
        )
    assert "attempts" not in str(excinfo.value)


async def test_error_result_with_exit_zero_raises_with_diagnostics(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    lines = [
        _row("result", {"status": "ERROR", "error": "boom", "finished_reason": "error"}),
    ]
    _replay(monkeypatch, (lines, 0, ""))
    with pytest.raises(ProtocolError) as excinfo:
        await agy_mod.AgyProvider().run("p")
    message = str(excinfo.value)
    assert "'ERROR'" in message
    assert "boom" in message
    assert "finished_reason='error'" in message


async def test_schema_run_without_structured_output_yields_no_done(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    lines = [
        _lines("simple_message")[0],
        _row("result", {"status": "SUCCESS", "response": "not json\n"}),
    ]
    _replay(monkeypatch, (lines, 0, ""))
    provider = agy_mod.AgyProvider()
    seen = []
    with pytest.raises(ProtocolError):
        async for event in provider.stream(
            "p",
            provider_options={
                "output_format": {"type": "json_schema", "schema": {"type": "object"}}
            },
        ):
            seen.append(event.kind)
    assert EventKind.DONE not in seen


async def test_old_agy_gets_update_hint(monkeypatch: pytest.MonkeyPatch, clean_env: None) -> None:
    _installed(monkeypatch)
    _replay(monkeypatch, ([], 2, "flag provided but not defined: -disable-slash-commands"))
    with pytest.raises(ProtocolError) as excinfo:
        await agy_mod.AgyProvider().run("p")
    assert "agy update" in str(excinfo.value)


async def test_error_message_masks_emails_and_secrets(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
    _replay(monkeypatch, ([], 3, f"error: request for alice@example.com failed with {secret}"))
    with pytest.raises(ProtocolError) as excinfo:
        await agy_mod.AgyProvider().run("p")
    message = str(excinfo.value)
    assert "alice@example.com" not in message
    assert "<email>" in message
    assert secret not in message
    assert isinstance(excinfo.value.__cause__, CommandExecutionError)


async def test_default_effort_rejection_reruns_once_without_effort(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    stderr = (FIXTURES / "effort_unsupported.stderr.txt").read_text(encoding="utf-8")
    calls = _replay(
        monkeypatch,
        (_lines("effort_unsupported"), 1, stderr),
        (_lines("simple_message"), 0, ""),
    )
    result = await agy_mod.AgyProvider().run("p")
    assert len(calls) == 2
    assert "--effort" in calls[0]["argv"]
    assert "--effort" not in calls[1]["argv"]
    assert result.text == "oauthpy-agy-smoke"
    assert all(event.kind is not EventKind.ERROR for event in result.events)


async def test_explicit_effort_rejection_is_not_rerun(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    stderr = (FIXTURES / "effort_unsupported.stderr.txt").read_text(encoding="utf-8")
    calls = _replay(monkeypatch, (_lines("effort_unsupported"), 1, stderr))
    with pytest.raises(ProtocolError) as excinfo:
        await agy_mod.AgyProvider().run("p", provider_options={"reasoning_effort": "low"})
    assert len(calls) == 1
    assert "--effort is not supported" in str(excinfo.value)


async def test_effort_fallback_happens_at_most_once(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    stderr = (FIXTURES / "effort_unsupported.stderr.txt").read_text(encoding="utf-8")
    calls = _replay(monkeypatch, (_lines("effort_unsupported"), 1, stderr))
    with pytest.raises(ProtocolError):
        await agy_mod.AgyProvider().run("p")
    assert len(calls) == 2


# --- event mapping -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "kind", "text"),
    [
        ({"event": "init", "conversation_id": "c", "init": {"cwd": "/w"}}, EventKind.MESSAGE, None),
        ({"event": "command_result", "command": {"name": "usage"}}, EventKind.MESSAGE, None),
        ({"event": "something_new", "something_new": {}}, EventKind.MESSAGE, None),
        (
            {"event": "step_update", "step_update": {"state": "DONE", "step_type": "user_input"}},
            EventKind.MESSAGE,
            None,
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Hel",
                },
            },
            EventKind.MESSAGE,
            "Hel",
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"parameters": {"CommandLine": "ls -la"}},
                },
            },
            EventKind.COMMAND,
            "ls -la",
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "edit_file",
                    "tool_info": {"parameters": {"Path": "/w/a.py"}},
                },
            },
            EventKind.FILE_CHANGE,
            "/w/a.py",
        ),
        (
            {
                "event": "step_update",
                "step_update": {"state": "DONE", "step_type": "tool", "tool_name": "read_file"},
            },
            EventKind.TOOL,
            "read_file",
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "subagent",
                    "subagent_info": {"subagents": [{"type_name": "researcher"}]},
                },
            },
            EventKind.TOOL,
            "researcher",
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "ACTIVE",
                    "step_type": "subagent",
                    "subagent_info": {"subagents": [{"type_name": "researcher"}]},
                },
            },
            EventKind.MESSAGE,
            None,
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"parameters": {"CommandLine": "ls -la"}},
                },
            },
            EventKind.MESSAGE,
            None,
        ),
        (
            {
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"error": {"type": "TOOL_ERROR", "message": "boom"}},
                },
            },
            EventKind.ERROR,
            "boom",
        ),
        (
            {
                "event": "step_update",
                "step_update": {"state": "DONE", "step_type": "error_message", "text_delta": "bad"},
            },
            EventKind.ERROR,
            "bad",
        ),
        (
            {
                "event": "step_update",
                "step_update": {"state": "ERROR", "step_type": "tool", "tool_name": "view_file"},
            },
            EventKind.ERROR,
            "view_file",
        ),
        (
            {"event": "result", "result": {"status": "SUCCESS", "response": "hi\n"}},
            EventKind.DONE,
            "hi",
        ),
        (
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": '{\n  "a": 1\n}\n',
                    "structured_output": {"a": 1},
                },
            },
            EventKind.DONE,
            '{"a":1}',
        ),
        (
            {"event": "result", "result": {"status": "ERROR", "error": "quota"}},
            EventKind.ERROR,
            "quota",
        ),
    ],
)
def test_classify_event(row: dict[str, Any], kind: EventKind, text: str | None) -> None:
    assert agy_mod.classify_event(row) == (kind, text)


def test_parse_jsonl_bad_lines() -> None:
    events = agy_mod.parse_jsonl(['{"event": oops', "[1, 2]", "   "])
    assert [event.kind for event in events] == [EventKind.ERROR, EventKind.ERROR]


async def test_denied_actions_stay_on_done_raw(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)
    denied = [{"action": "command(rm -rf build)", "display_name": "Run rm -rf build"}]
    lines = [_row("result", {"status": "SUCCESS", "response": "ok", "denied_actions": denied})]
    _replay(monkeypatch, (lines, 0, ""))
    result = await agy_mod.AgyProvider().run("p")
    assert result.text == "ok"
    assert result.events[-1].raw["result"]["denied_actions"] == denied


async def test_final_text_falls_back_to_deltas_without_result_row(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    _installed(monkeypatch)

    def delta(text: str, state: str = "ACTIVE") -> str:
        return _row(
            "step_update",
            {"step_index": 1, "state": state, "step_type": "agent_response", "text_delta": text},
        )

    _replay(monkeypatch, ([delta("Hel"), delta("lo"), delta("\n", "DONE")], 0, ""))
    result = await agy_mod.AgyProvider().run("p")
    assert result.text == "Hello"
    assert result.events[-1].kind is EventKind.DONE
    assert result.events[-1].raw is None
    assert result.usage is None
