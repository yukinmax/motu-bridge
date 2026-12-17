"""Mixer levels, scales, codecs, controls and service."""

import inspect
import math
import re

import pytest

import binding
import mixer
from helpers import (
    CHAN1_MUTE_PATH,
    EQ_GAIN_PATH,
    ERR_SCALES,
    FORMAT_PATH,
    MUTE_PATH,
    PEAK_PATH,
    SEND_PATH,
    UNKNOWN_MUTE_PATH,
    err_no_such_path,
)
from motu import DEVICE_DECIMALS

# FADER_TAPER puts silence at 0, -30 dB at 125, 0 dB at 750 and +12 dB at 1000.
# The built-in level scales plus the panel fader scale, as MixerService uses them.
ALL_LEVEL_SCALES = {**mixer.LEVEL_SCALES, **binding.FADER_SCALES}
# A send's codec as api.py's service builds it, with the panel's scales.
SEND_CODEC = mixer.LevelCodec(0.0, 4.0, ALL_LEVEL_SCALES)
PEAK_CODEC = mixer.EnumCodec({0: "RMS", 1: "Peak"})
EQ_GAIN_CODEC = mixer.NumberCodec(-20.0, 20.0, "dB")
PLUS_12_DB = round(10**0.6, DEVICE_DECIMALS)
MINUS_10_DB = round(10**-0.5, DEVICE_DECIMALS)

MUTE_SPEC_PATH = "mix/ctrls/matrix/mute"


# ---------------------------------------------------------------------------
# Levels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gain", "db"),
    [
        pytest.param(1, 0.0, id="unity"),
        pytest.param(10, 20.0, id="plus-20"),
        pytest.param(0, -math.inf, id="silence"),
    ],
)
def test_gain_to_db(gain, db):
    assert mixer.gain_to_db(gain) == db


@pytest.mark.parametrize(
    ("db", "gain"),
    [
        pytest.param(0, 1.0, id="unity"),
        pytest.param(20, 10.0, id="plus-20"),
        pytest.param(-math.inf, 0.0, id="silence"),
        pytest.param(1e300, math.inf, id="overflow"),
    ],
)
def test_db_to_gain(db, gain):
    assert mixer.db_to_gain(db) == gain


# ---------------------------------------------------------------------------
# Scales
# ---------------------------------------------------------------------------


def test_level_scales_default_first():
    assert dict(mixer.LEVEL_SCALES) == {
        mixer.LINEAR_SCALE_NAME: mixer.LINEAR_SCALE,
        mixer.DB_SCALE_NAME: mixer.DB_SCALE,
    }
    assert next(iter(mixer.LEVEL_SCALES)) == mixer.LINEAR_SCALE_NAME


@pytest.mark.parametrize(
    ("scale", "number", "gain"),
    [
        pytest.param(mixer.LINEAR_SCALE, 0.123456789, 0.123456789, id="linear"),
        pytest.param(mixer.DB_SCALE, 0, 1.0, id="db-unity"),
        pytest.param(mixer.DB_SCALE, 20, 10.0, id="db-plus-20"),
        pytest.param(mixer.DB_SCALE, -math.inf, 0.0, id="db-silence"),
        pytest.param(binding.FADER_TAPER_SCALE, 0, 0.0, id="fader-bottom"),
        pytest.param(binding.FADER_TAPER_SCALE, 1000, 10**0.6, id="fader-top"),
    ],
)
def test_scale_to_gain(scale, number, gain):
    assert scale.to_gain(number) == gain


@pytest.mark.parametrize(
    ("scale", "gain", "number"),
    [
        pytest.param(mixer.LINEAR_SCALE, 0.3, 0.3, id="linear"),
        pytest.param(mixer.DB_SCALE, 1.0, 0.0, id="db-unity"),
        pytest.param(mixer.DB_SCALE, 0.0, -math.inf, id="db-silence"),
        pytest.param(binding.FADER_TAPER_SCALE, 1.0, 750, id="fader-unity"),
        pytest.param(binding.FADER_TAPER_SCALE, 0.0, 0, id="fader-silence"),
        pytest.param(binding.FADER_TAPER_SCALE, PLUS_12_DB, 1000, id="fader-top"),
    ],
)
def test_scale_from_gain(scale, gain, number):
    assert scale.from_gain(gain) == number


