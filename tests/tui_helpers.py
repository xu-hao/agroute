"""Helpers for tests that drive `agr tui`."""

from __future__ import annotations

from textual.worker import WorkerCancelled


async def settle(app, pilot) -> None:
    """Wait until the background loads started so far have finished and are on screen.

    One `pilot.pause()` only empties the message queue: a snapshot or a message log that a
    thread still reads is not shown yet. A load replaced by a newer one counts as finished.
    """
    await pilot.pause()
    for worker in list(app.workers):
        try:
            await worker.wait()
        except WorkerCancelled:
            pass
    await pilot.pause()
