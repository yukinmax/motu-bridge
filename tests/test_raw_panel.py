"""RAW panel messages, incoming requests and the TCP connection."""

import asyncio
import logging
import socket
from contextlib import asynccontextmanager, suppress
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest

import raw_panel
from fakes import FailingDrain, RecordingHandler, RecordingPanel
from feeds import FEED_PANEL_MAP
from helpers import (
    INIT_COMMANDS,
    RAW_PANEL_EMPTY_TOPOLOGY_LINE,
    RAW_PANEL_MAP_LINES,
    RAW_PANEL_MODEL_LINE,
    RAW_PANEL_SESSION_START_LINES,
    RAW_PANEL_SLEEPING_MAP_LINES,
    RAW_PANEL_TOPOLOGY_LINE,
    WAIT_TIMEOUT,
    handle_raw_panel_lines,
    handle_raw_panel_lines_one_per_turn,
    raw_panel_sent_line,
    wait_forever,
    wait_until_panel_hwcids_availability_reported,
)

# Panel settings that RawPanel.initialize() sends, in order. The sleep timeout
# is not among them: the panel's reply to GetSleepTimeout decides it.
INIT_PANEL_SETTINGS_COMMANDS = (
    "SetSleepMode",
    "SetSleepScreenSaver",
    "PanelBrightness",
    "SetDimmedGain",
)
# One more than asyncio's default stream limit, which receive() reads under.
OVERSIZED_LINE_LENGTH = 2**16 + 1
OVERSIZED_LINE_MESSAGE = "Dropped a panel line over the stream limit"
# Bytes that are not UTF-8, and what receive() logs for the line they make up.
UNDECODABLE_LINE = b"\xff\xfe"
UNDECODABLE_LINE_MESSAGE = f"Undecodable panel data: {UNDECODABLE_LINE + b'\r\n'!r}"
# Seconds a test lets the wait for the connection to close run.
SHORT_CLOSE_TIMEOUT = 0.01


class FailingRecordingHandler(RecordingHandler):
    """A RecordingHandler whose change handler raises for one control."""

    def __init__(self, failing_hwcid: str) -> None:
        super().__init__()
        self.failing_hwcid = failing_hwcid

    async def on_change(self, data: dict, *, feed: str, origin=None) -> None:
        if data["hwcid"] == self.failing_hwcid:
            raise RuntimeError("boom")
        await super().on_change(data, feed=feed, origin=origin)


def map_change(*hwcids: int) -> tuple[dict, str, None]:
    """The change that reports hwcids, as RecordingHandler records it."""
    return {"hwcids": frozenset(hwcids)}, FEED_PANEL_MAP, None


@asynccontextmanager
async def running_panel_process_buffers(panel: raw_panel.RawPanel):
    """Start process_buffers() and cancel it when the block ends."""
    task = asyncio.create_task(panel.process_buffers())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        pytest.param("Down", "Down", id="plain"),
        pytest.param("State:Down", "Down", id="prefixed"),
        pytest.param("Abs:600", "600", id="absolute"),
    ],
)
def test_normalize_hwc_value(value, normalized):
    assert raw_panel.normalize_hwc_value(value) == normalized


MODE_4 = {"HWCMode": {"State": 4}}
COLOR_8 = {"HWCColor": {"ColorIndex": {"Index": 8}}}


@pytest.mark.parametrize(
    ("messages", "batched"),
    [
        pytest.param([], None, id="none"),
        pytest.param([{"HWCIDs": [1], **MODE_4}], {"HWCIDs": [1], **MODE_4}, id="one"),
        pytest.param(
            [{"HWCIDs": [1], **MODE_4}, {"HWCIDs": [2], **MODE_4}],
            {"HWCIDs": [1, 2], **MODE_4},
            id="same-body",
        ),
        pytest.param(
            [
                {"HWCIDs": [1], **MODE_4},
                {"HWCIDs": [2], **COLOR_8},
                {"HWCIDs": [3], **MODE_4},
            ],
            [{"States": [{"HWCIDs": [1, 3], **MODE_4}, {"HWCIDs": [2], **COLOR_8}]}],
            id="different-bodies",
        ),
    ],
)
def test_batch_hwc(messages, batched):
    assert raw_panel.RawPanel.batch_hwc(messages) == batched


