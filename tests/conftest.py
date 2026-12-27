"""Fixtures for the MOTU, its HTTP API and the panel. The fakes they build are
in fakes.py."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

import motu
import raw_panel
from fakes import (
    FakeHTTP,
    FakeMotuServer,
    FakeStore,
    PanelServer,
    RecordingHandler,
    RecordingPanel,
)
from helpers import (
    RAW_PANEL_EMPTY_TOPOLOGY_LINE,
    RAW_PANEL_MODEL_LINE,
    SUPERVISOR_MAX_RETRY_INTERVAL,
    SUPERVISOR_MIN_RETRY_INTERVAL,
    handle_raw_panel_lines,
)
from supervisors import PanelSupervisor, SupervisedPanel

DATASTORE = json.loads((Path(__file__).parent / "fixtures/datastore.json").read_text())


@pytest.fixture
def no_settings_environment(monkeypatch) -> None:
    """No MOTU_BRIDGE_* environment variable, so Settings() reads the defaults."""
    for name in [name for name in os.environ if name.startswith("MOTU_BRIDGE_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def store() -> FakeStore:
    """A store loaded with tests/fixtures/datastore.json."""
    return FakeStore(dict(DATASTORE))


@pytest.fixture
def http() -> FakeHTTP:
    return FakeHTTP()


@pytest.fixture
def recorder() -> RecordingHandler:
    """A handler that records the changes it receives."""
    return RecordingHandler()


@pytest.fixture
def panel_settings() -> dict:
    """RawPanel settings with no waits, for an unreachable host."""
    return {
        "host": "panel.invalid",
        "port": 9923,
        "delay": 0,
        "idle_sleep": 0.001,
        "sleep_timeout": 0,
        "sleep_mode": 0,
        "sleep_screen_saver": 0,
        "panel_brightness": (4, 2),
        "panel_dimmed_gain": 20,
        "connect_timeout": 1,
        "send_timeout": 1,
        "wakeup_min_interval": 0,
    }


@pytest.fixture
def panel(request, panel_settings, recorder) -> RecordingPanel:
    """A RecordingPanel that records sends and never connects, for unit tests,
    with the recorder fixture as its change handler. Override settings with
    indirect parametrization."""
    panel = RecordingPanel(**{**panel_settings, **getattr(request, "param", {})})
    panel.add_change_handler(recorder)
    return panel


@pytest.fixture
def connected_panel(panel) -> RecordingPanel:
    """The panel fixture, marked as connected. It still records what it sends."""
    panel.connected = True
    return panel


@pytest.fixture
async def ready_panel(connected_panel) -> RecordingPanel:
    """The connected panel after its session start, with no components."""
    await handle_raw_panel_lines(
        connected_panel, RAW_PANEL_MODEL_LINE, RAW_PANEL_EMPTY_TOPOLOGY_LINE
    )
    return connected_panel


@pytest.fixture
def short_availability_report_settle_delay(monkeypatch) -> None:
    """A short wait before the panel reports the controls that its map
    reports as available, so that a test waits for it without slowing the suite."""
    monkeypatch.setattr(raw_panel, "_AVAILABILITY_REPORT_SETTLE_DELAY", 0.02)


@pytest.fixture
async def motu_server() -> AsyncIterator[FakeMotuServer]:
    """A FakeMotuServer, the MOTU's HTTP API, listening on a free local port."""
    server = FakeMotuServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def motu_http() -> AsyncIterator[motu.HTTPClient]:
    http = motu.HTTPClient(connector_limit=1)
    await http.start()
    yield http
    await http.close()


@pytest.fixture
def motu_datastore(motu_server, motu_http) -> motu.DataStore:
    """A DataStore that talks to the fake MOTU server over real HTTP."""
    return motu.DataStore(
        motu_http,
        host=motu_server.host,
        port=motu_server.port,
        refresh_timeout=None,
        mutate_timeout=2,
        mutate_retries=0,
        mutate_retry_interval=0,
    )


@pytest.fixture
def motu_meters(motu_server, motu_http) -> motu.Meters:
    """Meters that talk to the fake MOTU server over real HTTP."""
    return motu.Meters(
        motu_http,
        host=motu_server.host,
        port=motu_server.port,
        refresh_timeout=None,
        idle_interval=0,
    )


@pytest.fixture
async def panel_server() -> AsyncIterator[PanelServer]:
    """A PanelServer, the device side, listening on a free local port."""
    server = PanelServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def panel_client(
    panel_server: PanelServer, panel_settings: dict
) -> AsyncIterator[raw_panel.RawPanel]:
    """A real RawPanel, the client side, pointed at panel_server and not
    connected yet."""
    client = raw_panel.RawPanel(
        **{**panel_settings, "host": "127.0.0.1", "port": panel_server.port}
    )
    yield client
    await client.disconnect()


@pytest.fixture
async def supervise() -> AsyncIterator[Callable[[SupervisedPanel], asyncio.Task]]:
    """Start a PanelSupervisor for a panel as a task, with the test retry
    intervals. The tasks still running are cancelled at teardown."""
    tasks: list[asyncio.Task] = []

    def start(panel: SupervisedPanel) -> asyncio.Task:
        supervisor = PanelSupervisor(
            panel,
            min_retry_interval=SUPERVISOR_MIN_RETRY_INTERVAL,
            max_retry_interval=SUPERVISOR_MAX_RETRY_INTERVAL,
        )
        task = asyncio.create_task(supervisor.run(), name="panel supervisor")
        tasks.append(task)
        return task

    yield start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
