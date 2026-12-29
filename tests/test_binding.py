"""Panel tapers, binding maps and the panel <-> MOTU controllers."""

import asyncio
import json
import logging
import math

import pytest

import binding
import motu
from feeds import FEED_DATASTORE, FEED_METERS, FEED_PANEL_MAP
from helpers import (
    METER_PATH,
    METER_SLOTS,
    MUTE_PATH,
    RAW_PANEL_MODEL_LINE,
    SEND_PATH,
    WAIT_TIMEOUT,
    handle_raw_panel_lines,
    handle_raw_panel_lines_one_per_turn,
    handle_raw_panel_map_until_reported,
    raw_panel_map_lines,
    wait_until_panel_hwcids_availability_reported,
)
from mixer import MixerService

SOLO_PATH = "mix/chan/0/matrix/solo"
OVERRIDE_PATH = binding.OVERRIDE_PATH

# Panel hwcids. Buttons get their feedback on the hwcid that controls them.
FADER_HWC = 13
DISPLAY_HWC = 29
METER_HWC = 37
OTHER_METER_HWC = 38
TOGGLED_LEVEL_HWC = "63.4"
LOUD_TOGGLED_LEVEL_HWC = "63.5"
MUTE_BUTTON_HWC = 1
SOLO_BUTTON_HWC = 2
OVERRIDE_BUTTON_HWC = 80
OTHER_OVERRIDE_BUTTON_HWC = 81
ALL_CONTROLS = [FADER_HWC, DISPLAY_HWC, MUTE_BUTTON_HWC, OVERRIDE_BUTTON_HWC]

# A control whose datastore path the store lacks, and its hwcid.
MISSING_PATH = "mix/chan/9/matrix/mute"
MISSING_PATH_HWC = 99

# Fader positions and gains worked out from the tapers' breakpoints:
# FADER_TAPER is linear in dB from 125 (-30 dB) to 1000 (+12 dB),
# METER_TAPER from 1 (-60 dB) to 1000 (+12 dB).
FADER_UNITY = 750  # 125 + 875 * 30 / 42
FADER_MINUS_5_DB = 645  # 125 + 875 * 25 / 42 = 645.8
FADER_TOP = 1000
METER_UNITY = 833  # 1 + 999 * 60 / 72 = 833.5
METER_MINUS_6_DB = 749  # gain 0.5: 1 + 999 * 53.98 / 72 = 749.96
MINUS_5_DB = 0.562341  # 10 ** (-5 / 20), as the MOTU stores it
PLUS_12_DB = 3.981072  # 10 ** (12 / 20)

# Every slot holds a full-scale sample on channel 0.
FULL_SCALE_METERS_DATA = {
    f"{METER_PATH}/{slot}": [motu.METER_SCALE] for slot in range(METER_SLOTS)
}

FEEDBACK = {
    SEND_PATH: {
        "fader": {"hwcid": FADER_HWC, "mode": {"state": 4}},
        "display": {"hwcid": DISPLAY_HWC, "text": {"title": "Mic"}},
    },
    MUTE_PATH: {"button": {"hwcid": MUTE_BUTTON_HWC, "mode": {"state": (4, 0)}}},
    OVERRIDE_PATH: {
        "button": {
            "hwcid": OVERRIDE_BUTTON_HWC,
            "value": binding.OVERRIDE_BASE,
            "mode": {"state": (4, 0)},
        }
    },
}
CONTROLS = {
    FADER_HWC: {"path": SEND_PATH},
    TOGGLED_LEVEL_HWC: {"path": SEND_PATH, "default_level_db": -5},
    LOUD_TOGGLED_LEVEL_HWC: {"path": SEND_PATH, "default_level_db": 20},
    MUTE_BUTTON_HWC: {"path": MUTE_PATH},
    SOLO_BUTTON_HWC: {"path": SOLO_PATH},
    OVERRIDE_BUTTON_HWC: {"path": OVERRIDE_PATH, "override_index": 0},
    OTHER_OVERRIDE_BUTTON_HWC: {"path": OVERRIDE_PATH, "override_index": 1},
}


# Invalid control map entries, with a pattern for the ValueError message.
INVALID_CONTROLS = [
    pytest.param(
        {1: {"path": "mix/chan/0/matrix/pan"}},
        "Unknown control role",
        id="unknown-segment",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH + "/2"}},
        "Unknown control role",
        id="trailing-index",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH, "role": "knob"}},
        "Unknown control role",
        id="explicit-unknown-role",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH, "role": ""}},
        "Unknown control role",
        id="explicit-empty-role",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH, "role": None}},
        "Unknown control role",
        id="explicit-none-role",
    ),
    pytest.param(
        {1: {"path": SEND_PATH, "role": "fader"}},
        "Unknown control role",
        id="explicit-fader",
    ),
    pytest.param(
        {1: {"path": SEND_PATH, "role": "send"}},
        "Unknown control role",
        id="explicit-send",
    ),
    pytest.param(
        {1: {"path": OVERRIDE_PATH, "role": "override", "override_index": 0}},
        "Unknown control role",
        id="explicit-override",
    ),
    pytest.param(
        {1: {"path": OVERRIDE_PATH}}, "Missing override_index", id="override-index"
    ),
    pytest.param(
        {1: {"path": SEND_PATH, "default_level": -5}},
        r"Unexpected keys \['default_level'\]",
        id="old-default-level",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH, "override_index": 0}},
        r"Unexpected keys \['override_index'\]",
        id="override-index-on-mute",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH, "default_level_db": -5}},
        r"Unexpected keys \['default_level_db'\]",
        id="default-level-db-on-mute",
    ),
    pytest.param(
        {1: {"path": MUTE_PATH, "color": "red"}},
        r"Unexpected keys \['color'\]",
        id="unknown-key",
    ),
]


