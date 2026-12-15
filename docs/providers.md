# Providers

Providers expose the same public methods via `Client`:

| Method | Returns |
|--------|---------|
| `run(prompt, cwd=None, model=None, timeout=None, env=None, provider_options=None)` | `RunResult` |
| `stream(prompt, ...)` | async iterator of `Event` |
| `stream_sync(prompt, ...)` | synchronous iterator of `Event` |
| `auth_status()` | `AuthStatus` |
| `login()` | `None` (side-effect: runs login flow) |
| `available()` | `bool` |

Provider-specific behavior and options live on `provider_options` so the shared API stays small.

Provider auth state is selected at construction time:

```python
from oauthpy import Client

Client("codex")                         # auth_source="auto"
Client("codex", auth_source="oauthpy")   # CODEX_HOME under ~/.oauthpy
Client("claude", auth_source="external") # normal Claude Code session
Client("gemini")                         # normal Gemini CLI session
Client("agy")                            # normal Antigravity CLI (agy) login
```

`auth_source="auto"` checks isolated oauthpy state first and then falls back to external vendor state. `oauthpy_home` or `OAUTHPY_HOME` can override the default `~/.oauthpy`.

## Common retry options

Retries are **off by default** for every provider. Set `provider_options["max_retries"]` to opt in for batch workloads that can tolerate repeated provider calls.

| Key | Default | Meaning |
|-----|---------|---------|
| `max_retries` | `0` | Number of retries after the first failed attempt. |
| `retry_backoff_s` | `1.0` | Initial exponential backoff delay. |
| `retry_backoff_max_s` | `8.0` | Maximum delay after jitter. |
| `retry_jitter_s` | `0.25` | Added random jitter range. |
| `retry_on_timeout` | `False` | Retry `TimeoutExceededError` only when explicitly enabled. |

The shared retry wrapper only retries failures before usable output is emitted. Provider adapters classify their own transient failures:

- Claude retries known `claude-agent-sdk` reader/transport failures such as `Fatal error in message reader` and opaque `Command failed with exit code 1` reader failures.
- Codex and Gemini retry configured timeouts and temporary CLI/network failures.
- Antigravity (`agy`) retries transient network failures that happen before any event, including startup failures that `agy` reports as a lone `result` error row (oauthpy holds that row back and raises instead of yielding it). Failures after a run has started (after the `init` event) are not retried. Quota and unclassified `agy` failures are not retried either.
- No provider retries auth failures, invalid model/config errors, permission/sandbox denials, deterministic output/schema failures, or post-output stream failures.

If all attempts fail, oauthpy raises one redacted `CommandExecutionError` with all failed-attempt diagnostics. If a later attempt succeeds, retry metadata is available on `RunResult.raw["retry"]`.

## Codex

**Transport**: `codex-cli-jsonl` — shells out to `codex exec --json` and parses the JSONL stream.

**Binary lookup**: defaults to `codex` on PATH. Override with the `OAUTHPY_CODEX_BINARY` environment variable (useful in tests).

**Auth isolation**: `auth_source="oauthpy"` sets `CODEX_HOME=$OAUTHPY_HOME/codex`, creates the directory privately where supported, and ensures `config.toml` uses file credential storage unless the user already set a supported store. `auth_source="external"` does not set `CODEX_HOME`.

**Supported `provider_options` keys**:

| Key | Maps to `codex exec` flag |
|-----|----------------------------|
| `sandbox` | `--sandbox read-only` / `workspace-write` / `danger-full-access` |
| `full_auto` | `--full-auto` (low-friction preset) |
| `ask_for_approval` | `--ask-for-approval never` / `on-request` / `untrusted` |
| `skip_git_repo_check` | `--skip-git-repo-check` |
| `config` (dict) | repeatable `--config KEY=VALUE` |
| `extra_argv` (list) | appended to the argv before the prompt |
| *any other key* | appended as `--config KEY=VALUE` |

**Example**:

```python
from oauthpy import Client

result = Client("codex").run(
    "Refactor src/app.py to split the main() function into helpers",
    cwd=".",
    model="gpt-5",
    timeout=300,
    provider_options={"sandbox": "workspace-write", "ask_for_approval": "on-request"},
)
print(result.text)
for ev in result.events:
    print(ev.kind, ev.text)
```

