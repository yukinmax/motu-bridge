"""App startup and shutdown, with the MOTU and the panel replaced by idle stand-ins."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

import api
import supervisors
from helpers import wait_forever

MOTU_ENDPOINTS = (api.motu_ds, api.motu_ms)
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
    loop idles. The real MOTU supervisor runs over idle endpoints, and the panel
    supervisor idles."""
    for endpoint in MOTU_ENDPOINTS:
        monkeypatch.setattr(endpoint, "refresh", AsyncMock())
        monkeypatch.setattr(endpoint, "poll", idle)
    monkeypatch.setattr(api.panel_supervisor, "run", idle)
    # The MOTU supervisor stays synced, so each test starts with a new one.
    monkeypatch.setattr(
        api, "motu_supervisor", supervisors.MotuSupervisor(*MOTU_ENDPOINTS)
    )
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


@pytest.mark.usefixtures("idle_app")
async def test_the_panel_supervisor_starts_after_the_motu_sync(monkeypatch):
    """Startup syncs both MOTU endpoints without handling the changes, and the
    panel supervisor starts after that."""
    synced_at_panel_supervisor_start: list[bool] = []

    async def run_panel_supervisor() -> None:
        synced_at_panel_supervisor_start.append(
            all(endpoint.refresh.await_count for endpoint in MOTU_ENDPOINTS)
        )
        await wait_forever()

    monkeypatch.setattr(api.panel_supervisor, "run", run_panel_supervisor)
    assert await run_app() < SHUTDOWN_TIMEOUT / 2
    assert synced_at_panel_supervisor_start == [True]
    for endpoint in MOTU_ENDPOINTS:
        endpoint.refresh.assert_awaited_once_with(handle_changes=False)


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