# ---------------------------------------------------------------------------
# Tapers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("taper", "position", "db"),
    [
        pytest.param(binding.FADER_TAPER, 0, -math.inf, id="fader-silence"),
        pytest.param(binding.FADER_TAPER, 1, -120, id="fader-1"),
        pytest.param(binding.FADER_TAPER, 5, -60, id="fader-5"),
        pytest.param(binding.FADER_TAPER, 125, -30, id="fader-125"),
        pytest.param(binding.FADER_TAPER, 1000, 12, id="fader-top"),
        pytest.param(binding.METER_TAPER, 0, -math.inf, id="meter-silence"),
        pytest.param(binding.METER_TAPER, 1, -60, id="meter-1"),
        pytest.param(binding.METER_TAPER, 1000, 12, id="meter-top"),
    ],
)
def test_taper_points(taper, position, db):
    assert taper.to_db(position) == db
    assert taper.from_db(db) == position


@pytest.mark.parametrize(
    ("method", "value", "result"),
    [
        pytest.param("to_db", -50, -math.inf, id="to-db-below"),
        pytest.param("to_db", 5000, 12, id="to-db-above"),
        pytest.param("from_db", -200, 0, id="from-db-below"),
        pytest.param("from_db", 40, 1000, id="from-db-above"),
    ],
)
def test_taper_clamps(method, value, result):
    assert getattr(binding.FADER_TAPER, method)(value) == result


def test_taper_round_trip():
    # from_db truncates, so a round trip lands on the position or one below.
    for position in range(1001):
        db = binding.FADER_TAPER.to_db(position)
        assert position - 1 <= binding.FADER_TAPER.from_db(db) <= position


# ---------------------------------------------------------------------------
# Maps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "role"),
    [
        pytest.param(SEND_PATH, "level", id="send"),
        pytest.param("mix/main/0/matrix/fader", "level", id="fader"),
        pytest.param(MUTE_PATH, "mute", id="mute"),
        pytest.param(SOLO_PATH, "solo", id="solo"),
        pytest.param(OVERRIDE_PATH, "monitor_override", id="override"),
    ],
)
def test_role_from_path(path, role):
    assert binding.role_from_path(path) == role


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        pytest.param("button", "button", id="button"),
        pytest.param("button2", "button", id="numbered-button"),
        pytest.param("fader", "fader", id="fader"),
        pytest.param("display", "display", id="display"),
        pytest.param("display3", "meter", id="meter"),
        pytest.param("knob", "unknown", id="unknown"),
    ],
)
def test_kind_from_name(name, kind):
    assert binding.kind_from_name(name) == kind


def test_control_map_from_raw():
    controls = binding.ControlMap.from_raw(
        {
            13: {"path": SEND_PATH},
            TOGGLED_LEVEL_HWC: {"path": SEND_PATH, "default_level_db": -5},
            "80.1": {"path": OVERRIDE_PATH, "override_index": 2},
        }
    )
    assert dict(controls) == {
        "13": binding.LevelBinding(SEND_PATH),
        TOGGLED_LEVEL_HWC: binding.LevelBinding(SEND_PATH, default_level_db=-5.0),
        "80.1": binding.MonitorOverrideBinding(OVERRIDE_PATH, override_index=2),
    }
    assert controls["80.1"].override_value == binding.OVERRIDE_BASE + 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            {1: {"path": MUTE_PATH, "role": "level"}},
            binding.LevelBinding(MUTE_PATH),
            id="overrides-inferred-role",
        ),
        pytest.param(
            {1: {"path": "mix/chan/0/matrix/pan", "role": "mute"}},
            binding.MuteBinding("mix/chan/0/matrix/pan"),
            id="path-without-inferred-role",
        ),
        pytest.param(
            {1: {"path": MUTE_PATH, "role": "level", "default_level_db": -5}},
            binding.LevelBinding(MUTE_PATH, -5.0),
            id="role-specific-key",
        ),
    ],
)
def test_control_map_from_raw_uses_an_explicit_role(raw, expected):
    assert dict(binding.ControlMap.from_raw(raw)) == {"1": expected}


@pytest.mark.parametrize(("raw", "message"), INVALID_CONTROLS)
def test_control_map_from_raw_rejects_an_invalid_entry(raw, message):
    with pytest.raises(ValueError, match=message):
        binding.ControlMap.from_raw(raw)


# ---------------------------------------------------------------------------
# Panel <-> MOTU
# ---------------------------------------------------------------------------


def _panel_controller(
    feedback: dict, *, panel, datastore, http, meters_data: dict | None = None
) -> binding.PanelController:
    """A PanelController with the default scales and meters over http, loaded
    with meters_data."""
    meters = motu.Meters(
        http, host="motu", port=80, refresh_timeout=None, idle_interval=0
    )
    if meters_data:
        meters.data = dict(meters_data)
        meters._on_data_updated(meters.data)
    return binding.PanelController(
        binding.FeedbackMap.from_raw(feedback),
        panel=panel,
        datastore=datastore,
        meters=meters,
        fader_scale=binding.FADER_TAPER_SCALE,
        meter_scale=binding.METER_TAPER_SCALE,
    )


