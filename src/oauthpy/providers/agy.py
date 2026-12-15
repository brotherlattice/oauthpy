"""Antigravity provider: drives the official ``agy`` CLI in headless stream-json mode.

Authentication is owned by the Antigravity CLI itself (``agy login``: browser OAuth,
credentials in the OS keyring). oauthpy never reads, copies, or forwards those credentials;
it only spawns the unmodified ``agy`` binary in its documented print mode and parses the
newline-delimited JSON events it writes to stdout.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any

from .. import _subprocess
from .._redact import redact
from ..auth import normalize_auth_source, provider_state_dir, resolve_oauthpy_home
from ..defaults import DEFAULT_AGY_REASONING_EFFORT
from ..errors import (
    AuthRequiredError,
    CommandExecutionError,
    OauthPyError,
    ProtocolError,
    ProviderNotInstalledError,
    TimeoutExceededError,
)
from ..models import AuthMode, AuthSource, AuthStatus, Event, EventKind, Usage
from .base import Provider, RetryDecision, RetryPolicy

_INSTALL_HINT = (
    "agy CLI not found. Install the Antigravity CLI "
    "(https://antigravity.google/docs/getting-started?tab=cli) or set OAUTHPY_AGY_BINARY."
)
_AUTO_UPDATE_ENV = "AGY_CLI_DISABLE_AUTO_UPDATE"
_STATUS_TIMEOUT_S = 10.0
_COMMAND_TOOLS = frozenset({"run_command"})
_FILE_CHANGE_TOOLS = frozenset({"edit_file", "write_file"})
_EFFORT_UNSUPPORTED_MARKER = "--effort is not supported"
_AUTH_MARKERS = (
    "authentication",
    "not signed in",
    "unauthenticated",
    "agy login",
    "token refresh",
    "application default credentials",
)
_TRANSIENT_CLI_MARKERS = (
    "timeout",
    "timed out",
    "connection reset",
    "econnreset",
    "socket hang up",
    "broken pipe",
    "temporarily unavailable",
    "temporary failure",
    "eai_again",
    "network error",
    "tls",
    # agy is a Go binary: Go net/http phrasing for transient network failures.
    "no such host",
    "connection refused",
    "network is unreachable",
    "no route to host",
    "server misbehaving",
    "unexpected eof",
)
_AGY_NON_RETRYABLE_MARKERS = (
    "invalid model",
    "--effort",
    "flag provided but not defined",
    "json schema",
    "json-schema",
    "not found",
    "quota",
    "resource_exhausted",
    "permission denied",
    "print timeout",
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class _DefaultEffortUnsupported(Exception):
    """Internal signal: agy rejected oauthpy's default ``--effort`` at startup."""


def _agy_binary() -> str:
    return os.environ.get("OAUTHPY_AGY_BINARY", "agy")


