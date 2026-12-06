"""App shutdown, with the MOTU and the panel replaced by idle stand-ins."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

import api
from helpers import wait_forever

LOOPS = (
    (api.panel_supervisor, "run"),
    (api.motu_ds, "poll"),
    (api.motu_ms, "poll"),
)
# What run_loops stops, besides cancelling the loops.
STOPPABLE = (api.motu_ds, api.motu_ms)
# Quart's shutdown timeout for these tests. A shutdown that waits for the loops
# takes this long, and one that stops them takes a fraction of it.
SHUTDOWN_TIMEOUT = 2


async def idle(*_args, **_kwargs) -> None:
    """A loop that runs until it is cancelled."""
    await wait_forever()


async def fail(*_args, **_kwargs) -> None:
    """A loop that fails as soon as it starts."""
    raise RuntimeError("boom")


@pytest.fixture
def idle_app(monkeypatch) -> None:
    """The app with no MOTU or panel behind it: startup does no I/O and every
    loop idles."""
    for endpoint in (api.motu_ds, api.motu_ms):
        monkeypatch.setattr(endpoint, "refresh", AsyncMock())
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


@pytest.mark.usefixtures("idle_app")
async def test_shutdown_stops_the_loops_at_once():
    assert await run_app() < SHUTDOWN_TIMEOUT / 2
    assert all(owner._stopped for owner in STOPPABLE)


@pytest.mark.usefixtures("idle_app")
async def test_the_panel_is_left_to_the_supervisor(monkeypatch):
    """Startup does not wait for the panel to connect. run_loops starts the
    supervisor, which connects the panel, runs its loops and disconnects it, and
    neither startup, run_loops nor shutdown does any of that itself."""
    supervisor_run = AsyncMock(side_effect=idle)
    monkeypatch.setattr(api.panel_supervisor, "run", supervisor_run)
    panel_calls = {
        name: AsyncMock()
        for name in ("connect", "handle_requests", "process_buffers", "disconnect")
    }
    for name, call in panel_calls.items():
        monkeypatch.setattr(api.skaarhoj_panel, name, call)
    assert await run_app() < SHUTDOWN_TIMEOUT / 2
    supervisor_run.assert_awaited_once()
    assert [name for name, call in panel_calls.items() if call.called] == []


@pytest.mark.usefixtures("idle_app")
async def test_a_failing_loop_is_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(api.panel_supervisor, "run", fail)
    assert await run_app() < SHUTDOWN_TIMEOUT / 2
    failures = [r for r in caplog.records if r.name == "api"]
    assert [r.exc_info[0] for r in failures] == [RuntimeError]
    assert "panel supervisor" in failures[0].getMessage()