INVALID_NUMBERS = {
    "null": None,
    "bool": True,
    "string": "1",
    "list": [1],
    "inf": math.inf,
    "nan": math.nan,
    "huge-int": 10**400,
}


@pytest.mark.parametrize("number", INVALID_NUMBERS.values(), ids=INVALID_NUMBERS.keys())
@pytest.mark.parametrize(
    "scale", ALL_LEVEL_SCALES.values(), ids=ALL_LEVEL_SCALES.keys()
)
def test_scale_rejects_invalid_number(scale, number):
    with pytest.raises(mixer.InvalidValue, match="'value' must be a finite number"):
        scale.to_gain(number)


@pytest.mark.parametrize(
    "scale",
    [mixer.LINEAR_SCALE, binding.FADER_TAPER_SCALE],
    ids=[mixer.LINEAR_SCALE_NAME, binding.FADER_SCALE_NAME],
)
def test_scale_rejects_minus_inf(scale):
    """-inf is silence only on the db scale."""
    with pytest.raises(mixer.InvalidValue, match="'value' must be a finite number"):
        scale.to_gain(-math.inf)


# ---------------------------------------------------------------------------
# Codecs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "scales", "codec"),
    [
        pytest.param("bool:0", mixer.LEVEL_SCALES, mixer.BoolCodec(), id="bool"),
        pytest.param("enum:0:0=RMS:1=Peak", mixer.LEVEL_SCALES, PEAK_CODEC, id="enum"),
        pytest.param(
            "real:2:1:10", mixer.LEVEL_SCALES, mixer.NumberCodec(1.0, 10.0), id="number"
        ),
        pytest.param(
            "real:0:-20:20:dB", mixer.LEVEL_SCALES, EQ_GAIN_CODEC, id="number-unit"
        ),
        pytest.param(
            "real:0:0:4:linear",
            mixer.LEVEL_SCALES,
            mixer.LevelCodec(0.0, 4.0),
            id="level",
        ),
        pytest.param(
            "real:0:0:4:linear", SEND_CODEC.scales, SEND_CODEC, id="level-extra-scales"
        ),
    ],
)
def test_parse_spec(spec, scales, codec):
    assert mixer.parse_spec(spec, scales) == codec


def test_level_codec_shares_level_scales():
    assert mixer.LevelCodec(0.0, 4.0).scales is mixer.LEVEL_SCALES


@pytest.mark.parametrize(
    ("codec", "stored", "scale", "reading"),
    [
        pytest.param(mixer.BoolCodec(), 1.0, None, mixer.Reading(True), id="bool-on"),
        pytest.param(mixer.BoolCodec(), 0, None, mixer.Reading(False), id="bool-off"),
        pytest.param(PEAK_CODEC, 1.0, None, mixer.Reading(1), id="enum"),
        pytest.param(
            EQ_GAIN_CODEC, 3, None, mixer.Reading(3.0, {"unit": "dB"}), id="number"
        ),
        pytest.param(
            mixer.NumberCodec(0.0, 1.0),
            1,
            None,
            mixer.Reading(1.0, {"unit": None}),
            id="number-no-unit",
        ),
        pytest.param(
            mixer.NumberCodec(20.0, 20000.0, "Hz"),
            495.51001,
            None,
            mixer.Reading(495.51001, {"unit": "Hz"}),
            id="number-not-rounded",
        ),
        pytest.param(
            SEND_CODEC,
            0.5,
            "linear",
            mixer.Reading(0.5, {"scale": "linear"}),
            id="linear",
        ),
        pytest.param(
            SEND_CODEC, 0, "linear", mixer.Reading(0.0, {"scale": "linear"}), id="int"
        ),
        pytest.param(
            SEND_CODEC, 1.0, "db", mixer.Reading(0.0, {"scale": "db"}), id="db"
        ),
        pytest.param(
            SEND_CODEC,
            0.5,
            "db",
            mixer.Reading(20 * math.log10(0.5), {"scale": "db"}),
            id="db-not-rounded",
        ),
        pytest.param(
            SEND_CODEC,
            0.0,
            "db",
            mixer.Reading(-math.inf, {"scale": "db"}),
            id="db-silence",
        ),
        pytest.param(
            SEND_CODEC, 0.0, "fader", mixer.Reading(0, {"scale": "fader"}), id="fader"
        ),
    ],
)
def test_codec_decode(codec, stored, scale, reading):
    assert codec.decode(stored, scale) == reading