def _agy_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Return the child env: the caller's env plus the auto-update opt-out.

    agy may spawn a detached background updater on any launch; Google recommends
    ``AGY_CLI_DISABLE_AUTO_UPDATE=true`` for orchestrated runs. An explicit value in the
    caller's ``env`` or in ``os.environ`` always wins. The input mapping is not mutated.
    """

    merged = dict(env or {})
    if _AUTO_UPDATE_ENV not in merged and _AUTO_UPDATE_ENV not in os.environ:
        merged[_AUTO_UPDATE_ENV] = "true"
    return merged


def classify_event(row: dict[str, Any]) -> tuple[EventKind, str | None]:
    """Map a raw agy stream-json row to ``(EventKind, text)``.

    Rows look like ``{"event": "<name>", "<name>": {...payload...}}``; ``command_result``
    rows carry their payload under ``"command"``.
    """

    event = str(row.get("event") or "").lower()
    payload = row.get("command" if event == "command_result" else event)
    if not isinstance(payload, Mapping):
        payload = {}
    if event == "result":
        if payload.get("status") == "SUCCESS":
            return EventKind.DONE, _done_text(payload)
        return EventKind.ERROR, _first_str(
            payload.get("error"), payload.get("finished_reason"), payload.get("status")
        )
    if event == "step_update":
        return _classify_step(payload)
    return EventKind.MESSAGE, None


def parse_jsonl(lines: list[str]) -> list[Event]:
    """Parse agy stream-json lines into normalized events."""

    events: list[Event] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            events.append(
                Event(kind=EventKind.ERROR, text=f"invalid JSONL line: {line[:120]!r}", raw=line)
            )
            continue
        if not isinstance(row, dict):
            events.append(
                Event(kind=EventKind.ERROR, text=f"non-object JSONL row: {row!r}", raw=row)
            )
            continue
        kind, text = classify_event(row)
        events.append(Event(kind=kind, text=text, raw=row))
    return events


class AgyProvider(Provider):
    """Antigravity adapter using ``agy --output-format stream-json --print=<prompt>``."""

    name = "agy"
    transport = "agy-cli-jsonl"

    def __init__(
        self,
        binary: str | None = None,
        *,
        auth_source: AuthSource = "auto",
        oauthpy_home: str | os.PathLike[str] | None = None,
    ) -> None:
        self._binary = binary or _agy_binary()
        self._auth_source = normalize_auth_source(auth_source)
        self._oauthpy_home = resolve_oauthpy_home(oauthpy_home)
        self._agy_home = provider_state_dir("agy", self._oauthpy_home)

    async def auth_status(self) -> AuthStatus:
        path = _subprocess.which(self._binary)
        if path is None:
            return AuthStatus(
                provider="agy",
                installed=False,
                authenticated=False,
                mode="unknown",
                details={
                    "binary": self._binary,
                    "found": False,
                    "requested_source": self._auth_source,
                    "source": "none",
                    "provider_home": str(self._agy_home),
                    "reason": "binary_missing",
                },
            )

        if self._auth_source == "oauthpy":
            return AuthStatus(
                provider="agy",
                installed=True,
                authenticated=False,
                mode="unknown",
                details={
                    "binary": path,
                    "source": "oauthpy",
                    "requested_source": "oauthpy",
                    "provider_home": str(self._agy_home),
                    "reason": "isolated_auth_unsupported",
                },
            )

        details: dict[str, Any] = {
            "binary": path,
            "source": "external",
            "requested_source": self._auth_source,
            "provider_home": None,
        }
        try:
            result = await _subprocess.run(
                [path, "login", "--status"],
                env=_agy_env(None),
                timeout=_STATUS_TIMEOUT_S,
            )
        except (CommandExecutionError, TimeoutExceededError) as exc:
            details.update({"error": _mask_emails(str(exc))[:200], "reason": "status_failed"})
            return AuthStatus(
                provider="agy",
                installed=True,
                authenticated=False,
                mode="unknown",
                details=details,
            )

        if result.returncode == 0:
            mode, auth_method = _classify_status(result.stdout, result.stderr)
            details.update({"exit_code": 0, "auth_method": auth_method, "reason": "authenticated"})
            return AuthStatus(
                provider="agy",
                installed=True,
                authenticated=True,
                mode=mode,
                details=details,
            )

        details.update(
            {
                "exit_code": result.returncode,
                "auth_method": "none",
                "reason": "not_authenticated" if result.returncode == 1 else "status_failed",
            }
        )
        return AuthStatus(
            provider="agy",
            installed=True,
            authenticated=False,
            mode="unknown",
            details=details,
        )

    async def login(self) -> None:
        path = _subprocess.which(self._binary)
        if path is None:
            raise ProviderNotInstalledError(_INSTALL_HINT)
        if self._auth_source == "oauthpy":
            raise OauthPyError(
                "agy oauthpy-isolated login is not supported because the Antigravity CLI keeps "
                "its login in the OS keyring and documents no config/auth-root override. "
                "Use --source external."
            )
        result = await _subprocess.run_interactive([path, "login"], env=None, timeout=None)
        if result.returncode != 0:
            raise CommandExecutionError(
                f"agy login exited with code {result.returncode}; if the browser or paste-code "
                "flow failed (for example over SSH), run `agy login` directly in this terminal",
                returncode=result.returncode,
            )

    async def _stream_once(
        self,
        prompt: str,
        *,
        cwd: str | os.PathLike[str] | None = None,
        model: str | None = None,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
        provider_options: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[Event]:
        if _subprocess.which(self._binary) is None:
            raise ProviderNotInstalledError(_INSTALL_HINT)
        if self._auth_source == "oauthpy":
            raise AuthRequiredError(
                "agy oauthpy-isolated auth is not supported. Use auth_source='external' or "
                "auth_source='auto' to reuse the official agy login."
            )

        options = dict(provider_options or {})
        wants_schema = options.get("output_format") is not None
        uses_default_effort = not model and options.get("reasoning_effort") is None
        argv = self._build_argv(prompt, model=model, provider_options=options)
        try:
            async for event in self._stream_argv(
                argv,
                cwd=cwd,
                timeout=timeout,
                env=env,
                wants_schema=wants_schema,
                effort_fallback=uses_default_effort,
            ):
                yield event
        except _DefaultEffortUnsupported:
            # The saved default agy model (e.g. an Orchestrator) rejects --effort at startup,
            # before any event was yielded: rerun once without oauthpy's default effort.
            argv = self._build_argv(
                prompt, model=model, provider_options=options, default_effort=False
            )
            async for event in self._stream_argv(
                argv,
                cwd=cwd,
                timeout=timeout,
                env=env,
                wants_schema=wants_schema,
                effort_fallback=False,
            ):
                yield event

    async def _stream_argv(
        self,
        argv: list[str],
        *,
        cwd: str | os.PathLike[str] | None,
        timeout: float | None,
        env: Mapping[str, str] | None,
        wants_schema: bool,
        effort_fallback: bool,
    ) -> AsyncIterator[Event]:
        emitted_any = False
        emitted_done = False
        effort_unsupported = False
        schema_missing = False
        failed_result: Mapping[str, Any] | None = None
        try:
            async for line in _subprocess.stream_lines(
                argv,
                cwd=cwd,
                env=_agy_env(env),
                timeout=timeout,
            ):
                for event in parse_jsonl([line]):
                    result = _result_payload(event.raw)
                    if result is not None and result.get("status") != "SUCCESS":
                        failed_result = result
                        if not emitted_any:
                            # Startup failure (agy reports it as a lone result row, before any
                            # init row). Hold it back so nothing is yielded and the retry layer
                            # can still classify the error; the raised error carries its text.
                            if effort_fallback and _is_effort_unsupported(result):
                                effort_unsupported = True
                            continue
                    elif result is not None and wants_schema:
                        if result.get("structured_output") is None:
                            # Never yield a DONE whose text is not the requested JSON.
                            schema_missing = True
                            continue
                    if event.kind is EventKind.DONE:
                        emitted_done = True
                    emitted_any = True
                    yield event
        except CommandExecutionError as exc:
            if effort_unsupported:
                raise _DefaultEffortUnsupported from exc
            raise _agy_command_error(exc, failed_result) from exc

        if effort_unsupported:
            raise _DefaultEffortUnsupported
        if schema_missing:
            raise ProtocolError("agy returned no structured_output for a json_schema run")
        if failed_result is not None:
            # A failed result with exit code 0 (older agy versions): stderr is not available
            # on success, so the result row is the only diagnostic left.
            raise ProtocolError(_failed_result_message(failed_result))
        if not emitted_done:
            if wants_schema:
                raise ProtocolError("agy returned no result row for a json_schema run")
            yield Event(kind=EventKind.DONE, text=None, timestamp=None, raw=None)

    def _build_argv(
        self,
        prompt: str,
        *,
        model: str | None,
        provider_options: Mapping[str, Any] | None,
        default_effort: bool = True,
    ) -> list[str]:
        options = dict(provider_options or {})
        argv = [self._binary, "--output-format", "stream-json", "--disable-slash-commands"]
        reasoning_effort = options.pop("reasoning_effort", None)
        if reasoning_effort is None and not model and default_effort:
            # Model slugs encode effort (e.g. gemini-4-neon-high); only default when the
            # caller chose neither a model nor an effort.
            reasoning_effort = DEFAULT_AGY_REASONING_EFFORT
        if model:
            argv.extend(["--model", model])
        if reasoning_effort is not None:
            argv.extend(["--effort", str(reasoning_effort)])
        schema = _json_schema_output_format(options.pop("output_format", None))
        if schema is not None:
            argv.extend(["--json-schema", _compact_json(schema)])
        mode = options.pop("mode", None)
        if mode:
            argv.extend(["--mode", str(mode)])
        if options.pop("dangerously_skip_permissions", False):
            argv.append("--dangerously-skip-permissions")
        if options.pop("sandbox", False):
            argv.append("--sandbox")
        add_dir = options.pop("add_dir", None)
        if add_dir is not None:
            dirs = [add_dir] if isinstance(add_dir, str | os.PathLike) else list(add_dir)
            for directory in dirs:
                argv.extend(["--add-dir", os.fspath(directory)])
        extra_argv = options.pop("extra_argv", None)
        if isinstance(extra_argv, list | tuple):
            argv.extend(str(arg) for arg in extra_argv)
        if options:
            unsupported = ", ".join(sorted(options))
            raise ProtocolError(
                f"unsupported agy provider_options keys: {unsupported}; "
                "use extra_argv for additional CLI flags"
            )
        # The prompt is the value of --print and must come last: a stray trailing argument
        # is an agy usage error, and the "=" form keeps prompts starting with "-" intact.
        argv.append(f"--print={prompt}")
        return argv

    def _retry_decision(
        self,
        exc: Exception,
        *,
        policy: RetryPolicy,
        events_yielded: int,
    ) -> RetryDecision:
        if events_yielded:
            return RetryDecision(False, "events_already_yielded")
        if isinstance(exc, TimeoutExceededError):
            return RetryDecision(policy.retry_on_timeout, "timeout")
        if not isinstance(exc, ProtocolError):
            return RetryDecision(False, "not_retryable")
        cause = exc.__cause__
        if not isinstance(cause, CommandExecutionError):
            return RetryDecision(False, "protocol_error")
        text = f"{exc}\n{cause.stderr or ''}".lower()
        if _has_marker(text, _AGY_NON_RETRYABLE_MARKERS):
            return RetryDecision(False, "non_retryable_agy_error")
        if _has_marker(text, _TRANSIENT_CLI_MARKERS):
            return RetryDecision(True, "transient_agy_cli_error")
        return RetryDecision(False, "agy_cli_error")

    def _retry_context(
        self,
        *,
        cwd: str | os.PathLike[str] | None,
        model: str | None,
        provider_options: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "provider": self.name,
            "transport": self.transport,
            "binary": self._binary,
            "requested_source": self._auth_source,
            "model": model,
            "cwd": os.fspath(cwd) if cwd is not None else None,
        }

    def _final_text(self, events: list[Event]) -> str:
        for event in reversed(events):
            if event.kind is EventKind.DONE and event.text:
                return event.text
        # text_delta fragments are incremental, so join them without separators.
        joined = "".join(e.text for e in events if e.kind is EventKind.MESSAGE and e.text)
        return joined.rstrip("\r\n")

    def _usage(self, events: list[Event]) -> Usage | None:
        for event in reversed(events):
            if event.kind is not EventKind.DONE:
                continue
            result = _result_payload(event.raw)
            if result is None:
                continue
            usage = result.get("usage")
            if isinstance(usage, Mapping):
                return _usage_from_mapping(usage)
        return None


def _classify_status(stdout: str, stderr: str) -> tuple[AuthMode, str]:
    text = f"{stdout}\n{stderr}".lower()
    if "(google oauth)" in text:
        return "oauth", "google-oauth"
    if "gemini api key" in text:
        return "api-key", "gemini-api-key"
    if "application default credentials" in text:
        return "cloud", "adc"
    return "unknown", "unknown"


def _classify_step(step: Mapping[str, Any]) -> tuple[EventKind, str | None]:
    step_type = str(step.get("step_type") or "").lower()
    state = str(step.get("state") or "").upper()
    info = step.get("tool_info")
    if not isinstance(info, Mapping):
        info = {}
    error = info.get("error")
    if state == "ERROR" or step_type == "error_message" or error:
        return EventKind.ERROR, _first_str(
            _error_text(error), step.get("text_delta"), step.get("tool_name")
        )
    if step_type == "agent_response":
        delta = step.get("text_delta")
        return EventKind.MESSAGE, delta if isinstance(delta, str) and delta else None
    if step_type in {"tool", "subagent"} and state == "ACTIVE":
        # agy sends ACTIVE then DONE rows per tool step; report the call once, on completion
        # (so e.g. FILE_CHANGE means the write happened). The ACTIVE row stays on Event.raw.
        return EventKind.MESSAGE, None
    if step_type == "tool":
        name = _first_str(step.get("tool_name"), info.get("name"))
        parameters = info.get("parameters")
        if not isinstance(parameters, Mapping):
            parameters = {}
        if name in _COMMAND_TOOLS:
            return EventKind.COMMAND, _first_str(parameters.get("CommandLine"), name)
        if name in _FILE_CHANGE_TOOLS:
            return EventKind.FILE_CHANGE, _first_str(parameters.get("Path"), name)
        return EventKind.TOOL, name
    if step_type == "subagent":
        return EventKind.TOOL, _first_str(step.get("tool_name"), _subagent_type(step))
    return EventKind.MESSAGE, None


def _error_text(error: Any) -> str | None:
    if isinstance(error, str) and error:
        return error
    if isinstance(error, Mapping):
        return _first_str(error.get("message"), error.get("type"))
    return None


def _subagent_type(step: Mapping[str, Any]) -> str | None:
    info = step.get("subagent_info")
    if not isinstance(info, Mapping):
        return None
    subagents = info.get("subagents")
    if isinstance(subagents, list) and subagents and isinstance(subagents[0], Mapping):
        return _first_str(subagents[0].get("type_name"), subagents[0].get("role"))
    return None


def _done_text(result: Mapping[str, Any]) -> str | None:
    structured = result.get("structured_output")
    if structured is not None:
        return _compact_json(structured)
    response = result.get("response")
    if isinstance(response, str):
        return response.rstrip("\r\n") or None
    return None


def _result_payload(raw: Any) -> Mapping[str, Any] | None:
    if isinstance(raw, Mapping) and raw.get("event") == "result":
        result = raw.get("result")
        if isinstance(result, Mapping):
            return result
    return None


def _is_effort_unsupported(result: Mapping[str, Any]) -> bool:
    return _EFFORT_UNSUPPORTED_MARKER in str(result.get("error") or "").lower()


def _json_schema_output_format(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or value.get("type") != "json_schema":
        raise ProtocolError("agy output_format must be {'type': 'json_schema', 'schema': {...}}")
    schema = value.get("schema")
    if not isinstance(schema, Mapping):
        raise ProtocolError("agy output_format.schema must be a mapping for json_schema mode")
    return dict(schema)


def _compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _agy_command_error(
    exc: CommandExecutionError, failed_result: Mapping[str, Any] | None
) -> OauthPyError:
    stderr = (exc.stderr or "").lower()
    if _has_marker(stderr, _AUTH_MARKERS) and not _has_marker(stderr, _TRANSIENT_CLI_MARKERS):
        return AuthRequiredError(
            "agy is not signed in; run `oauthpy auth login --provider agy` or `agy login`. "
            "Over SSH or in containers agy uses file-based token storage, so a desktop "
            "keychain login may not be visible there."
        )
    return ProtocolError(_agy_exec_error_message(exc, failed_result))


def _agy_exec_error_message(
    exc: CommandExecutionError, failed_result: Mapping[str, Any] | None
) -> str:
    message = f"agy CLI failed: {exc}"
    result_error = _first_str(failed_result.get("error")) if failed_result else None
    if result_error:
        message += f"\nresult error: {result_error}"
    stderr = (exc.stderr or "").strip()
    if "flag provided but not defined" in stderr.lower():
        message += (
            "\nhint: this agy may be too old for oauthpy (agy >= 1.5.28 is required); "
            "run `agy update`."
        )
    if stderr:
        message += f"\nstderr:\n{stderr[-2000:]}"
    return _mask_emails(redact(message))


def _failed_result_message(result: Mapping[str, Any]) -> str:
    message = (
        f"agy run ended with status {result.get('status')!r} "
        f"(finished_reason={result.get('finished_reason')!r}): "
        f"{_first_str(result.get('error')) or 'no error message'}"
    )
    return _mask_emails(redact(message))


def _mask_emails(text: str) -> str:
    return _EMAIL_RE.sub("<email>", text)


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return None


def _usage_from_mapping(raw: Mapping[str, Any]) -> Usage:
    input_tokens = _int_value(raw.get("input_tokens"))
    output_tokens = _int_value(raw.get("output_tokens"))
    total_tokens = _int_value(raw.get("total_tokens"))
    if total_tokens is None and (input_tokens is not None or output_tokens is not None):
        total_tokens = (input_tokens or 0) + (output_tokens or 0)
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens)


def _int_value(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _has_marker(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


__all__ = ["AgyProvider", "classify_event", "parse_jsonl"]
