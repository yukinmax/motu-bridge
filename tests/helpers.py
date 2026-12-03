"""Helpers shared by the test modules."""

import json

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


def raw_panel_sent_line(message: list) -> str:
    """The line RawPanel.send() writes to the panel for a message, which is what a
    PanelServer records."""
    return json.dumps(message, separators=(",", ":"))


# The lines a Raw Panel sends when a session starts: its model, its topology
# with two components (ids 1 and 2) and a map entry for each of them.
RAW_PANEL_MODEL_LINE = "_model=Air Fly"
RAW_PANEL_TOPOLOGY_LINE = (
    '_panelTopology_HWC={"HWc":[{"id":1,"type":15},{"id":2,"type":15}]}'
)
RAW_PANEL_MAP_LINES = ["map=1:1", "map=2:2"]
RAW_PANEL_SESSION_START_LINES = [
    RAW_PANEL_MODEL_LINE,
    RAW_PANEL_TOPOLOGY_LINE,
    *RAW_PANEL_MAP_LINES,
]
