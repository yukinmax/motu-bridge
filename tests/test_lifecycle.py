"""App shutdown, with the MOTU and the panel replaced by idle stand-ins."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

import api

LOOPS = (
    (api.skaarhoj_panel, "handle_requests"),
    (api.skaarhoj_panel, "process_buffers"),
    (api.motu_ds, "poll"),
    (api.motu_ms, "poll"),
)
STOPPABLE = {owner for owner, _ in LOOPS}
# Quart's shutdown timeout for these tests. A shutdown that waits for the loops
# takes this long, and one that stops them takes a fraction of it.
SHUTDOWN_TIMEOUT = 2


async def idle(*args, **kwargs) -> None:
    """A loop that runs until it is cancelled."""
    await asyncio.Event().wait()


async def fail(*args, **kwargs) -> None:
    """A loop that fails as soon as it starts."""
    raise RuntimeError("boom")


@pytest.fixture
def idle_app(monkeypatch) -> None:
    """The app with no MOTU or panel behind it: startup does no I/O and every
    loop idles."""
    for endpoint in (api.motu_ds, api.motu_ms):
        monkeypatch.setattr(endpoint, "refresh", AsyncMock())
    monkeypatch.setattr(api.skaarhoj_panel, "connect", AsyncMock())
    for owner, name in LOOPS:
        monkeypatch.setattr(owner, name, idle)
    # stop() is final, so restore the flags it sets.
    for owner in STOPPABLE:
        monkeypatch.setattr(owner, "_stopped", False)
    monkeypatch.setitem(
        api.app.config, "BACKGROUND_TASK_SHUTDOWN_TIMEOUT", SHUTDOWN_TIMEOUT
    )


async def run_app() -> float:
    """Start the app, let the loops start, shut it down; seconds the shutdown took."""
    async with api.app.test_app():
        await asyncio.sleep(0.01)
        started = time.perf_counter()
    return time.perf_counter() - started


async def test_shutdown_stops_the_loops_at_once(idle_app):
    assert await run_app() < SHUTDOWN_TIMEOUT / 2
    assert all(owner._stopped for owner in STOPPABLE)


async def test_a_failing_loop_is_logged_once(idle_app, monkeypatch, caplog):
    monkeypatch.setattr(api.skaarhoj_panel, "process_buffers", fail)
    assert await run_app() < SHUTDOWN_TIMEOUT / 2
    failures = [r for r in caplog.records if r.name == "api"]
    assert [r.exc_info[0] for r in failures] == [RuntimeError]
    assert "panel buffers" in failures[0].getMessage()
