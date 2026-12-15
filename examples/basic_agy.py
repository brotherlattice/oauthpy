"""One-shot prompt to Google Antigravity via the official `agy` CLI.

Prerequisite:
    1. Install the Antigravity CLI: https://antigravity.google/docs/getting-started?tab=cli
    2. `agy login` or `oauthpy auth login --provider agy`

Note: agy's headless mode may edit files and run commands in ``cwd`` without asking.
"""

from __future__ import annotations

from oauthpy import Client


def main() -> None:
    client = Client("agy")
    if not client.available():
        status = client.auth_status()
        print(
            f"agy not ready: installed={status.installed} "
            f"authenticated={status.authenticated} mode={status.mode}"
        )
        print("Run `oauthpy auth login --provider agy` or `agy login`.")
        return

    result = client.run(
        "Summarize this repository in one paragraph.",
        cwd=".",
        timeout=180,
    )
    print(result.text)
    print(f"\n[{len(result.events)} events, {result.elapsed_s:.1f}s]")


if __name__ == "__main__":
    main()