@pytest.mark.parametrize(
    ("builder", "args", "kwargs", "message"),
    [
        pytest.param(
            "hwc_mode", (1,), {}, {"HWCIDs": [1], "HWCMode": {}}, id="mode-off"
        ),
        pytest.param(
            "hwc_mode",
            (1,),
            {"state": 4, "blink_pattern": 2, "output": True},
            {"HWCIDs": [1], "HWCMode": {"State": 4, "BlinkPattern": 2, "Output": True}},
            id="mode",
        ),
        pytest.param(
            "hwc_fader",
            (13, 0),
            {},
            {"HWCIDs": [13], "HWCExtended": {"Interpretation": 5}},
            id="fader-bottom",
        ),
        pytest.param(
            "hwc_fader",
            (13, 645),
            {},
            {"HWCIDs": [13], "HWCExtended": {"Interpretation": 5, "Value": 645}},
            id="fader",
        ),
        pytest.param(
            "hwc_color",
            (1,),
            {"index": 8},
            {"HWCIDs": [1], **COLOR_8},
            id="color-index",
        ),
        pytest.param(
            "hwc_color",
            (1,),
            {"index": 8, "red": {"Value": 1}},
            {"HWCIDs": [1], "HWCColor": {"ColorRGB": {"Red": {"Value": 1}}}},
            id="color-rgb-wins",
        ),
        pytest.param(
            "hwc_text",
            (29,),
            {"title": "Mic", "text1": " -5.0", "solid_header": True, "formatting": 7},
            {
                "HWCIDs": [29],
                "HWCText": {
                    "Title": "Mic",
                    "SolidHeaderBar": True,
                    "TextLine1": " -5.0",
                    "Formatting": 7,
                },
            },
            id="text",
        ),
        pytest.param(
            "hwc_meter",
            (37,),
            {},
            {"HWCIDs": [37], "Processors": {"Audiometer": {}}},
            id="meter-empty",
        ),
        pytest.param(
            "hwc_meter",
            (37,),
            {"mono": True, "data1": 500, "peak1": 600},
            {
                "HWCIDs": [37],
                "Processors": {
                    "Audiometer": {
                        "Mono": True,
                        "Data1": 500,
                        "Peak1": 600,
                        "W": 176,
                        "H": 32,
                    }
                },
            },
            id="meter",
        ),
        pytest.param(
            "cmd_wakeup", (), {}, [{"Command": {"WakeUp": True}}], id="wakeup"
        ),
        pytest.param(
            "cmd_set_sleep_timeout",
            (0,),
            {},
            [{"Command": {"SetSleepTimeout": {}}}],
            id="sleep-timeout-default",
        ),
        pytest.param(
            "cmd_set_sleep_timeout",
            (600000,),
            {},
            [{"Command": {"SetSleepTimeout": {"Value": 600000}}}],
            id="sleep-timeout",
        ),
        pytest.param(
            "cmd_set_panel_brightness",
            (),
            {"leds": 4, "oleds": 0},
            [{"Command": {"PanelBrightness": {"LEDs": 4}}}],
            id="brightness",
        ),
    ],
)
def test_message_builders(panel, builder, args, kwargs, message):
    assert getattr(panel, builder)(*args, **kwargs) == message


# ---------------------------------------------------------------------------
# Requests from the panel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_line", "attribute", "value"),
    [
        pytest.param(
            "_model=SK_WAVEBOARD", "info", {"model": "SK_WAVEBOARD"}, id="info"
        ),
        pytest.param(
            "_sleepTimer=600000", "info", {"panel_sleep_timeout": 600000}, id="sleep"
        ),
        pytest.param("map=13:1", "_panel_map", {"13": "1"}, id="map"),
        pytest.param(
            '_panelTopology_HWC={"HWc": []}',
            "_panel_topology",
            {"HWC": {"HWc": []}},
            id="topology",
        ),
    ],
)
async def test_handle_request(panel, request_line, attribute, value):
    await panel.handle_request(request_line)
    state = getattr(panel, attribute)
    assert {k: state[k] for k in value} == value


@pytest.mark.parametrize(
    ("panel", "reports", "sent", "logs"),
    [
        # The panel reports a different timeout, the bridge sets it, and the
        # panel's echo confirms it: one info line for the cycle.
        pytest.param(
            {"sleep_timeout": 600},
            ["_sleepTimer=0", "_sleepTimer=600000"],
            [[{"Command": {"SetSleepTimeout": {"Value": 600000}}}]],
            [
                ("INFO", "Panel sleep timeout is 0 ms, setting it to 600000 ms"),
                ("INFO", "Panel sleep timeout is 600000 ms, as configured"),
            ],
            id="differs-then-confirmed",
        ),
        pytest.param(
            {"sleep_timeout": 600},
            ["_sleepTimer=600000"],
            [],
            [("INFO", "Panel sleep timeout is 600000 ms, as configured")],
            id="matches",
        ),
        pytest.param(
            {"sleep_timeout": 0},
            ["_sleepTimer=300000", "_sleepTimer=0"],
            [[{"Command": {"SetSleepTimeout": {}}}]],
            [
                ("INFO", "Panel sleep timeout is 300000 ms, setting it to 0 ms"),
                ("INFO", "Panel sleep timeout is 0 ms, as configured"),
            ],
            id="zero-disables-sleep",
        ),
        pytest.param(
            {"sleep_timeout": None},
            ["_sleepTimer=300000", "_sleepTimer=300000", "_sleepTimer=0"],
            [],
            [
                ("INFO", "Panel sleep timeout: 300000 ms"),
                ("INFO", "Panel sleep timeout: 300000 -> 0 ms"),
            ],
            id="unset",
        ),
    ],
    indirect=["panel"],
)
async def test_reported_sleep_timeout_sets_it_when_it_differs(
    panel, caplog, reports, sent, logs
):
    """The panel's _sleepTimer report sets the sleep timeout only when the
    setting is set and differs from the reported value. An unchanged report
    is ignored."""
    with caplog.at_level(logging.DEBUG, logger="raw_panel"):
        for report in reports:
            await panel.handle_request(report)
    assert panel.sent == sent
    assert [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if "Panel sleep timeout" in r.getMessage()
    ] == logs


