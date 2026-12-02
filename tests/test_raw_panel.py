"""RAW panel messages, incoming requests and the TCP connection."""

import asyncio
import logging
import socket

import pytest
from pytest import param

import raw_panel
from fakes import RecordingHandler, RecordingPanel
from helpers import raw_panel_sent_line

INIT_COMMANDS = 9  # what RawPanel.initialize() sends on connect


class FailingRecordingHandler(RecordingHandler):
    """A RecordingHandler whose change handler raises for one control."""

    def __init__(self, failing_hwcid: str) -> None:
        super().__init__()
        self.failing_hwcid = failing_hwcid

    async def on_change(self, data: dict, *, feed: str, origin=None) -> None:
        if data["hwcid"] == self.failing_hwcid:
            raise RuntimeError("boom")
        await super().on_change(data, feed=feed, origin=origin)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        param("Down", "Down", id="plain"),
        param("State:Down", "Down", id="prefixed"),
        param("Abs:600", "600", id="absolute"),
    ],
)
def test_normalize_hwc_value(value, normalized):
    assert raw_panel.normalize_hwc_value(value) == normalized


MODE_4 = {"HWCMode": {"State": 4}}
COLOR_8 = {"HWCColor": {"ColorIndex": {"Index": 8}}}


@pytest.mark.parametrize(
    ("messages", "batched"),
    [
        param([], None, id="none"),
        param([{"HWCIDs": [1], **MODE_4}], {"HWCIDs": [1], **MODE_4}, id="one"),
        param(
            [{"HWCIDs": [1], **MODE_4}, {"HWCIDs": [2], **MODE_4}],
            {"HWCIDs": [1, 2], **MODE_4},
            id="same-body",
        ),
        param(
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
        param("hwc_mode", (1,), {}, {"HWCIDs": [1], "HWCMode": {}}, id="mode-off"),
        param(
            "hwc_mode",
            (1,),
            {"state": 4, "blink_pattern": 2, "output": True},
            {"HWCIDs": [1], "HWCMode": {"State": 4, "BlinkPattern": 2, "Output": True}},
            id="mode",
        ),
        param(
            "hwc_fader",
            (13, 0),
            {},
            {"HWCIDs": [13], "HWCExtended": {"Interpretation": 5}},
            id="fader-bottom",
        ),
        param(
            "hwc_fader",
            (13, 645),
            {},
            {"HWCIDs": [13], "HWCExtended": {"Interpretation": 5, "Value": 645}},
            id="fader",
        ),
        param(
            "hwc_color",
            (1,),
            {"index": 8},
            {"HWCIDs": [1], **COLOR_8},
            id="color-index",
        ),
        param(
            "hwc_color",
            (1,),
            {"index": 8, "red": {"Value": 1}},
            {"HWCIDs": [1], "HWCColor": {"ColorRGB": {"Red": {"Value": 1}}}},
            id="color-rgb-wins",
        ),
        param(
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
        param(
            "hwc_meter",
            (37,),
            {},
            {"HWCIDs": [37], "Processors": {"Audiometer": {}}},
            id="meter-empty",
        ),
        param(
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
        param("cmd_wakeup", (), {}, [{"Command": {"WakeUp": True}}], id="wakeup"),
        param(
            "cmd_set_sleep_timeout",
            (0,),
            {},
            [{"Command": {"SetSleepTimeout": {}}}],
            id="sleep-timeout-default",
        ),
        param(
            "cmd_set_sleep_timeout",
            (600000,),
            {},
            [{"Command": {"SetSleepTimeout": {"Value": 600000}}}],
            id="sleep-timeout",
        ),
        param(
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
        param("_model=SK_WAVEBOARD", "info", {"model": "SK_WAVEBOARD"}, id="info"),
        param(
            "_sleepTimer=600000", "info", {"panel_sleep_timeout": 600000}, id="sleep"
        ),
        param("map=13:1", "_panel_map", {"13": "1"}, id="map"),
        param(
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
    "request_line",
    [
        param("", id="empty"),
        param("nack", id="nack"),
        param("garbage", id="invalid"),
        param("Unknown=1", id="unknown-command"),
    ],
)
async def test_handle_request_ignores(panel, request_line):
    await panel.handle_request(request_line)
    assert set(panel.info.values()) == {None}
    assert panel._hw_change_buffer == {}


async def test_handle_request_wake_inits_feedback(panel, recorder, monkeypatch):
    monkeypatch.setattr(raw_panel, "_WAKE_FEEDBACK_DELAY", 0)
    panel.set_feedback_handler(recorder)
    await panel.handle_request("_isSleeping=1")
    assert (panel.info["isSleeping"], recorder.inits) == (True, 0)
    await panel.handle_request("_isSleeping=0")
    assert (panel.info["isSleeping"], recorder.inits) == (False, 1)


async def test_process_buffers_sends_the_latest_change(panel, recorder):
    """Two moves of one control before the buffer runs reach the change
    handler as one change with the latest value, after a wakeup."""
    await panel.handle_request("HWC#13=Abs:500")
    await panel.handle_request("HWC#13=Abs:600")
    task = asyncio.create_task(panel.process_buffers())
    try:
        async with asyncio.timeout(1):
            await recorder.changed.wait()
    finally:
        panel.stop()
        await task
    assert recorder.changes == [({"hwcid": "13", "value": "600"}, "panel_events", None)]
    assert panel.sent == [panel.cmd_wakeup()]


async def test_a_second_change_handler_gets_the_change(panel, recorder):
    second = RecordingHandler()
    panel.add_change_handler(second)
    await panel.handle_request("HWC#13=Abs:600")
    task = asyncio.create_task(panel.process_buffers())
    try:
        async with asyncio.timeout(1):
            await second.changed.wait()
    finally:
        panel.stop()
        await task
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
    task = asyncio.create_task(panel.process_buffers())
    try:
        with caplog.at_level(logging.ERROR, logger="raw_panel"):
            async with asyncio.timeout(1):
                await failing.changed.wait()
    finally:
        panel.stop()
        await task
    assert failing.changes == [({"hwcid": "14", "value": "600"}, "panel_events", None)]
    failures = [r for r in caplog.records if r.exc_info]
    assert [r.exc_info[0] for r in failures] == [RuntimeError]
    assert "13=Abs:500" in failures[0].getMessage()


@pytest.mark.parametrize("panel", [{"delay": 0.2}], indirect=True, ids=["delay"])
async def test_process_buffers_waits_for_the_delay(panel, recorder):
    """A change stays in the buffer for `delay` seconds before it is sent."""
    await panel.handle_request("HWC#13=Abs:600")
    task = asyncio.create_task(panel.process_buffers())
    try:
        await asyncio.sleep(0.1)
        assert recorder.changes == []
        async with asyncio.timeout(1):
            await recorder.changed.wait()
    finally:
        panel.stop()
        await task


@pytest.mark.parametrize(
    "panel", [{"wakeup_min_interval": 60}], indirect=True, ids=["interval"]
)
async def test_wakeup_is_throttled(panel):
    await panel.wakeup(force=True)
    await panel.wakeup()
    await panel.wakeup(force=True)
    assert panel.sent == [panel.cmd_wakeup()] * 2


# ---------------------------------------------------------------------------
# Connection: a RawPanel client and a PanelServer
# ---------------------------------------------------------------------------


async def test_connect_initializes_and_receives(panel_server, panel_client):
    """connect() sends the init commands; receive() returns what the panel
    sends, then None once it hangs up."""
    await panel_client.connect(retries=0)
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


async def test_receive_reconnects_after_the_panel_hangs_up(panel_server, panel_client):
    await panel_client.connect(retries=0)
    await panel_server.wait_for_lines(INIT_COMMANDS)
    panel_server.hang_up()
    assert await panel_client.receive() is None
    assert not panel_client.connected
    # The next read connects again and repeats the init commands.
    panel_server.script[raw_panel_sent_line(panel_client.cmd_get_panel_info())] = [
        "_model=SK_WAVEBOARD"
    ]
    assert await panel_client.receive() == "_model=SK_WAVEBOARD"
    assert panel_client.connected
    assert panel_server.clients == 2
    await panel_server.wait_for_lines(2 * INIT_COMMANDS)


async def test_scripted_replies_update_the_panel_info(panel_server, panel_client):
    request = raw_panel_sent_line(panel_client.cmd_get_panel_info())
    panel_server.script[request] = ["_model=SK_WAVEBOARD", "_serial=0123"]
    await panel_client.connect(retries=0)
    for _ in range(2):
        await panel_client.handle_request(await panel_client.receive())
    assert panel_client.info["model"] == "SK_WAVEBOARD"
    assert panel_client.info["serial"] == "0123"


async def test_connect_gives_up_after_retries(panel_settings):
    # A port that was free a moment ago, with nothing listening on it.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    panel = raw_panel.RawPanel(**{**panel_settings, "host": "127.0.0.1", "port": port})
    await panel.connect(retries=0)
    assert not panel.connected


@pytest.mark.parametrize(
    ("loop", "last_log"),
    [
        param("process_buffers", "Buffer processing finished", id="process-buffers"),
        param(
            "handle_requests",
            "Requests from the panel are not handled anymore",
            id="handle-requests",
        ),
    ],
)
async def test_loops_do_not_swallow_cancellation(panel_client, caplog, loop, last_log):
    """A cancelled loop ends cancelled, so whoever cancelled it can tell, and it
    still logs that it ended."""
    await panel_client.connect(retries=0)
    task = asyncio.create_task(getattr(panel_client, loop)())
    await asyncio.sleep(0.01)
    assert not task.done()
    with caplog.at_level(logging.INFO, logger="raw_panel"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert task.cancelled()
    assert caplog.messages[-1] == last_log
