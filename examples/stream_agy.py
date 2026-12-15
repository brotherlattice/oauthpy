"""Stream events from the Antigravity CLI (`agy`) as they arrive."""

from __future__ import annotations

import asyncio

from oauthpy import Client, EventKind


async def main() -> None:
    async for event in Client("agy").stream(
        "List the top-level files in this repo.",
        cwd=".",
        timeout=180,
    ):
        if event.kind is EventKind.MESSAGE and event.text:
            # agy streams incremental text fragments; print them without separators.
            print(event.text, end="", flush=True)
        elif event.kind in (EventKind.TOOL, EventKind.COMMAND, EventKind.FILE_CHANGE):
            print(f"\n[{event.kind.value}] {event.text}")
        elif event.kind is EventKind.ERROR:
            print(f"\n[err] {event.text}")
        elif event.kind is EventKind.DONE:
            print("\n[done]")


if __name__ == "__main__":
    asyncio.run(main())