@pytest.mark.parametrize(
    "request_line",
    [
        pytest.param("", id="empty"),
        pytest.param("nack", id="nack"),
        pytest.param("garbage", id="invalid"),
        pytest.param("Unknown=1", id="unknown-command"),
    ],
)
async def test_handle_request_ignores(panel, request_line):
    await panel.handle_request(request_line)
    assert set(panel.info.values()) == {None}
    assert panel._hw_change_buffer == {}


async def test_handle_request_tracks_the_sleep_state(panel):
    await panel.handle_request("_isSleeping=1")
    assert panel.info["isSleeping"] is True
    await panel.handle_request("_isSleeping=0")
    assert panel.info["isSleeping"] is False


# ---------------------------------------------------------------------------
# Readiness: the session start is done on this connection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "ready"),
    [
        pytest.param(
            RAW_PANEL_SESSION_START_LINES,
            True,
            id="model-topology-and-map",
        ),
        pytest.param(
            [*RAW_PANEL_MAP_LINES, RAW_PANEL_TOPOLOGY_LINE, RAW_PANEL_MODEL_LINE],
            True,
            id="map-first",
        ),
        pytest.param(
            [RAW_PANEL_TOPOLOGY_LINE, *RAW_PANEL_MAP_LINES], False, id="no-model"
        ),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, *RAW_PANEL_MAP_LINES], False, id="no-topology"
        ),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, RAW_PANEL_TOPOLOGY_LINE], False, id="no-map"
        ),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, RAW_PANEL_TOPOLOGY_LINE, "map=1:1"],
            False,
            id="map-lacks-a-component",
        ),
        pytest.param(
            [
                RAW_PANEL_MODEL_LINE,
                RAW_PANEL_TOPOLOGY_LINE,
                *RAW_PANEL_MAP_LINES,
                "map=9:9",
            ],
            True,
            id="extra-map-entry",
        ),
        pytest.param(
            [
                RAW_PANEL_MODEL_LINE,
                RAW_PANEL_TOPOLOGY_LINE,
                *RAW_PANEL_SLEEPING_MAP_LINES,
            ],
            True,
            id="all-controls-unavailable",
        ),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, RAW_PANEL_EMPTY_TOPOLOGY_LINE],
            True,
            id="no-components",
        ),
        pytest.param(
            [
                RAW_PANEL_MODEL_LINE,
                '_panelTopology_HWC={"HWc":[{"txt":"x"},{"id":1}]}',
                "map=1:1",
            ],
            True,
            id="component-without-an-id",
        ),
    ],
)
async def test_ready_when_the_session_start_is_done(connected_panel, lines, ready):
    await handle_raw_panel_lines(connected_panel, *lines)
    assert connected_panel.ready is ready


async def test_not_ready_while_the_panel_is_not_connected(panel):
    await handle_raw_panel_lines(panel, *RAW_PANEL_SESSION_START_LINES)
    assert not panel.ready


async def test_ready_is_logged_once(connected_panel, caplog):
    with caplog.at_level(logging.INFO, logger="raw_panel"):
        await handle_raw_panel_lines(
            connected_panel,
            RAW_PANEL_MODEL_LINE,
            RAW_PANEL_TOPOLOGY_LINE,
            *RAW_PANEL_MAP_LINES,
            "map=9:9",
        )
    assert caplog.text.count("is ready") == 1


async def test_sleep_does_not_change_ready(connected_panel):
    """A sleeping panel reports its map entries as 0, and keeps its session."""
    await handle_raw_panel_lines(connected_panel, *RAW_PANEL_SESSION_START_LINES)
    await handle_raw_panel_lines(
        connected_panel, "_isSleeping=1", *RAW_PANEL_SLEEPING_MAP_LINES
    )
    assert connected_panel.ready
    await handle_raw_panel_lines(connected_panel, "_isSleeping=0", *RAW_PANEL_MAP_LINES)
    assert connected_panel.ready


async def test_ready_stays_set_when_the_topology_grows(connected_panel):
    await handle_raw_panel_lines(connected_panel, *RAW_PANEL_SESSION_START_LINES)
    await handle_raw_panel_lines(
        connected_panel, '_panelTopology_HWC={"HWc":[{"id":3}]}'
    )
    assert connected_panel.ready


async def test_wait_ready_waits_for_the_session_start(connected_panel):
    *first_map_lines, last_map_line = RAW_PANEL_MAP_LINES
    await handle_raw_panel_lines(
        connected_panel,
        RAW_PANEL_MODEL_LINE,
        RAW_PANEL_TOPOLOGY_LINE,
        *first_map_lines,
    )
    waiting = asyncio.create_task(connected_panel.wait_ready())
    await asyncio.sleep(0)
    assert not waiting.done()
    await handle_raw_panel_lines(connected_panel, last_map_line)
    async with asyncio.timeout(WAIT_TIMEOUT):
        await waiting
    assert connected_panel.ready