async def _update_meters(controller: binding.PanelController, change: dict) -> None:
    """Store a meters change and pass it to the controller, as a refresh does."""
    controller._ms.data.update(change)
    controller._ms._on_data_updated(change)
    await controller.on_change(change, feed=FEED_METERS)


@pytest.fixture
def datastore(store, http) -> motu.DataStore:
    """A DataStore over the fake HTTP client that shares the fake store's
    data."""
    ds = motu.DataStore(
        http,
        host="motu",
        port=80,
        refresh_timeout=None,
        mutate_timeout=None,
        mutate_retries=None,
        mutate_retry_interval=0,
    )
    ds.data = store.data
    return ds


@pytest.fixture
async def controller(
    datastore,
    http,
    ready_panel,
    recorder,
    short_availability_report_settle_delay,  # noqa: ARG001
) -> binding.MotuController:
    """Both controllers around a DataStore over the fake HTTP client, as api.py
    wires them, with the feedback controls available. The DataStore shares the
    fake store's data, and the recorder gets its changes."""
    feedback = _panel_controller(
        FEEDBACK, panel=ready_panel, datastore=datastore, http=http
    )
    datastore.add_change_handler(feedback)
    datastore.add_change_handler(recorder)
    await handle_raw_panel_map_until_reported(ready_panel, ALL_CONTROLS)
    service = MixerService(datastore, scales=binding.FADER_SCALES)
    return binding.MotuController(binding.ControlMap.from_raw(CONTROLS), service)


def _sent_panel_states(sent: list) -> list[dict]:
    """The states of the messages sent to the panel, with batches flattened."""
    states = []
    for message in sent:
        if isinstance(message, list):
            states.extend(state for item in message for state in item.get("States", []))
        else:
            states.append(message)
    return states


def _meter_hwcids(sent: list) -> list[int]:
    """The hwcids of the meter frames sent to the panel."""
    return [
        hwcid
        for state in _sent_panel_states(sent)
        if "Processors" in state
        for hwcid in state["HWCIDs"]
    ]


def _feedback(sent: list) -> list[tuple[int, str, object]]:
    """(hwcid, field, value) for each fader position, text line and button
    state sent to the panel, in order.

    A message is one state, or a batch [{"States": [...]}] from batch_hwc whose
    states may each list several hwcids. Commands such as wakeup are left out.
    """
    out = []
    for state in _sent_panel_states(sent):
        for hwcid in state["HWCIDs"]:
            if "HWCExtended" in state:
                out.append((hwcid, "fader", state["HWCExtended"].get("Value", 0)))
            if "HWCText" in state:
                out.append((hwcid, "text", state["HWCText"]["TextLine1"]))
            if "HWCMode" in state:
                out.append((hwcid, "mode", state["HWCMode"].get("State", 0)))
    return out


def _mono_meter_display(hwcid: int) -> dict:
    """The feedback target of a mono meter display on channel 0."""
    return {"hwcid": hwcid, "channels": [0], "audio_meter": {"mono": True}}


def _post_fader_meter_display(hwcid: int) -> dict:
    """A mono meter display scaled by the fader on SEND_PATH and the mute on
    MUTE_PATH."""
    return {
        **_mono_meter_display(hwcid),
        "pre_fader": False,
        "fader_path": SEND_PATH,
        "mute_path": MUTE_PATH,
    }