@pytest.mark.parametrize(
    ("codec", "value", "scale", "stored"),
    [
        pytest.param(mixer.BoolCodec(), True, None, 1.0, id="bool-on"),
        pytest.param(mixer.BoolCodec(), False, None, 0.0, id="bool-off"),
        pytest.param(PEAK_CODEC, 1, None, 1.0, id="enum"),
        pytest.param(EQ_GAIN_CODEC, 20, None, 20.0, id="number-max"),
        pytest.param(EQ_GAIN_CODEC, -0.14, None, -0.14, id="number"),
        pytest.param(SEND_CODEC, 0.25, "linear", 0.25, id="linear"),
        pytest.param(SEND_CODEC, 0.1234567, "linear", 0.123457, id="linear-rounds"),
        pytest.param(SEND_CODEC, 4e-7, "linear", 0.0, id="linear-below-resolution"),
        pytest.param(SEND_CODEC, 6e-7, "linear", 1e-6, id="linear-resolution"),
        pytest.param(SEND_CODEC, 100, "linear", 4.0, id="linear-clamps-high"),
        pytest.param(SEND_CODEC, -3, "linear", 0.0, id="linear-clamps-low"),
        pytest.param(SEND_CODEC, -10, "db", MINUS_10_DB, id="db"),
        pytest.param(SEND_CODEC, 12, "db", PLUS_12_DB, id="db-plus-12"),
        pytest.param(SEND_CODEC, 13, "db", 4.0, id="db-clamps-high"),
        pytest.param(SEND_CODEC, 1e300, "db", 4.0, id="db-overflow"),
        pytest.param(SEND_CODEC, -120, "db", 1e-6, id="db-minus-120"),
        pytest.param(SEND_CODEC, -121, "db", 1e-6, id="db-rounds-up"),
        pytest.param(SEND_CODEC, -127, "db", 0.0, id="db-rounds-down"),
        pytest.param(SEND_CODEC, -math.inf, "db", 0.0, id="db-silence"),
        pytest.param(SEND_CODEC, 0, "fader", 0.0, id="fader-bottom"),
        pytest.param(SEND_CODEC, 1000, "fader", PLUS_12_DB, id="fader-top"),
        pytest.param(SEND_CODEC, 5000, "fader", PLUS_12_DB, id="fader-clamps-high"),
        pytest.param(SEND_CODEC, 1e300, "fader", PLUS_12_DB, id="fader-overflow"),
        pytest.param(SEND_CODEC, -50, "fader", 0.0, id="fader-clamps-low"),
        pytest.param(mixer.LevelCodec(0.5, 4.0), 0, "linear", 0.5, id="spec-minimum"),
        pytest.param(mixer.LevelCodec(0.5, 4.0), -200, "db", 0.5, id="spec-minimum-db"),
    ],
)
def test_codec_encode(codec, value, scale, stored):
    assert codec.encode(value, scale) == stored


@pytest.mark.parametrize(
    ("codec", "value", "scale", "message"),
    [
        pytest.param(
            mixer.BoolCodec(), 1, None, "must be true or false", id="bool-int"
        ),
        pytest.param(
            mixer.BoolCodec(), "true", None, "must be true or false", id="bool-str"
        ),
        pytest.param(
            mixer.BoolCodec(), None, None, "must be true or false", id="bool-null"
        ),
        pytest.param(
            PEAK_CODEC, 2, None, "one of: 0 (RMS), 1 (Peak)", id="enum-unknown"
        ),
        pytest.param(
            PEAK_CODEC, True, None, "one of: 0 (RMS), 1 (Peak)", id="enum-bool"
        ),
        pytest.param(
            PEAK_CODEC, "Peak", None, "one of: 0 (RMS), 1 (Peak)", id="enum-name"
        ),
        pytest.param(PEAK_CODEC, [], None, "one of: 0 (RMS), 1 (Peak)", id="enum-list"),
        pytest.param(PEAK_CODEC, {}, None, "one of: 0 (RMS), 1 (Peak)", id="enum-dict"),
        pytest.param(
            EQ_GAIN_CODEC, 20.5, None, "between -20 and 20", id="number-range"
        ),
        pytest.param(EQ_GAIN_CODEC, True, None, "finite number", id="number-bool"),
        pytest.param(EQ_GAIN_CODEC, None, None, "finite number", id="number-null"),
        pytest.param(
            EQ_GAIN_CODEC, 10**400, None, "finite number", id="number-huge-int"
        ),
        pytest.param(SEND_CODEC, None, "linear", "finite number", id="level-null"),
    ],
)
def test_codec_encode_rejects(codec, value, scale, message):
    with pytest.raises(mixer.InvalidValue, match=re.escape(message)):
        codec.encode(value, scale)


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------


