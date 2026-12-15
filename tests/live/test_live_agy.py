"""Live smoke test — requires a real Antigravity ``agy`` CLI that is signed in.

Skipped unless the ``OAUTHPY_LIVE_AGY=1`` environment variable is set AND the ``agy`` binary
is on PATH. Each run creates a conversation in your agy history and uses your plan quota.
Run:

.. code-block:: bash

    OAUTHPY_LIVE_AGY=1 pytest -m live_agy
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from oauthpy import Client, EventKind

pytestmark = [
    pytest.mark.live_agy,
    pytest.mark.skipif(
        os.environ.get("OAUTHPY_LIVE_AGY") != "1" or shutil.which("agy") is None,
        reason="OAUTHPY_LIVE_AGY=1 not set or `agy` not on PATH",
    ),
    # The project-wide pytest timeout is 60 s; a cold agy run can take longer.
    pytest.mark.timeout(180),
]


async def test_live_auth_status_signed_in_without_email() -> None:
    status = await Client("agy").auth_status()
    assert status.installed is True
    assert status.authenticated is True
    assert "@" not in json.dumps(status.details)


async def test_live_run_simple_prompt(tmp_path: Path) -> None:
    result = await Client("agy").run(
        "Reply with just the word 'oauthpy-smoke' and nothing else.",
        cwd=tmp_path,
        timeout=120.0,
    )
    kinds = [event.kind for event in result.events]
    assert result.transport == "agy-cli-jsonl"
    assert kinds.count(EventKind.DONE) == 1
    assert kinds[-1] is EventKind.DONE
    assert result.text
    assert result.usage is not None