@pytest.mark.parametrize(
    ("initial", "events", "stored", "feedback"),
    [
        pytest.param(
            {},
            [(FADER_HWC, "600")],
            # 600 is -30 + 42 * 475 / 875 = -7.2 dB.
            {SEND_PATH: round(10 ** (-7.2 / 20), 6)},
            [(DISPLAY_HWC, "text", " -7.2")],
            id="fader-move-suppresses-its-echo",
        ),
        pytest.param(
            {},
            [(TOGGLED_LEVEL_HWC, "Down")],
            {SEND_PATH: MINUS_5_DB},
            [(FADER_HWC, "fader", FADER_MINUS_5_DB), (DISPLAY_HWC, "text", " -5.0")],
            id="toggled-level-sets-default",
        ),
        pytest.param(
            {},
            [(TOGGLED_LEVEL_HWC, "Down"), (TOGGLED_LEVEL_HWC, "Down")],
            {SEND_PATH: 1.0},
            [
                (FADER_HWC, "fader", FADER_MINUS_5_DB),
                (DISPLAY_HWC, "text", " -5.0"),
                (FADER_HWC, "fader", FADER_UNITY),
                (DISPLAY_HWC, "text", "  0.0"),
            ],
            id="toggled-level-again-sets-unity",
        ),
        pytest.param(
            {},
            [(FADER_HWC, "600"), (TOGGLED_LEVEL_HWC, "Down")],
            {SEND_PATH: MINUS_5_DB},
            [
                (DISPLAY_HWC, "text", " -7.2"),
                (FADER_HWC, "fader", FADER_MINUS_5_DB),
                (DISPLAY_HWC, "text", " -5.0"),
            ],
            id="toggled-level-after-fader-move-sends-fader-position",
        ),
        pytest.param(
            {},
            [(LOUD_TOGGLED_LEVEL_HWC, "Down")],
            {SEND_PATH: PLUS_12_DB},
            [(FADER_HWC, "fader", FADER_TOP), (DISPLAY_HWC, "text", " 12.0")],
            id="toggled-level-default-capped-at-plus-12",
        ),
        pytest.param({}, [("99", "Down")], {SEND_PATH: 1.0}, [], id="unmapped"),
        pytest.param({}, [(TOGGLED_LEVEL_HWC, "Up")], {SEND_PATH: 1.0}, [], id="up"),
        pytest.param(
            {},
            [(MUTE_BUTTON_HWC, "Down")],
            {MUTE_PATH: 1.0},
            [(MUTE_BUTTON_HWC, "mode", 4)],
            id="mute",
        ),
        pytest.param(
            {},
            [(MUTE_BUTTON_HWC, "Down"), (MUTE_BUTTON_HWC, "Down")],
            {MUTE_PATH: 0.0},
            [(MUTE_BUTTON_HWC, "mode", 4), (MUTE_BUTTON_HWC, "mode", 0)],
            id="mute-again-unmutes",
        ),
        pytest.param({}, [(MUTE_BUTTON_HWC, "Up")], {MUTE_PATH: 0.0}, [], id="mute-up"),
        pytest.param(
            {},
            [(SOLO_BUTTON_HWC, "Down")],
            {SOLO_PATH: 1.0, OVERRIDE_PATH: -1.0},
            [(OVERRIDE_BUTTON_HWC, "mode", 0)],
            id="solo-ends-override",
        ),
        pytest.param(
            {SOLO_PATH: 1.0},
            [(SOLO_BUTTON_HWC, "Down")],
            {SOLO_PATH: 1.0, OVERRIDE_PATH: -1.0},
            [(OVERRIDE_BUTTON_HWC, "mode", 0)],
            id="solo-during-override-stays-on",
        ),
        pytest.param(
            {SOLO_PATH: 1.0, OVERRIDE_PATH: -1.0},
            [(SOLO_BUTTON_HWC, "Down")],
            {SOLO_PATH: 0.0, OVERRIDE_PATH: -1.0},
            [(OVERRIDE_BUTTON_HWC, "mode", 0)],
            id="solo-toggles-without-override",
        ),
        pytest.param(
            {},
            [(OVERRIDE_BUTTON_HWC, "Down")],
            {OVERRIDE_PATH: -1.0},
            [(OVERRIDE_BUTTON_HWC, "mode", 0)],
            id="override-off",
        ),
        pytest.param(
            {OVERRIDE_PATH: -1.0},
            [(OVERRIDE_BUTTON_HWC, "Down")],
            {OVERRIDE_PATH: 1024.0},
            [(OVERRIDE_BUTTON_HWC, "mode", 4)],
            id="override-on",
        ),
        pytest.param(
            {},
            [(OTHER_OVERRIDE_BUTTON_HWC, "Down")],
            {OVERRIDE_PATH: 1025.0},
            [(OVERRIDE_BUTTON_HWC, "mode", 0)],
            id="override-other-input",
        ),
    ],
)
async def test_motu_controller_feedback(
    controller, panel, recorder, store, initial, events, stored, feedback
):
    """Starting from the fixture data updated with `initial`, send the panel
    events (hwcid, value) in order, then check the stored values and what the
    panel got back. Each change an event causes carries its hwcid as the origin,
    for echo suppression."""
    store.data.update(initial)
    for hwcid, value in events:
        recorder.changes.clear()
        await controller.process_hwc(hwcid, value)
        origins = [o for _, feed, o in recorder.changes if feed == FEED_DATASTORE]
        assert set(origins) <= {str(hwcid)}
    assert {path: store.data[path] for path in stored} == stored
    assert _feedback(panel.sent) == feedback


@pytest.mark.parametrize(
    ("hwcid", "value", "warning"),
    [
        pytest.param(
            FADER_HWC,
            "600",
            f"Unable to set path {SEND_PATH} to 600:"
            f" MOTU did not accept the change to {SEND_PATH} (down)",
            id="fader",
        ),
        pytest.param(
            MUTE_BUTTON_HWC,
            "Down",
            f"Unable to toggle path {MUTE_PATH}:"
            f" MOTU did not accept the change to {MUTE_PATH} (down)",
            id="toggle",
        ),
        pytest.param(
            OVERRIDE_BUTTON_HWC,
            "Down",
            f"Unable to set path {OVERRIDE_PATH} to -1.0:"
            f" MOTU did not accept the change to {OVERRIDE_PATH} (down)",
            id="override",
        ),
    ],
)
async def test_motu_controller_logs_rejected_writes(
    controller, http, panel, store, caplog, hwcid, value, warning
):
    """A write the MOTU rejects is logged with the reason; the store and panel
    are unchanged."""
    before = dict(store.data)
    http.responses = [motu.MotuRequestError("down")]
    await controller.process_hwc(hwcid, value)
    assert warning in caplog.text
    assert store.data == before
    assert panel.sent == []


