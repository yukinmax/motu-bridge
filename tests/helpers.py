"""Helpers shared by the test modules."""

MUTE_PATH = "mix/chan/0/matrix/mute"
SEND_PATH = "mix/chan/0/matrix/aux/0/send"
EQ_GAIN_PATH = "mix/chan/0/eq/mid1/gain"
PEAK_PATH = "mix/chan/0/comp/peak"
FORMAT_PATH = "mix/chan/0/config/format"
CHAN1_MUTE_PATH = "mix/chan/1/matrix/mute"
UNKNOWN_MUTE_PATH = "mix/chan/48/matrix/mute"
METER_PATH = "mix/level"
ERR_SCALES = "'scale' must be one of: linear, db, fader"


def err_no_such_path(path: str) -> str:
    return f"No such MOTU path: {path}"