GATE_CODEC = mixer.LevelCodec(0.0, 1.0, SEND_CODEC.scales)


@pytest.mark.parametrize(
    ("path", "codec"),
    [
        pytest.param(MUTE_PATH, mixer.BoolCodec(), id="bool"),
        pytest.param(SEND_PATH, SEND_CODEC, id="aux-send"),
        pytest.param(
            "mix/chan/0/matrix/group/2/send",
            SEND_CODEC,
            id="group-send",
        ),
        pytest.param(
            "mix/chan/0/matrix/aux/2/pan",
            mixer.NumberCodec(-1.0, 1.0, "pan"),
            id="aux-pan",
        ),
        pytest.param("mix/chan/0/gate/threshold", GATE_CODEC, id="threshold"),
        pytest.param("mix/talkback/dim", GATE_CODEC, id="talkback-dim"),
        pytest.param(PEAK_PATH, PEAK_CODEC, id="enum"),
        pytest.param(
            "mix/chan/0/eq/highshelf/freq",
            mixer.NumberCodec(20.0, 20000.0, "Hz"),
            id="number",
        ),
        pytest.param("mix/aux/0/matrix/fader", SEND_CODEC, id="aux-fader"),
        pytest.param(
            "mix/aux/0/eq/lowshelf/mode",
            mixer.EnumCodec({0: "Shelf", 1: "Para"}),
            id="aux-eq",
        ),
        pytest.param(
            "mix/group/2/leveler/makeup",
            mixer.NumberCodec(0.0, 100.0, "%"),
            id="group-leveler",
        ),
        pytest.param(
            "mix/reverb/0/reverb/reverbtime",
            mixer.NumberCodec(100.0, 60000.0, "ms"),
            id="reverb",
        ),
        pytest.param(
            "mix/monitor/0/assign", mixer.NumberCodec(-2.0, 4096.0), id="monitor"
        ),
        pytest.param(
            "mix/talkback/chan", mixer.NumberCodec(-1.0, 48.0), id="talkback-chan"
        ),
        pytest.param(FORMAT_PATH, None, id="no-spec"),
        pytest.param("mix/monitor/0/solocount", None, id="section-missing"),
        pytest.param("mix/meterStripOrder", None, id="no-strip"),
        pytest.param(MUTE_SPEC_PATH, None, id="spec-itself"),
    ],
)
def test_controls_get(store, path, codec):
    """Controls as api.py builds them, with the panel's fader scale. A codec of
    None is a read-only control."""
    control = mixer.Controls(store, scales=binding.FADER_SCALES).get(path)
    assert control == mixer.Control(path, codec)


@pytest.mark.parametrize(
    "path",
    [
        pytest.param(UNKNOWN_MUTE_PATH, id="not-in-store"),
        pytest.param("mix/chan/0", id="strip"),
        pytest.param("chan/0/matrix/mute", id="no-mix-prefix"),
    ],
)
def test_controls_get_unknown(store, path):
    assert mixer.Controls(store).get(path) is None


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param("str:0", id="unknown-kind"),
        pytest.param("enum:0:x=Foo", id="enum-non-int-key"),
        pytest.param("int:0:1", id="missing-maximum"),
    ],
)
def test_controls_get_unreadable_spec_is_read_only(store, caplog, spec):
    """An unreadable spec makes its controls read-only, logged once per spec."""
    store.data[MUTE_SPEC_PATH] = spec
    controls = mixer.Controls(store)
    for path in (MUTE_PATH, CHAN1_MUTE_PATH):
        assert controls.get(path) == mixer.Control(path, None)
    assert caplog.messages == [
        f"Unreadable mix/ctrls spec {spec!r}; treating the control as read-only"
    ]


def test_controls_get_caches_codecs_and_follows_the_store(store):
    """A spec is parsed once, so a later change to it is not picked up, but a
    value removed from the store is."""
    controls = mixer.Controls(store)
    controls.get(MUTE_PATH)
    store.data[MUTE_SPEC_PATH] = "real:0:0:1"
    assert controls.get(MUTE_PATH).codec == mixer.BoolCodec()
    del store.data[MUTE_PATH]
    assert controls.get(MUTE_PATH) is None