@pytest.mark.parametrize(
    ("hwcid", "value", "message"),
    [
        pytest.param(
            FADER_HWC,
            "600",
            f"Unable to set path {SEND_PATH} to 600: MOTU is unreachable",
            id="fader",
        ),
        pytest.param(
            MUTE_BUTTON_HWC,
            "Down",
            f"Unable to toggle path {MUTE_PATH}: MOTU is unreachable",
            id="toggle",
        ),
        pytest.param(
            OVERRIDE_BUTTON_HWC,
            "Down",
            f"Unable to set path {OVERRIDE_PATH} to -1.0: MOTU is unreachable",
            id="override",
        ),
    ],
)
async def test_motu_controller_logs_skipped_writes_at_debug(
    controller, datastore, http, panel, store, caplog, hwcid, value, message
):
    """A write skipped during an outage is logged at debug, not as a warning;
    the store and panel are unchanged."""
    before = dict(store.data)
    await datastore.handle_outage()
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="binding"):
        await controller.process_hwc(hwcid, value)
    assert ("binding", logging.DEBUG, message) in caplog.record_tuples
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    assert http.requests == []
    assert store.data == before
    assert panel.sent == []


@pytest.mark.parametrize(
    ("hwcid", "value", "warning"),
    [
        pytest.param(
            TOGGLED_LEVEL_HWC, "Down", "Unable to read path", id="toggled-level-read"
        ),
        pytest.param(FADER_HWC, "600", "Unable to set path", id="fader-write"),
    ],
)
async def test_motu_controller_logs_unknown_paths(
    controller, panel, store, caplog, hwcid, value, warning
):
    """A mapped path the MOTU doesn't have is logged and nothing is written."""
    del store.data[SEND_PATH]
    await controller.process_hwc(hwcid, value)
    assert warning in caplog.text
    assert SEND_PATH not in store.data
    assert panel.sent == []


