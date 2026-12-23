"""Uploads in tests. An upload only queues a report (old#502): its answer says `queued`, with no
preview, and the worker reads the file after the response (a test client runs it before `post`
returns). These helpers read each file again, so a test sees what the upload used to answer."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from tik.api import import_queue


def previews_made() -> None:
    """Wait for the worker threads. A change to a property's values starts one, which makes its
    waiting files' previews again: until it ends, the preview read is the one from before."""
    for thread in import_queue.running_threads():
        thread.join(timeout=30)
        assert not thread.is_alive(), "the import queue's worker didn't end"


def settled(
    client: TestClient, results: list[dict[str, Any]], headers: dict[str, str] | None = None
) -> dict[str, dict[str, Any]]:
    """What each uploaded file became, by file name: a report is read again from its import (a
    failed one shows as the upload's error); a price or track file's answer is as it was."""
    out: dict[str, dict[str, Any]] = {}
    for result in results:
        queued = result["staged"]
        if queued is not None:
            assert queued["status"] == "queued" and queued["preview"] is None, queued
            now = client.get(f"/api/imports/{queued['id']}", headers=headers).json()
            if now["status"] == "failed":
                result = result | {"staged": None, "error": now["error"]}
            else:
                result = result | {"staged": now}
        out[result["file_name"]] = result
    return out


def settle_one(
    client: TestClient, result: dict[str, Any], headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return settled(client, [result], headers)[result["file_name"]]