# ---------------------------------------------------------------------------
# MixerService
# ---------------------------------------------------------------------------


@pytest.fixture
def service(store):
    return mixer.MixerService(store, scales=binding.FADER_SCALES)


async def _call(service, operation: str, *args):
    """Run read (sync), write or toggle (async) by name."""
    result = getattr(service, operation)(*args)
    return await result if inspect.isawaitable(result) else result


@pytest.mark.parametrize(
    ("path", "scale", "reading"),
    [
        pytest.param(CHAN1_MUTE_PATH, None, mixer.Reading(True), id="bool"),
        pytest.param(PEAK_PATH, None, mixer.Reading(0), id="enum"),
        pytest.param(
            EQ_GAIN_PATH,
            None,
            mixer.Reading(-0.14, {"unit": "dB"}),
            id="number",
        ),
        pytest.param(
            "mix/chan/0/matrix/aux/2/send",
            None,
            mixer.Reading(0.5, {"scale": "linear"}),
            id="level-default",
        ),
        pytest.param(
            SEND_PATH, "fader", mixer.Reading(750, {"scale": "fader"}), id="fader"
        ),
        pytest.param(FORMAT_PATH, None, mixer.Reading("1:0"), id="read-only"),
    ],
)
def test_service_read(service, path, scale, reading):
    assert service.read(path, scale) == reading


@pytest.mark.parametrize(
    ("path", "value", "scale", "response_scale", "stored", "reading"),
    [
        pytest.param(MUTE_PATH, True, None, None, 1.0, mixer.Reading(True), id="bool"),
        pytest.param(PEAK_PATH, 1, None, None, 1.0, mixer.Reading(1), id="enum"),
        pytest.param(
            EQ_GAIN_PATH,
            3.5,
            None,
            None,
            3.5,
            mixer.Reading(3.5, {"unit": "dB"}),
            id="number",
        ),
        pytest.param(
            SEND_PATH,
            -10,
            "db",
            None,
            MINUS_10_DB,
            mixer.Reading(20 * math.log10(MINUS_10_DB), {"scale": "db"}),
            id="db",
        ),
        pytest.param(
            SEND_PATH,
            12,
            "db",
            "fader",
            PLUS_12_DB,
            mixer.Reading(1000, {"scale": "fader"}),
            id="db-to-fader",
        ),
        pytest.param(
            SEND_PATH,
            1.0,
            None,
            "db",
            1.0,
            mixer.Reading(0.0, {"scale": "db"}),
            id="linear-to-db",
        ),
    ],
)
async def test_service_write(
    store, service, path, value, scale, response_scale, stored, reading
):
    assert await service.write(path, value, scale, response_scale) == reading
    assert store.writes == [(path, stored)]


@pytest.mark.parametrize(
    ("path", "reading", "stored"),
    [
        pytest.param(MUTE_PATH, mixer.Reading(True), 1.0, id="on"),
        pytest.param(CHAN1_MUTE_PATH, mixer.Reading(False), 0.0, id="off"),
        pytest.param(
            "mix/talkback/enable", mixer.Reading(True), 1.0, id="stored-as-int"
        ),
    ],
)
async def test_service_toggle(store, service, path, reading, stored):
    assert await service.toggle(path) == reading
    assert store.writes == [(path, stored)]


@pytest.mark.parametrize(
    ("operation", "args", "kwargs", "origin"),
    [
        pytest.param(
            "write", (SEND_PATH, 750, "fader"), {"origin": "13"}, "13", id="write"
        ),
        pytest.param("toggle", (MUTE_PATH,), {"origin": "1"}, "1", id="toggle"),
        pytest.param("write", (MUTE_PATH, False), {}, None, id="write-without-origin"),
    ],
)
async def test_service_forwards_origin(store, service, operation, args, kwargs, origin):
    """write and toggle pass origin to the store, for echo suppression."""
    await getattr(service, operation)(*args, **kwargs)
    assert store.origins == [origin]