**Event sources**: `EventKind.MESSAGE` (assistant text), `REASONING` (scratchpad), `PLAN` (plan updates), `TOOL` (tool calls), `COMMAND` (shell exec), `FILE_CHANGE` (edits), `ERROR`, `DONE`.

Current Codex JSONL schema support includes top-level `thread.started`, `turn.started`, `turn.completed`, `turn.failed`, `item.started`, `item.updated` / `item.delta`, `item.completed`, and `error` rows. Meaningful item payloads are read from `row["item"]`; raw rows are preserved on `Event.raw`.

## Claude

**Transport**: `claude-agent-sdk` — calls `claude_agent_sdk.query(prompt, options=ClaudeAgentOptions(...))` directly.

**Auth isolation**: `auth_source="oauthpy"` sets `CLAUDE_CONFIG_DIR=$OAUTHPY_HOME/claude` for `claude auth status --json`, `claude auth login`, and SDK runs. `auth_source="external"` does not set `CLAUDE_CONFIG_DIR`.

**Login/status**: `Client("claude").login()` runs `claude auth login`, not `claude setup-token`. Status uses `claude auth status --json` when the CLI is installed, with documented environment-variable fallback only when CLI status is unavailable.

**Supported `provider_options` keys**: anything `ClaudeAgentOptions` accepts. Common ones:

| Key | Effect |
|-----|--------|
| `allowed_tools` | whitelist of built-in tools (`Read`, `Edit`, `Bash`, `Glob`, `Grep`, ...) |
| `permission_mode` | `"default"`, `"acceptEdits"`, `"plan"`, etc. |
| `mcp_servers` | dict of MCP server configs |
| `hooks` | hook callback dict |
| `agents` | subagent definitions |
| `setting_sources` | restrict which `.claude/` dirs load |
| `resume` | resume a captured `session_id` |
| `env` | merged with oauthpy's resolved SDK environment |
| `output_format` | structured output config, e.g. `{"type": "json_schema", "schema": schema}` |

`cwd` and `model` are set from the shared API.

**Example**:

```python
from oauthpy import Client

result = Client("claude").run(
    "Find all TODO comments and summarize them",
    cwd=".",
    model="claude-opus-4-7",
    provider_options={"allowed_tools": ["Read", "Glob", "Grep"]},
)
print(result.text)
```

**Structured output**:

```python
from oauthpy import Client

schema = {
    "type": "object",
    "properties": {
        "relationship": {"type": "integer"},
        "unrelated": {"type": "integer"},
    },
    "required": ["relationship", "unrelated"],
}

result = Client("claude").run(
    "Classify whether these two terms are related",
    cwd=".",
    provider_options={"output_format": {"type": "json_schema", "schema": schema}},
)
print(result.text)       # compact JSON, e.g. {"relationship":0,"unrelated":1}
print(result.transport)  # claude-agent-sdk, or claude-cli-json only for fallback
```

Claude structured output is SDK-primary. oauthpy passes `output_format` into
`ClaudeAgentOptions`, waits for `ResultMessage.structured_output`, and exposes
that payload as compact JSON in `RunResult.text`. If `max_turns` is supplied
below `2`, oauthpy passes `2` because Claude's structured-output finalization
can require a second internal turn.

CLI fallback (`claude --print --output-format json --json-schema ...`) is only
used when SDK support is unavailable, such as a missing SDK or an SDK/options
class that rejects `output_format`. It is not used for Claude policy refusals,
SDK `is_error=True` result messages, meaningful SDK error payloads, or transient
SDK reader failures covered by the retry layer. SDK schema successes use
transport `claude-agent-sdk`; CLI fallback successes use `claude-cli-json`.

**Event sources**: mapping from SDK message/block types:

| SDK message | `EventKind` |
|-------------|-------------|
| `SystemMessage` | `MESSAGE` |
| `TextBlock` | `MESSAGE` |
| `ThinkingBlock` | `REASONING` |
| `ToolUseBlock` / `ServerToolUseBlock` | `TOOL` |
| `ToolResultBlock` / `ServerToolResultBlock` | `TOOL` or `ERROR` |
| `ResultMessage` | `DONE` |
| Error-bearing messages | `ERROR` |
| *unknown* | `MESSAGE` |