async def test_disconnecting_clears_ready(connected_panel, caplog):
    await handle_raw_panel_lines(connected_panel, *RAW_PANEL_SESSION_START_LINES)
    with caplog.at_level(logging.INFO, logger="raw_panel"):
        await connected_panel.disconnect()
    assert (connected_panel.connected, connected_panel.ready) == (False, False)
    host, port = connected_panel.host, connected_panel.port
    assert f"Closing connection to {host}:{port}..." in caplog.messages
    assert f"Cleaning up the lost connection to {host}:{port}" not in caplog.messages


async def test_disconnecting_drops_the_buffered_changes(connected_panel):
    """A change the panel sent on the closed connection is not written to the
    MOTU after the next one."""
    await connected_panel.handle_request("HWC#13=Abs:500")
    assert connected_panel._hw_change_buffer
    await connected_panel.disconnect()
    assert connected_panel._hw_change_buffer == {}


async def test_disconnecting_without_a_connection_does_nothing(panel, caplog):
    """The supervisor disconnects after every attempt, also a refused one, so
    there is no close to log then."""
    with caplog.at_level(logging.DEBUG, logger="raw_panel"):
        await panel.disconnect()
    assert caplog.records == []


async def fail_wait_closed() -> None:
    raise ConnectionResetError("reset")


def fail_close() -> None:
    raise BrokenPipeError("broken")


@pytest.mark.parametrize(
    ("method", "replacement", "cause"),
    [
        pytest.param(
            "wait_closed",
            fail_wait_closed,
            "ConnectionResetError",
            id="wait-closed-fails",
        ),
        pytest.param(
            "wait_closed", wait_forever, "TimeoutError", id="wait-closed-times-out"
        ),
        pytest.param("close", fail_close, "BrokenPipeError", id="close-fails"),
    ],
)
async def test_disconnecting_goes_on_when_the_graceful_close_fails(
    panel_client, monkeypatch, caplog, method, replacement, cause
):
    """A close that fails or does not finish within _CLOSE_TIMEOUT is logged as
    one warning that names the cause, and does not keep disconnect() from
    aborting the transport and forgetting what the panel reported."""
    monkeypatch.setattr(raw_panel, "_CLOSE_TIMEOUT", SHORT_CLOSE_TIMEOUT)
    host, port = panel_client.host, panel_client.port
    await panel_client.connect()
    await handle_raw_panel_lines(panel_client, *RAW_PANEL_SESSION_START_LINES)
    transport = panel_client._writer.transport
    abort = Mock(wraps=transport.abort)
    monkeypatch.setattr(transport, "abort", abort)
    monkeypatch.setattr(panel_client._writer, method, replacement)
    with caplog.at_level(logging.INFO, logger="raw_panel"):
        async with asyncio.timeout(WAIT_TIMEOUT):
            await panel_client.disconnect()
    abort.assert_called_once()
    assert transport.is_closing()
    assert (panel_client.connected, panel_client._writer) == (False, None)
    assert panel_client.info["model"] is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        f"Can't close the connection gracefully ({cause}); aborting transport"
    ]
    assert f"Connection to {host}:{port} is closed" in caplog.messages
    assert "Panel info was purged" in caplog.messages


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param(
            [RAW_PANEL_TOPOLOGY_LINE, *RAW_PANEL_MAP_LINES], id="model-is-forgotten"
        ),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, *RAW_PANEL_MAP_LINES], id="topology-is-forgotten"
        ),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, RAW_PANEL_TOPOLOGY_LINE], id="map-is-forgotten"
        ),
    ],
)
async def test_a_new_connection_needs_its_own_session_start(connected_panel, lines):
    """disconnect() forgets what the panel reported, so only what it sends
    again counts."""
    await handle_raw_panel_lines(connected_panel, *RAW_PANEL_SESSION_START_LINES)
    await connected_panel.disconnect()
    connected_panel.connected = True
    await handle_raw_panel_lines(connected_panel, *lines)
    assert not connected_panel.ready


async def test_available_hwcids_lists_each_id_once(panel):
    """The ids that events and feedback use: a control mapped to another id
    counts under it, controls that share an id count once, and absent controls
    do not count."""
    await handle_raw_panel_lines(panel, "map=1:1", "map=2:23", "map=3:0", "map=5:23")
    assert panel.available_hwcids == {1, 23}