@pytest.mark.parametrize(
    ("pre_fader", "initial", "meter"),
    [
        pytest.param(
            True,
            {MUTE_PATH: 1.0},
            {"data1": METER_UNITY, "peak1": METER_UNITY},
            id="pre-fader-ignores-mute",
        ),
        pytest.param(
            False,
            {},
            {"data1": METER_UNITY, "peak1": METER_UNITY},
            id="post-fader-unity",
        ),
        pytest.param(
            False,
            {SEND_PATH: 0.5},
            {"data1": METER_MINUS_6_DB, "peak1": METER_MINUS_6_DB},
            id="post-fader-scaled",
        ),
        pytest.param(False, {MUTE_PATH: 1.0}, {}, id="post-fader-muted"),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_panel_controller_meters(
    store,
    ready_panel,
    http,
    pre_fader,
    initial,
    meter,
):
    """One meters update at 0 dB on channel 0. A post-fader meter is scaled by
    the fader gain and drops to silence when muted."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC])
    store.data.update(initial)
    # A full-scale sample on channel 0 is 0 dB.
    update = {f"{METER_PATH}/0": [motu.METER_SCALE]}
    feedback = _panel_controller(
        {
            METER_PATH: {
                # A "display<n>" target is a meter.
                "display1": {
                    "hwcid": METER_HWC,
                    "channels": [0],
                    "pre_fader": pre_fader,
                    "fader_path": SEND_PATH,
                    "mute_path": MUTE_PATH,
                    "audio_meter": {"mono": True},
                }
            }
        },
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data=update,
    )
    await feedback.on_change(update, feed=FEED_METERS)
    assert ready_panel.sent == [
        ready_panel.cmd_wakeup(),
        ready_panel.hwc_meter(METER_HWC, mono=True, **meter),
    ]


@pytest.mark.parametrize(
    ("display", "update", "initial", "steps"),
    [
        pytest.param(
            _post_fader_meter_display(METER_HWC),
            {f"{METER_PATH}/0": [motu.METER_SCALE]},
            {MUTE_PATH: 1.0},
            [
                ({MUTE_PATH: 0.0}, {"data1": METER_UNITY, "peak1": METER_UNITY}),
                ({MUTE_PATH: 1.0}, {}),
            ],
            id="unmute-and-mute",
        ),
        pytest.param(
            _post_fader_meter_display(METER_HWC),
            {f"{METER_PATH}/0": [motu.METER_SCALE]},
            {},
            [
                (
                    {SEND_PATH: 0.5},
                    {"data1": METER_MINUS_6_DB, "peak1": METER_MINUS_6_DB},
                )
            ],
            id="fader-move",
        ),
        pytest.param(
            {
                **_post_fader_meter_display(METER_HWC),
                "channels": [0, 1],
                "audio_meter": {"mono": False},
            },
            {
                f"{METER_PATH}/0": [0, motu.METER_SCALE],
                f"{METER_PATH}/1": [0, motu.METER_SCALE // 2],
            },
            {MUTE_PATH: 1.0},
            [({MUTE_PATH: 0.0}, {"data2": METER_MINUS_6_DB, "peak2": METER_UNITY})],
            id="second-channel-of-a-stereo-meter",
        ),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_constant_meter_is_sent_when_its_multiplier_changes(
    store, ready_panel, http, display, update, initial, steps
):
    """The samples stay the same while the fader or the mute changes. Neither path
    is mapped to a panel control."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC])
    store.data.update(initial)
    controller = _panel_controller(
        {METER_PATH: {"display1": display}},
        panel=ready_panel,
        datastore=store,
        http=http,
    )
    await _update_meters(controller, update)
    for change, meter in steps:
        ready_panel.sent.clear()
        store.data.update(change)
        await controller.on_change(change, feed=FEED_DATASTORE)
        await _update_meters(controller, update)
        assert ready_panel.sent == [
            ready_panel.cmd_wakeup(),
            ready_panel.hwc_meter(METER_HWC, **display["audio_meter"], **meter),
        ]


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_muted_meter_is_sent_once_until_it_reappears(store, ready_panel, http):
    """A muted meter is sent empty once while its level changes, and once more
    when it reappears on the panel."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC])
    store.data[MUTE_PATH] = 1.0
    controller = _panel_controller(
        {METER_PATH: {"display1": _post_fader_meter_display(METER_HWC)}},
        panel=ready_panel,
        datastore=store,
        http=http,
    )
    samples = (500, 1000, motu.METER_SCALE)
    for sample in samples:
        await _update_meters(controller, {f"{METER_PATH}/0": [sample]})
    assert _meter_hwcids(ready_panel.sent) == [METER_HWC]

    ready_panel.sent.clear()
    await controller.on_change({"hwcids": {METER_HWC}}, feed=FEED_PANEL_MAP)
    for sample in samples:
        await _update_meters(controller, {f"{METER_PATH}/0": [sample]})
    assert _meter_hwcids(ready_panel.sent) == [METER_HWC]


async def test_a_missing_meter_path_warns_once(store, ready_panel, http, caplog):
    """A post-fader meter whose fader path the datastore lacks logs one
    warning across meter updates."""
    controller = _panel_controller(
        {
            METER_PATH: {
                "display1": {
                    **_mono_meter_display(METER_HWC),
                    "pre_fader": False,
                    "fader_path": MISSING_PATH,
                    "mute_path": MUTE_PATH,
                }
            }
        },
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data={f"{METER_PATH}/0": [motu.METER_SCALE]},
    )
    with caplog.at_level(logging.WARNING, logger="binding"):
        for _ in range(2):
            await controller.on_change(
                {f"{METER_PATH}/0": [motu.METER_SCALE]}, feed=FEED_METERS
            )
    assert [r.getMessage() for r in caplog.records] == [
        f"Meter {METER_HWC} shows pre-fader levels:"
        f" {MISSING_PATH} or {MUTE_PATH} has no value"
    ]


@pytest.mark.parametrize(
    ("sample", "wakes"),
    [
        pytest.param(motu.METER_SCALE, True, id="signal"),
        pytest.param(0, False, id="silence"),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_silent_meters_are_sent_without_waking_the_panel(
    store, ready_panel, http, sample, wakes
):
    """Meters that drop to silence are still sent, so that they read empty, but
    only a signal wakes the panel."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC])
    update = {f"{METER_PATH}/0": [sample]}
    controller = _panel_controller(
        {METER_PATH: {"display1": _mono_meter_display(METER_HWC)}},
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data=update,
    )
    ready_panel.last_activity = 0.0
    ready_panel.sent.clear()
    await controller.on_change(update, feed=FEED_METERS)
    assert _meter_hwcids(ready_panel.sent) == [METER_HWC]
    assert (ready_panel.cmd_wakeup() in ready_panel.sent) == wakes
    assert (ready_panel.last_activity > 0) == wakes


async def test_a_map_without_meters_does_not_wake_the_panel(store, ready_panel, http):
    controller = _panel_controller(
        FEEDBACK, panel=ready_panel, datastore=store, http=http
    )
    await _update_meters(controller, {f"{METER_PATH}/0": [motu.METER_SCALE]})
    assert ready_panel.sent == []


@pytest.mark.parametrize(
    ("hwcids", "feedback", "meters", "warns", "logged"),
    [
        pytest.param(
            {*ALL_CONTROLS, METER_HWC, OTHER_METER_HWC, MISSING_PATH_HWC},
            [
                (FADER_HWC, "fader", FADER_UNITY),
                (FADER_HWC, "mode", 4),
                (DISPLAY_HWC, "text", "  0.0"),
                (MUTE_BUTTON_HWC, "mode", 0),
                (OVERRIDE_BUTTON_HWC, "mode", 4),
            ],
            [METER_HWC, OTHER_METER_HWC],
            True,
            sorted([*ALL_CONTROLS, METER_HWC, OTHER_METER_HWC]),
            id="all-controls",
        ),
        pytest.param(
            {FADER_HWC},
            [(FADER_HWC, "fader", FADER_UNITY), (FADER_HWC, "mode", 4)],
            [],
            False,
            [FADER_HWC],
            id="a-fader",
        ),
        pytest.param(
            {MUTE_BUTTON_HWC},
            [(MUTE_BUTTON_HWC, "mode", 0)],
            [],
            False,
            [MUTE_BUTTON_HWC],
            id="a-button",
        ),
        pytest.param({METER_HWC}, [], [METER_HWC], False, [METER_HWC], id="a-meter"),
        pytest.param(
            {MISSING_PATH_HWC}, [], [], True, [], id="path-the-datastore-lacks"
        ),
        pytest.param({500}, [], [], False, [], id="control-without-feedback"),
    ],
)
async def test_panel_controller_resends_the_feedback_of_the_given_controls(
    store, panel, http, caplog, hwcids, feedback, meters, warns, logged
):
    """The controls that appear in the panel map get every mapped datastore
    value with its full style and a meter frame even though nothing changed, in
    one write. A path the datastore lacks is logged once. The info log gives the
    number of controls whose feedback was built, and is left out when nothing
    is sent."""
    controller = _panel_controller(
        {
            **FEEDBACK,
            MISSING_PATH: {
                "button": {"hwcid": MISSING_PATH_HWC, "mode": {"state": (4, 0)}}
            },
            METER_PATH: {
                "display1": _mono_meter_display(METER_HWC),
                "display2": _mono_meter_display(OTHER_METER_HWC),
            },
        },
        panel=panel,
        datastore=store,
        http=http,
        meters_data=FULL_SCALE_METERS_DATA,
    )
    with caplog.at_level(logging.INFO, logger="binding"):
        await controller.on_change({"hwcids": hwcids}, feed=FEED_PANEL_MAP)
    writes = [message for message in panel.sent if message != panel.cmd_wakeup()]
    assert len(writes) == (1 if feedback or meters else 0)
    assert _feedback(panel.sent) == feedback
    assert _meter_hwcids(panel.sent) == meters
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ([f"Path {MISSING_PATH} is not available"] if warns else [])
    logs = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Sending the panel feedback")
    ]
    expected = f"Sending the panel feedback for {len(logged)} controls"
    assert logs == ([expected] if logged else [])


@pytest.mark.parametrize(
    ("appeared", "meter_resent"),
    [
        pytest.param({FADER_HWC}, False, id="a-fader"),
        pytest.param({METER_HWC}, True, id="the-meter"),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_live_meter_update_after_a_resend_sends_only_changed_meters(
    store,
    ready_panel,
    http,
    appeared,
    meter_resent,
):
    """Re-sending a meter forces out only that meter, even though its samples are
    unchanged. The next live meter update with the same samples sends nothing,
    whichever controls were re-sent."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC, OTHER_METER_HWC])
    controller = _panel_controller(
        {
            **FEEDBACK,
            METER_PATH: {
                "display1": _mono_meter_display(METER_HWC),
                "display2": _mono_meter_display(OTHER_METER_HWC),
            },
        },
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data={f"{METER_PATH}/0": [motu.METER_SCALE]},
    )
    live_update = {f"{METER_PATH}/1": [motu.METER_SCALE]}
    await _update_meters(controller, live_update)
    assert _meter_hwcids(ready_panel.sent) == [METER_HWC, OTHER_METER_HWC]

    ready_panel.sent.clear()
    await controller.on_change({"hwcids": appeared}, feed=FEED_PANEL_MAP)
    assert _meter_hwcids(ready_panel.sent) == ([METER_HWC] if meter_resent else [])

    ready_panel.sent.clear()
    await _update_meters(controller, live_update)
    assert _meter_hwcids(ready_panel.sent) == []


@pytest.mark.parametrize(
    ("change", "sent"),
    [
        pytest.param({f"{METER_PATH}/2": [0]}, [], id="unchanged"),
        pytest.param({f"{METER_PATH}/2": [100]}, [METER_HWC], id="level"),
        pytest.param(
            {f"{METER_PATH}/2": [motu.METER_SCALE], f"{METER_PATH}/3": [0]},
            [METER_HWC],
            id="peak-in-a-batch",
        ),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_live_meter_update_sends_a_changed_level_or_peak(
    store, ready_panel, http, change, sent
):
    """The meter shows a silent level with a peak of 500 before the change."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC])
    controller = _panel_controller(
        {METER_PATH: {"display1": _mono_meter_display(METER_HWC)}},
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data={f"{METER_PATH}/0": [500]},
    )
    await _update_meters(controller, {f"{METER_PATH}/1": [0]})
    ready_panel.sent.clear()
    await _update_meters(controller, change)
    assert _meter_hwcids(ready_panel.sent) == sent


@pytest.mark.parametrize(
    ("data", "feed"),
    [
        pytest.param(
            {"hwcids": {*ALL_CONTROLS, METER_HWC}}, FEED_PANEL_MAP, id="resend"
        ),
        pytest.param(
            {f"{METER_PATH}/0": [motu.METER_SCALE]}, FEED_METERS, id="live-meters"
        ),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_held_wakeup_does_not_send_old_state_after_newer_state(
    store, ready_panel, http, monkeypatch, data, feed
):
    """Newer fader, mute and meter values are sent while a resend or a live
    meter update is in progress, so nothing older follows once it finishes."""
    await handle_raw_panel_map_until_reported(ready_panel, [*ALL_CONTROLS, METER_HWC])
    controller = _panel_controller(
        {**FEEDBACK, METER_PATH: {"display1": _post_fader_meter_display(METER_HWC)}},
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data={f"{METER_PATH}/0": [motu.METER_SCALE]},
    )
    finish_wakeup = asyncio.Event()
    wakeups = 0

    async def wakeup():
        nonlocal wakeups
        wakeups += 1
        if wakeups == 1:
            await finish_wakeup.wait()

    monkeypatch.setattr(ready_panel, "wakeup", wakeup)
    newer = {SEND_PATH: 0.5, MUTE_PATH: 1.0}
    async with asyncio.timeout(WAIT_TIMEOUT), asyncio.TaskGroup() as tasks:
        tasks.create_task(controller.on_change(data, feed=feed))
        # One tick lets the update run until it waits, if it waits at all.
        await asyncio.sleep(0)
        store.data.update(newer)
        await controller.on_change(newer, feed=FEED_DATASTORE)
        await controller.on_change({"hwcids": {METER_HWC}}, feed=FEED_PANEL_MAP)
        ready_panel.sent.clear()
        finish_wakeup.set()
    assert ready_panel.sent == []


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_meter_resend_is_seeded_from_the_newest_levels(
    store, ready_panel, http
):
    """The newest frame is silent, while slot 14 still holds a full-scale
    sample from an earlier lap."""
    await handle_raw_panel_map_until_reported(ready_panel, [METER_HWC])
    controller = _panel_controller(
        {METER_PATH: {"display1": _mono_meter_display(METER_HWC)}},
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data={
            f"{METER_PATH}/{METER_SLOTS - 1}": [motu.METER_SCALE],
            f"{METER_PATH}/0": [0],
        },
    )
    ready_panel.sent.clear()
    await controller.on_change({"hwcids": {METER_HWC}}, feed=FEED_PANEL_MAP)
    assert ready_panel.sent == [
        ready_panel.hwc_meter(METER_HWC, mono=True, peak1=METER_UNITY)
    ]


@pytest.mark.parametrize(
    ("feed", "stored", "change", "hwcid", "wakes", "feedback", "meters"),
    [
        pytest.param(
            FEED_DATASTORE,
            {MUTE_PATH: 1.0},
            {MUTE_PATH: 1.0},
            MUTE_BUTTON_HWC,
            False,
            [(MUTE_BUTTON_HWC, "mode", 4)],
            [],
            id="datastore",
        ),
        pytest.param(
            FEED_METERS,
            {},
            {f"{METER_PATH}/0": [motu.METER_SCALE]},
            METER_HWC,
            True,
            [],
            [METER_HWC],
            id="meters",
        ),
    ],
)
@pytest.mark.parametrize(
    ("reported_map_lines", "unreported_map_lines"),
    [
        pytest.param([], [], id="not-in-the-map"),
        pytest.param(["map={hwcid}:{hwcid}"], ["map={hwcid}:0"], id="asleep"),
        pytest.param([], ["map={hwcid}:{hwcid}"], id="awaiting-the-report"),
    ],
)
@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_live_feedback_is_held_until_the_control_is_reported(
    store,
    ready_panel,
    http,
    feed,
    stored,
    change,
    hwcid,
    wakes,
    feedback,
    meters,
    reported_map_lines,
    unreported_map_lines,
):
    """A live change for a control the panel has not reported available is not
    sent, while a meters update still wakes the panel. The report re-sends the
    control's feedback from the snapshots, which hold the change. The map lines
    are templates for the control's id."""
    controller = _panel_controller(
        {**FEEDBACK, METER_PATH: {"display1": _mono_meter_display(METER_HWC)}},
        panel=ready_panel,
        datastore=store,
        http=http,
        meters_data=FULL_SCALE_METERS_DATA,
    )
    ready_panel.add_change_handler(controller, feeds={FEED_PANEL_MAP})
    await handle_raw_panel_lines(
        ready_panel, *[line.format(hwcid=hwcid) for line in reported_map_lines]
    )
    await wait_until_panel_hwcids_availability_reported(ready_panel)
    await handle_raw_panel_lines(
        ready_panel, *[line.format(hwcid=hwcid) for line in unreported_map_lines]
    )
    ready_panel.sent.clear()
    store.data.update(stored)
    await controller.on_change(change, feed=feed)
    assert (_feedback(ready_panel.sent), _meter_hwcids(ready_panel.sent)) == ([], [])
    assert (ready_panel.cmd_wakeup() in ready_panel.sent) == wakes

    ready_panel.sent.clear()
    await handle_raw_panel_map_until_reported(ready_panel, [hwcid])
    assert (_feedback(ready_panel.sent), _meter_hwcids(ready_panel.sent)) == (
        feedback,
        meters,
    )


@pytest.mark.usefixtures("short_availability_report_settle_delay")
async def test_a_panel_map_burst_is_one_write_for_a_connection_and_a_wake_up(
    store, connected_panel, http
):
    """The controller is subscribed to the panel map as api.py does it. The map
    lines of a new connection and of a wake-up each end in one write."""
    controller = _panel_controller(
        FEEDBACK, panel=connected_panel, datastore=store, http=http
    )
    connected_panel.add_change_handler(controller, feeds={FEED_PANEL_MAP})
    topology = {"HWc": [{"id": hwcid} for hwcid in ALL_CONTROLS]}
    session_start = [
        RAW_PANEL_MODEL_LINE,
        f"_panelTopology_HWC={json.dumps(topology)}",
        *raw_panel_map_lines(ALL_CONTROLS),
    ]
    await handle_raw_panel_lines_one_per_turn(connected_panel, *session_start)
    await wait_until_panel_hwcids_availability_reported(connected_panel)
    assert len(connected_panel.sent) == 1
    first_write = _feedback(connected_panel.sent)
    assert {hwcid for hwcid, _, _ in first_write} == set(ALL_CONTROLS)

    sleeping = [f"map={hwcid}:0" for hwcid in ALL_CONTROLS]
    await handle_raw_panel_lines(connected_panel, "_isSleeping=1", *sleeping)
    await handle_raw_panel_lines(connected_panel, "_isSleeping=0")
    await handle_raw_panel_lines_one_per_turn(connected_panel, *session_start[2:])
    await wait_until_panel_hwcids_availability_reported(connected_panel)
    assert len(connected_panel.sent) == 2
    assert _feedback(connected_panel.sent[1:]) == first_write