The raw SDK object is always on `Event.raw`, so callers who want strict typing can narrow it themselves.

## Gemini

**Transport**: `gemini-cli-jsonl` — shells out to `gemini --prompt ... --output-format stream-json` and parses newline-delimited JSON events. Single-object `--output-format json` is also supported through `provider_options={"output_format": "json"}`.

**Binary lookup**: defaults to `gemini` on PATH. Override with the `OAUTHPY_GEMINI_BINARY` environment variable.

**Auth isolation**: Gemini currently uses external CLI state only. The official CLI documents `~/.gemini`, project `.gemini`, and env auth, but no safe config/auth-root override equivalent to `CODEX_HOME` or `CLAUDE_CONFIG_DIR`. `auth_source="oauthpy"` is therefore reported as unsupported.

**Model default**: oauthpy passes `--model auto` unless the shared `model=` argument is set. This delegates model choice to the Gemini CLI while preserving explicit `model=` overrides; thinking-budget control is not exposed because Gemini CLI does not document a stable reasoning-effort flag.

**Supported `provider_options` keys**:

| Key | Maps to `gemini` flag |
|-----|------------------------|
| `output_format` | `--output-format stream-json` or `json` |
| `all_files` | `--all-files` |
| `include_directories` | `--include-directories DIRS` |
| `sandbox` | `--sandbox` / `--sandbox=VALUE` |
| `approval_mode` | `--approval-mode VALUE` |
| `yolo` | `--yolo` |
| `extra_argv` | appended to argv |

`cwd` is passed as the subprocess working directory. `model` maps to `--model`.

**Example**:

```python
from oauthpy import Client

result = Client("gemini").run(
    "Summarize this repository in one paragraph",
    cwd=".",
    model="gemini-2.5-flash",
    timeout=120,
)
print(result.text)
```

**Event sources**: Gemini JSONL `message` rows map to `MESSAGE`, `tool_use` / `tool_result` rows map to `TOOL`, `error` maps to `ERROR`, and `result` maps to `DONE` with best-effort usage extraction from `stats`.

## Antigravity (agy)

**Transport**: `agy-cli-jsonl` — shells out to `agy --output-format stream-json ... --print=<prompt>` and parses the newline-delimited JSON rows (`{"event": "init" | "step_update" | "result", ...}`). It does not scrape the TUI. The full argv is:

```text
agy --output-format stream-json --disable-slash-commands [--model MODEL] [--effort EFFORT]
    [--json-schema SCHEMA] [--mode MODE] [--dangerously-skip-permissions] [--sandbox]
    [--add-dir DIR ...] [extra_argv ...] --print=<prompt>
```

The prompt is always passed as `--print=<prompt>` together with `--disable-slash-commands`, so prompts that start with `/` or `-` are sent as plain text (no `agy` slash commands or skills).

**Binary lookup**: defaults to `agy` on PATH. Override with the `OAUTHPY_AGY_BINARY` environment variable.