@pytest.mark.parametrize(
    ("reported_map_lines", "unreported_map_lines", "hwcids"),
    [
        pytest.param([], [], set(), id="no-map"),
        pytest.param([], RAW_PANEL_MAP_LINES, set(), id="awaiting-the-report"),
        pytest.param(RAW_PANEL_MAP_LINES, [], {1, 2}, id="reported"),
        pytest.param(
            RAW_PANEL_MAP_LINES, RAW_PANEL_SLEEPING_MAP_LINES, set(), id="asleep"
        ),
        pytest.param(
            RAW_PANEL_MAP_LINES,
            ["map=2:0", "map=2:2"],
            {1},
            id="a-control-back-awaiting-the-report",
        ),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_reported_available_hwcids_leave_out_ids_awaiting_the_report(
    ready_panel,
    reported_map_lines,
    unreported_map_lines,
    hwcids,
):
    """An available id counts once the change handlers have been told."""
    await handle_raw_panel_lines(ready_panel, *reported_map_lines)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    await handle_raw_panel_lines(ready_panel, *unreported_map_lines)
    assert ready_panel.reported_available_hwcids == hwcids


@pytest.mark.parametrize(
    ("map_value", "hwcid"),
    [
        pytest.param("5", 5, id="plain"),
        pytest.param("2147483653", 5, id="off-screen-flag-masked"),
        pytest.param("0", None, id="absent"),
        pytest.param("2147483648", None, id="off-screen-flag-only"),
        pytest.param("x", None, id="not-a-number"),
    ],
)
def test_available_hwcid_of_a_map_value(map_value, hwcid):
    assert raw_panel.available_hwcid(map_value) == hwcid


# ---------------------------------------------------------------------------
# Map changes: the controls that the map reports as available, once per burst
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_connection_reports_its_whole_map_once(connected_panel, recorder):
    """The lines arrive one at a time, in more than one turn of the event loop."""
    await handle_raw_panel_lines_one_per_turn(
        connected_panel, *RAW_PANEL_SESSION_START_LINES
    )
    await wait_until_panel_hwcids_availability_reported(connected_panel)
    assert recorder.changes == [map_change(1, 2)]


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_wake_up_reports_its_whole_map_once(ready_panel, recorder):
    await handle_raw_panel_lines(ready_panel, *RAW_PANEL_MAP_LINES)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    recorder.changes.clear()
    await handle_raw_panel_lines(
        ready_panel, "_isSleeping=1", *RAW_PANEL_SLEEPING_MAP_LINES
    )
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    assert recorder.changes == []
    await handle_raw_panel_lines(ready_panel, "_isSleeping=0")
    await handle_raw_panel_lines_one_per_turn(ready_panel, *RAW_PANEL_MAP_LINES)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    assert recorder.changes == [map_change(1, 2)]


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_repeated_map_is_reported_again(ready_panel, recorder):
    """A panel that wakes up without having marked its controls unavailable
    sends the same map lines again."""
    await handle_raw_panel_lines(ready_panel, *RAW_PANEL_MAP_LINES)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    await handle_raw_panel_lines_one_per_turn(ready_panel, *RAW_PANEL_MAP_LINES)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    assert recorder.changes == [map_change(1, 2), map_change(1, 2)]


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_late_control_is_reported_on_its_own(ready_panel, recorder):
    await handle_raw_panel_lines(ready_panel, *RAW_PANEL_MAP_LINES)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    await handle_raw_panel_lines(ready_panel, "map=2:0")
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    await handle_raw_panel_lines(ready_panel, "map=2:2")
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    assert recorder.changes == [map_change(1, 2), map_change(2)]


@pytest.mark.parametrize(
    ("before", "line", "reported_hwcids"),
    [
        pytest.param([], "map=1:1", {1}, id="new-entry"),
        pytest.param(["map=1:0"], "map=1:1", {1}, id="absent-to-available"),
        pytest.param(["map=1:1"], "map=1:1", {1}, id="unchanged"),
        pytest.param(["map=1:1"], "map=1:0", set(), id="becomes-absent"),
        pytest.param([], "map=1:2147483649", {1}, id="off-screen-control"),
        pytest.param([], "map=1:2147483648", set(), id="off-screen-flag-only"),
        pytest.param(["map=1:2147483649"], "map=1:1", {1}, id="comes-on-screen"),
        pytest.param(["map=1:1"], "map=1:7", {7}, id="remapped"),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_which_map_lines_report_a_control(
    ready_panel,
    recorder,
    before,
    line,
    reported_hwcids,
):
    await handle_raw_panel_lines(ready_panel, *before)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    recorder.changes.clear()
    await handle_raw_panel_lines(ready_panel, line)
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    assert recorder.changes == (
        [map_change(*reported_hwcids)] if reported_hwcids else []
    )


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_control_is_held_until_the_panel_is_ready(connected_panel, recorder):
    """The map is complete and has been quiet for longer than the delay, and
    the panel still waits for its model and topology."""
    await handle_raw_panel_lines(connected_panel, *RAW_PANEL_MAP_LINES)
    await asyncio.sleep(0.1)
    assert (connected_panel.ready, recorder.changes) == (False, [])
    await handle_raw_panel_lines(
        connected_panel, RAW_PANEL_MODEL_LINE, RAW_PANEL_TOPOLOGY_LINE
    )
    await wait_until_panel_hwcids_availability_reported(connected_panel)
    assert (connected_panel.ready, recorder.changes) == (
        True,
        [map_change(1, 2)],
    )


@pytest.mark.parametrize(
    "session_start_lines",
    [
        pytest.param([], id="waiting-for-ready"),
        pytest.param(
            [RAW_PANEL_MODEL_LINE, RAW_PANEL_EMPTY_TOPOLOGY_LINE],
            id="waiting-for-the-quiet-gap",
        ),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_disconnecting_cancels_the_pending_report(
    connected_panel,
    recorder,
    session_start_lines,
):
    await handle_raw_panel_lines(connected_panel, *session_start_lines, "map=1:1")
    task = connected_panel._availability_report_task
    await connected_panel.disconnect()
    async with asyncio.timeout(WAIT_TIMEOUT):
        await asyncio.gather(task, return_exceptions=True)
    assert (
        task.cancelled(),
        connected_panel._availability_report_hwcids,
        recorder.changes,
    ) == (
        True,
        set(),
        [],
    )


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_failing_handler_is_logged_and_the_next_report_is_made(
    ready_panel, recorder, caplog
):
    failing = AsyncMock()
    failing.on_change.side_effect = RuntimeError("boom")
    ready_panel.add_change_handler(failing, feeds={FEED_PANEL_MAP})
    await handle_raw_panel_lines(ready_panel, "map=1:1")
    with caplog.at_level(logging.ERROR, logger="raw_panel"):
        await wait_until_panel_hwcids_availability_reported(ready_panel)
    await handle_raw_panel_lines(ready_panel, "map=2:2")
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    assert [r.exc_info[0] for r in caplog.records if r.exc_info] == [RuntimeError] * 2
    assert recorder.changes == [map_change(1), map_change(2)]


# ---------------------------------------------------------------------------
# Change buffers: process_buffers and wakeup
# ---------------------------------------------------------------------------


async def test_process_buffers_sends_the_latest_change(panel, recorder):
    """Two moves of one control before the buffer runs reach the change
    handler as one change with the latest value, after a wakeup."""
    await panel.handle_request("HWC#13=Abs:500")
    await panel.handle_request("HWC#13=Abs:600")
    async with running_panel_process_buffers(panel):
        async with asyncio.timeout(WAIT_TIMEOUT):
            await recorder.changed.wait()
    assert recorder.changes == [({"hwcid": "13", "value": "600"}, "panel_events", None)]
    assert panel.sent == [panel.cmd_wakeup()]


async def test_a_second_change_handler_gets_the_change(panel, recorder):
    second = RecordingHandler()
    panel.add_change_handler(second)
    await panel.handle_request("HWC#13=Abs:600")
    async with running_panel_process_buffers(panel):
        async with asyncio.timeout(WAIT_TIMEOUT):
            await second.changed.wait()
    assert second.changes == recorder.changes
    assert len(second.changes) == 1


async def test_a_change_without_a_handler_is_logged_and_ignored(panel_settings, caplog):
    panel = RecordingPanel(**panel_settings)
    with caplog.at_level(logging.DEBUG, logger="raw_panel"):
        await panel._hardware_change_process("13", "600")
    assert "No change handler; ignore hwcid 13" in caplog.text


async def test_process_buffers_survives_a_failing_change(panel, caplog):
    """A change the handler fails on is logged and dropped; the next one is
    still processed."""
    failing = FailingRecordingHandler("13")
    panel.add_change_handler(failing)
    await panel.handle_request("HWC#13=Abs:500")
    await panel.handle_request("HWC#14=Abs:600")
    async with running_panel_process_buffers(panel):
        with caplog.at_level(logging.ERROR, logger="raw_panel"):
            async with asyncio.timeout(WAIT_TIMEOUT):
                await failing.changed.wait()
    assert failing.changes == [({"hwcid": "14", "value": "600"}, "panel_events", None)]
    failures = [r for r in caplog.records if r.exc_info]
    assert [r.exc_info[0] for r in failures] == [RuntimeError]
    assert "13=Abs:500" in failures[0].getMessage()


@pytest.mark.parametrize("panel", [{"delay": 0.2}], indirect=True, ids=["delay"])
async def test_process_buffers_waits_for_the_delay(panel, recorder):
    """A change stays in the buffer for `delay` seconds before it is sent."""
    await panel.handle_request("HWC#13=Abs:600")
    async with running_panel_process_buffers(panel):
        await asyncio.sleep(0.1)
        assert recorder.changes == []
        async with asyncio.timeout(WAIT_TIMEOUT):
            await recorder.changed.wait()


@pytest.mark.parametrize(
    "panel", [{"wakeup_min_interval": 60}], indirect=True, ids=["interval"]
)
async def test_wakeup_is_throttled(panel):
    await panel.wakeup(force=True)
    await panel.wakeup()
    await panel.wakeup(force=True)
    assert panel.sent == [panel.cmd_wakeup()] * 2


@pytest.mark.parametrize(
    "panel", [{"wakeup_min_interval": 1}], indirect=True, ids=["interval"]
)
async def test_a_wakeup_that_was_not_sent_does_not_throttle_the_next(
    panel, monkeypatch
):
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(panel, "send", send)
    for _ in range(3):
        await panel.wakeup()
    assert send.await_count == 2


# ---------------------------------------------------------------------------
# Connection: a RawPanel client and a PanelServer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("panel", "sent_commands"),
    [
        pytest.param(
            {},
            [
                [{"Command": {"SetSleepMode": {}}}],
                [{"Command": {"SetSleepScreenSaver": {}}}],
                [{"Command": {"PanelBrightness": {"LEDs": 4, "OLEDs": 2}}}],
                [{"Command": {"SetDimmedGain": {"Value": 20}}}],
            ],
            id="set",
        ),
        pytest.param(
            {
                "sleep_timeout": None,
                "sleep_mode": None,
                "sleep_screen_saver": None,
                "panel_brightness": None,
                "panel_dimmed_gain": None,
            },
            [],
            id="unset",
        ),
    ],
    indirect=["panel"],
)
async def test_initialize_sends_only_set_panel_settings(panel, sent_commands):
    """Unset panel settings send nothing at init, so the panel keeps its own
    values."""
    await panel.initialize()
    assert [
        m
        for m in panel.sent
        if any(k in INIT_PANEL_SETTINGS_COMMANDS for k in m[0]["Command"])
    ] == sent_commands


async def test_connect_initializes_and_receives(panel_server, panel_client):
    """connect() sends the init commands; receive() returns what the panel
    sends, then None once it hangs up."""
    await panel_client.connect()
    assert panel_client.connected
    await panel_server.wait_for_lines(INIT_COMMANDS)
    panel_server.send("_model=SK_WAVEBOARD")
    assert await panel_client.receive() == "_model=SK_WAVEBOARD"
    panel_server.hang_up()
    assert await panel_client.receive() is None
    assert not panel_client.connected
    assert panel_server.received[0] == raw_panel_sent_line(
        panel_client.cmd_get_panel_info()
    )
    assert len(panel_server.received) == INIT_COMMANDS


@pytest.mark.parametrize(
    ("use", "result"),
    [
        pytest.param(lambda panel: panel.receive(), None, id="receive"),
        pytest.param(lambda panel: panel.send(panel.cmd_wakeup()), False, id="send"),
    ],
)
@pytest.mark.parametrize("connections", [0, 1], ids=["never-connected", "lost"])
async def test_send_and_receive_do_not_connect(
    panel_server, panel_client, use, result, connections
):
    """While the panel is not connected, receive() returns None and send()
    drops the message and returns False. Connecting is left to the
    supervisor."""
    if connections:
        await panel_client.connect()
        await panel_server.wait_for_lines(INIT_COMMANDS)
        panel_server.hang_up()
        assert await panel_client.receive() is None
    assert await use(panel_client) is result
    assert not panel_client.connected
    assert panel_server.clients == connections
    assert len(panel_server.received) == connections * INIT_COMMANDS


async def test_send_writes_the_message_to_the_panel(panel_server, panel_client):
    await panel_client.connect()
    wakeup = panel_client.cmd_wakeup()
    assert await panel_client.send(wakeup) is True
    await panel_server.wait_for_lines(INIT_COMMANDS + 1)
    assert panel_server.received[-1] == raw_panel_sent_line(wakeup)


@pytest.mark.parametrize(
    ("line", "warning"),
    [
        pytest.param(
            b"x" * OVERSIZED_LINE_LENGTH,
            OVERSIZED_LINE_MESSAGE,
            id="over-the-stream-limit",
        ),
        pytest.param(UNDECODABLE_LINE, UNDECODABLE_LINE_MESSAGE, id="undecodable"),
    ],
)
async def test_an_unusable_line_is_dropped(panel_client, caplog, line, warning):
    """The line is logged and dropped, the connection stays up, and the next
    line is read."""
    await panel_client.connect()
    panel_client._reader.feed_data(line + b"\r\n_model=SK_WAVEBOARD\r\n")
    with caplog.at_level(logging.WARNING, logger="raw_panel"):
        assert await panel_client.receive() is None
        assert panel_client.connected
        assert await panel_client.receive() == "_model=SK_WAVEBOARD"
    assert [r.getMessage() for r in caplog.records] == [warning]


async def lose_on_receive_eof(panel_server, panel, _monkeypatch) -> None:
    """The panel hangs up, and receive() reads the end of the stream."""
    panel_server.hang_up()
    assert await panel.receive() is None


async def lose_on_receive_error(
    _panel_server, panel, monkeypatch, *, error: BaseException
) -> None:
    monkeypatch.setattr(panel._reader, "readline", AsyncMock(side_effect=error))
    assert await panel.receive() is None


async def lose_on_send_error(
    _panel_server, panel, monkeypatch, *, error: BaseException
) -> None:
    monkeypatch.setattr(panel._writer, "drain", AsyncMock(side_effect=error))
    assert await panel.send(panel.cmd_wakeup()) is False


@pytest.mark.parametrize(
    ("lose", "cause"),
    [
        pytest.param(lose_on_receive_eof, "EOF", id="receive-eof"),
        pytest.param(
            partial(lose_on_receive_error, error=ConnectionResetError("lost")),
            "ConnectionResetError on receive",
            id="receive-error",
        ),
        pytest.param(
            partial(lose_on_receive_error, error=TimeoutError()),
            "TimeoutError on receive",
            id="receive-timeout",
        ),
        pytest.param(
            partial(lose_on_send_error, error=ConnectionResetError("lost")),
            "ConnectionResetError on send",
            id="send-error",
        ),
        pytest.param(
            partial(lose_on_send_error, error=TimeoutError()),
            "TimeoutError on send",
            id="send-timeout",
        ),
    ],
)
async def test_a_lost_connection_is_reported_and_left_to_disconnect(
    panel_server, panel_client, monkeypatch, caplog, lose, cause
):
    """send() and receive() only report the loss: the panel is not connected
    or ready at once, and wait_lost() returns. The connection stays open, and
    what the panel reported is kept, until disconnect() closes and forgets
    it. The loss is one warning that includes the cause, and disconnect()
    logs that it is cleaning up the lost connection."""
    host, port = panel_client.host, panel_client.port
    await panel_client.connect()
    await handle_raw_panel_lines(panel_client, *RAW_PANEL_SESSION_START_LINES)
    assert panel_client.ready
    waiting = asyncio.create_task(panel_client.wait_lost())
    await asyncio.sleep(0)
    assert not waiting.done()
    with caplog.at_level(logging.DEBUG, logger="raw_panel"):
        await lose(panel_server, panel_client, monkeypatch)
        async with asyncio.timeout(WAIT_TIMEOUT):
            await waiting
        assert (panel_client.connected, panel_client.ready) == (False, False)
        assert panel_client._writer is not None
        assert panel_client.info["model"] is not None
        await panel_client.disconnect()
    assert (panel_client._writer, panel_client.info["model"]) == (None, None)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"Connection to {host}:{port} was lost ({cause})"]
    assert f"Cleaning up the lost connection to {host}:{port}" in caplog.messages
    assert f"Closing connection to {host}:{port}..." not in caplog.messages
    assert f"Connection to {host}:{port} is closed" in caplog.messages
    assert "Panel info was purged" in caplog.messages


async def test_a_new_connection_is_not_lost_by_a_late_report(
    panel_server, panel_client, monkeypatch, caplog
):
    """A new connection starts without the loss of the last one, and a send
    that fails on the closed connection afterwards does not report the new
    one lost."""
    await panel_client.connect()
    failing_drain = FailingDrain(released=False)
    monkeypatch.setattr(panel_client._writer, "drain", failing_drain)
    sending = asyncio.create_task(panel_client.send(panel_client.cmd_wakeup()))
    async with asyncio.timeout(WAIT_TIMEOUT):
        await failing_drain.started.wait()
    await lose_on_receive_eof(panel_server, panel_client, monkeypatch)
    await panel_client.disconnect()
    await panel_client.connect()
    caplog.clear()
    failing_drain.release.set()
    async with asyncio.timeout(WAIT_TIMEOUT):
        await sending
    assert panel_client.connected
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await panel_client.wait_lost()
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_scripted_replies_update_the_panel_info(panel_server, panel_client):
    request = raw_panel_sent_line(panel_client.cmd_get_panel_info())
    panel_server.script[request] = ["_model=SK_WAVEBOARD", "_serial=0123"]
    await panel_client.connect()
    for _ in range(2):
        await panel_client.handle_request(await panel_client.receive())
    assert panel_client.info["model"] == "SK_WAVEBOARD"
    assert panel_client.info["serial"] == "0123"


async def test_connect_raises_when_the_panel_is_unreachable(panel_settings, caplog):
    """One attempt, whose error is left to the caller to log."""
    # A port that was free a moment ago, with nothing listening on it.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    panel = raw_panel.RawPanel(**{**panel_settings, "host": "127.0.0.1", "port": port})
    with pytest.raises(ConnectionRefusedError):
        await panel.connect()
    assert not panel.connected
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_handle_requests_keeps_running_after_the_connection_is_lost(
    panel_server, panel_client
):
    """The supervisor ends the loop by cancellation, not the lost connection."""
    await panel_client.connect()
    task = asyncio.create_task(panel_client.handle_requests())
    panel_server.hang_up()
    async with asyncio.timeout(WAIT_TIMEOUT):
        await panel_client.wait_lost()
    await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("loop", "last_log"),
    [
        pytest.param(
            "process_buffers", "Buffer processing finished", id="process-buffers"
        ),
        pytest.param(
            "handle_requests",
            "Requests from the panel are not handled anymore",
            id="handle-requests",
        ),
    ],
)
async def test_loops_do_not_swallow_cancellation(panel_client, caplog, loop, last_log):
    """A cancelled loop ends cancelled, so whoever cancelled it can tell, and it
    still logs that it ended."""
    await panel_client.connect()
    task = asyncio.create_task(getattr(panel_client, loop)())
    await asyncio.sleep(0.01)
    assert not task.done()
    with caplog.at_level(logging.INFO, logger="raw_panel"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert task.cancelled()
    assert caplog.messages[-1] == last_log