@pytest.mark.parametrize(
    ("operation", "args", "error", "message"),
    [
        pytest.param(
            "read",
            (UNKNOWN_MUTE_PATH,),
            mixer.NotFound,
            err_no_such_path(UNKNOWN_MUTE_PATH),
            id="read-unknown",
        ),
        pytest.param(
            "read",
            (MUTE_PATH, "db"),
            mixer.InvalidValue,
            "has no 'scale' option",
            id="read-bool-scale",
        ),
        pytest.param(
            "read",
            (PEAK_PATH, "db"),
            mixer.InvalidValue,
            "has no 'scale' option",
            id="read-enum-scale",
        ),
        pytest.param(
            "read",
            (FORMAT_PATH, "db"),
            mixer.InvalidValue,
            "has no 'scale' option",
            id="read-read-only-scale",
        ),
        pytest.param(
            "read", (SEND_PATH, ""), mixer.InvalidValue, ERR_SCALES, id="read-empty"
        ),
        pytest.param(
            "read", (SEND_PATH, "DB"), mixer.InvalidValue, ERR_SCALES, id="read-case"
        ),
        pytest.param(
            "read", (SEND_PATH, 1), mixer.InvalidValue, ERR_SCALES, id="read-int"
        ),
        pytest.param(
            "read", (SEND_PATH, True), mixer.InvalidValue, ERR_SCALES, id="read-bool"
        ),
        pytest.param(
            "read", (SEND_PATH, []), mixer.InvalidValue, ERR_SCALES, id="read-list"
        ),
        pytest.param(
            "read", (SEND_PATH, {}), mixer.InvalidValue, ERR_SCALES, id="read-dict"
        ),
        pytest.param(
            "write",
            (SEND_PATH, 0.5, []),
            mixer.InvalidValue,
            ERR_SCALES,
            id="write-list-scale",
        ),
        pytest.param(
            "write",
            (UNKNOWN_MUTE_PATH, True),
            mixer.NotFound,
            err_no_such_path(UNKNOWN_MUTE_PATH),
            id="write-unknown",
        ),
        pytest.param(
            "write",
            (FORMAT_PATH, "2:0"),
            mixer.ReadOnly,
            f"{FORMAT_PATH} is read-only",
            id="write-read-only",
        ),
        pytest.param(
            "write",
            (SEND_PATH, 0.5, None, "volts"),
            mixer.InvalidValue,
            ERR_SCALES,
            id="write-response-scale",
        ),
        pytest.param(
            "toggle",
            (SEND_PATH,),
            mixer.NotToggleable,
            "is not an on/off control",
            id="toggle-level",
        ),
        pytest.param(
            "toggle",
            (PEAK_PATH,),
            mixer.NotToggleable,
            "is not an on/off control",
            id="toggle-enum",
        ),
        pytest.param(
            "toggle",
            (FORMAT_PATH,),
            mixer.ReadOnly,
            "is read-only",
            id="toggle-read-only",
        ),
        pytest.param(
            "toggle",
            (UNKNOWN_MUTE_PATH,),
            mixer.NotFound,
            err_no_such_path(UNKNOWN_MUTE_PATH),
            id="toggle-unknown",
        ),
    ],
)
async def test_service_errors(store, service, operation, args, error, message):
    with pytest.raises(error, match=re.escape(message)):
        await _call(service, operation, *args)
    assert not store.writes


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        pytest.param("read", (MUTE_PATH,), id="read"),
        pytest.param("write", (MUTE_PATH, True), id="write"),
        pytest.param("toggle", (MUTE_PATH,), id="toggle"),
    ],
)
async def test_service_not_loaded(store, service, operation, args):
    store.data.clear()
    with pytest.raises(mixer.NotLoaded, match="has not been loaded"):
        await _call(service, operation, *args)


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        pytest.param("write", (MUTE_PATH, True), id="write"),
        pytest.param("toggle", (MUTE_PATH,), id="toggle"),
    ],
)
async def test_service_rejected(store, service, operation, args):
    store.reject = True
    with pytest.raises(
        mixer.Rejected, match=f"did not accept the change to {MUTE_PATH} \\(down\\)"
    ):
        await _call(service, operation, *args)
    assert store.data[MUTE_PATH] == 0.0


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        pytest.param("write", (MUTE_PATH, True), id="write"),
        pytest.param("toggle", (MUTE_PATH,), id="toggle"),
    ],
)
async def test_service_unavailable_during_an_outage(store, service, operation, args):
    """A write skipped during an outage raises Unavailable, and reads still
    return the stored value."""
    store.unreachable = True
    with pytest.raises(mixer.Unavailable, match="MOTU is unreachable"):
        await _call(service, operation, *args)
    assert not store.writes
    assert service.read(MUTE_PATH).value is False