**Install**: oauthpy requires `agy` 1.5.28 or newer (the first version with `agy login --status`) and was tested with `agy` 1.5.31. Install it with the official installer (see the [Antigravity CLI docs](https://antigravity.google/docs/getting-started?tab=cli)):

```bash
# macOS / Linux (installs ~/.local/bin/agy)
curl -fsSL https://antigravity.google/cli/install.sh | bash
```

```powershell
# Windows PowerShell
irm https://antigravity.google/cli/install.ps1 | iex
```

The optional `agy` extra (`python -m pip install "oauthpy[agy]"`) adds no Python dependencies, like the `gemini` extra.

**Auth isolation**: Antigravity uses external CLI state only, like Gemini. `agy` documents no config/auth-root override equivalent to `CODEX_HOME` or `CLAUDE_CONFIG_DIR`, so `auth_source="oauthpy"` is reported as unsupported (`reason="isolated_auth_unsupported"`). `auth_source="auto"` and `auth_source="external"` both use `agy`'s own login. oauthpy never reads, copies, or forwards `agy` credentials.

**Login/status**: `oauthpy auth login --provider agy` defaults to `--source external` and runs `agy login`, which uses browser OAuth with a paste-code fallback over SSH. `agy` stores credentials in the OS keyring, with a file-based fallback over SSH, in containers, and on WSL, so a desktop keychain login may not be visible there. `auth_status()` runs `agy login --status` with a 10 s timeout:

| `agy login --status` | `AuthStatus` |
|----------------------|--------------|
| exit 0, Google OAuth | `authenticated=True`, `mode="oauth"`, `details["auth_method"]="google-oauth"` |
| exit 0, Gemini API key | `authenticated=True`, `mode="api-key"`, `details["auth_method"]="gemini-api-key"` |
| exit 0, Application Default Credentials | `authenticated=True`, `mode="cloud"`, `details["auth_method"]="adc"` |
| exit 0, other | `authenticated=True`, `mode="unknown"`, `details["auth_method"]="unknown"` |
| exit 1 | `authenticated=False`, `details["reason"]="not_authenticated"` |
| anything else | `authenticated=False`, `details["reason"]="status_failed"` |

`AuthStatus.details` never contains the signed-in account email or raw CLI output. The other `agy` auth modes are configured in `agy` itself: Gemini API key mode uses `"modelProvider": "gemini"` in `agy`'s `settings.json` plus `GEMINI_API_KEY`, and ADC uses `AGY_ADC_AUTH=true` with gcloud application-default credentials.

**Child environment**: for `agy login --status` and runs (not for the interactive `agy login`), oauthpy sets `AGY_CLI_DISABLE_AUTO_UPDATE=true` in the `agy` child process environment unless the caller's `env` argument or the process environment already defines it. This keeps `agy`'s detached auto-updater from starting during programmatic runs, as Google recommends for orchestrated use. oauthpy never mutates `os.environ`.

**Model and effort defaults**: oauthpy sets no default model, so `agy` uses the model saved in its own settings. oauthpy passes `--effort low` only when neither `model=` nor `provider_options["reasoning_effort"]` is given, because `agy` model ids encode effort (for example `gemini-4-neon-high`) and `agy` rejects some combinations (`--model gemini-4-neon-high conflicts with --effort=low`). If `agy` rejects the default `--effort` at startup, for example because the saved default model is an Orchestrator model (`--effort is not supported for model ...`), oauthpy reruns once without `--effort` before any event is emitted. An explicit `reasoning_effort` is always forwarded as given, so `agy` rejects it with a `ProtocolError` when the selected (or saved default) model does not support an effort setting.

Effort values are `none`, `low`, `medium`, `high`, `xhigh`, and `max`. Model ids are plan-dependent; examples are `gemini-4-neon-medium`, `gemini-4-neon-high`, `gemini-4-hydrogen-medium`, `gemini-4-carbon-medium`, `gemini-pro-orchestrator`, `claude-sonnet-5-5-medium`, and `claude-opus-5-5-medium`. `agy models` lists the ids available to an account.

**Supported `provider_options` keys**:

| Key | Maps to `agy` flag |
|-----|--------------------|
| `reasoning_effort` | `--effort VALUE` |
| `output_format` | `--json-schema SCHEMA` for `{"type": "json_schema", "schema": {...}}` |
| `mode` | `--mode accept-edits` / `auto` / `plan` |
| `dangerously_skip_permissions` (bool) | `--dangerously-skip-permissions` |
| `sandbox` (bool) | `--sandbox` |
| `add_dir` (str or list) | repeated `--add-dir DIR` |
| `extra_argv` (list) | inserted before the final `--print=` |

Unknown keys raise `ProtocolError` pointing to `extra_argv`. Use `extra_argv` for other `agy` flags, for example `["--conversation", "<id>"]` to resume a conversation, `["--agent", "<name>"]`, `["--settings", "<json>"]`, or `["--print-timeout", "10m"]`. The shared retry keys (`max_retries`, ...) work as for all providers.

`cwd` is passed as the subprocess working directory. `model` maps to `--model`.

**Example**:

```python
from oauthpy import Client

result = Client("agy").run(
    "Summarize this repository in one paragraph",
    cwd=".",
    timeout=180,
)
print(result.text)
```

**Structured output** uses the same call shape as Claude:

```python
from oauthpy import Client

schema = {
    "type": "object",
    "properties": {
        "relationship": {"type": "integer"},
        "unrelated": {"type": "integer"},
    },
    "required": ["relationship", "unrelated"],
}

result = Client("agy").run(
    "Classify whether these two terms are related",
    cwd=".",
    timeout=180,
    provider_options={"output_format": {"type": "json_schema", "schema": schema}},
)
print(result.text)  # compact JSON, e.g. {"relationship":0,"unrelated":1}
```

oauthpy passes the schema as `--json-schema`, and `RunResult.text` is the compact JSON of `agy`'s `result.structured_output`.

**Permissions**: `agy`'s headless mode never prompts. Runs default to `agy`'s Auto mode where available; in testing, `agy` edited files, wrote outside the workspace, and ran shell commands without approval. Actions that would need approval are soft-denied (the run still exits 0) and listed in `result.denied_actions`. `agy` includes that field only when something was denied, so read it safely: `((result.events[-1].raw or {}).get("result") or {}).get("denied_actions", [])`. Only point oauthpy at directories you trust, and restrict `agy` with its permission settings, `mode`, or `sandbox`.

**Event sources**: mapping from `agy` stream-json rows:

| `agy` row | `EventKind` |
|-----------|-------------|
| `agent_response` step (`text_delta`) | `MESSAGE` (incremental fragments; concatenate without separators) |
| completed `run_command` tool step | `COMMAND` (the command line) |
| completed `write_file` / `edit_file` tool step | `FILE_CHANGE` (the path) |
| other completed tool steps and subagents | `TOOL` (the tool name) |
| `ACTIVE` (in-progress) tool and subagent rows | `MESSAGE` with `text=None` (one event per tool call is reported, on completion) |
| failed steps, `error_message` steps, tool errors | `ERROR` |
| `result` with a status other than `SUCCESS` | `ERROR` |
| `result` with status `SUCCESS` | `DONE` (final response without trailing newline, or compact JSON for schema runs) |
| `init`, `user_input`, `checkpoint`, `finish`, `system_message`, *unknown* | `MESSAGE` with `text=None` |

There are no `REASONING` or `PLAN` events: `agy`'s headless output has no reasoning text, only thinking token counts. `RunResult.text` is the final response, and `RunResult.usage` comes from `result.usage` (input, output, and total tokens). `conversation_id`, `num_turns`, `duration_seconds`, `usage.thinking_tokens`, and (only when something was denied) `denied_actions` are on `RunResult.events[-1].raw["result"]` when `agy` printed a final `result` row; if it did not, the last event is a synthetic `DONE` with `raw=None`.

**Errors**: a missing binary raises `ProviderNotInstalledError` with the install link. A run without an `agy` login raises `AuthRequiredError` with a hint to run `oauthpy auth login --provider agy` or `agy login`. Other failures (exit 1 for an invalid model or schema, exit 2 for usage errors, exit 3 for agent errors with an `AGY_ERROR: {...}` stderr line) raise `ProtocolError` with a redacted, email-masked stderr tail; `flag provided but not defined` adds a hint to run `agy update`.

**Timeouts**: oauthpy's `timeout` argument is the single bound and kills the `agy` process tree. `agy`'s own `--print-timeout` defaults to unlimited and oauthpy does not set it; pass it through `extra_argv` if needed. Set a `timeout` for unattended runs.

**Conversations and quota**: every run creates a conversation in the user's `agy` history (manage it with `agy conversations list` / `agy conversations clean`) and uses the user's Antigravity plan quota.

**Windows**: not verified locally. oauthpy assumes the `agy.exe` from the PowerShell installer. An unauthenticated run in a console may wait for interactive OAuth (up to `agy`'s own 60 s limit) instead of failing fast. Prompts are passed as argv, so Windows command-line length limits apply, as for `codex` and `gemini`.

## Running streams manually

```python
import asyncio
from oauthpy import Client, EventKind

async def main() -> None:
    async for ev in Client("codex").stream("Write a hello-world", cwd="."):
        if ev.kind is EventKind.MESSAGE and ev.text:
            print(ev.text)
        elif ev.kind is EventKind.COMMAND and ev.text:
            print(f"[$] {ev.text}")
        elif ev.kind is EventKind.ERROR:
            print(f"[!] {ev.text}")

asyncio.run(main())
```
