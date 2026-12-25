"""Helpers shared by the test modules."""

import asyncio
import json
from collections.abc import Iterable

import raw_panel

MUTE_PATH = "mix/chan/0/matrix/mute"
SEND_PATH = "mix/chan/0/matrix/aux/0/send"
EQ_GAIN_PATH = "mix/chan/0/eq/mid1/gain"
PEAK_PATH = "mix/chan/0/comp/peak"
FORMAT_PATH = "mix/chan/0/config/format"
CHAN1_MUTE_PATH = "mix/chan/1/matrix/mute"
UNKNOWN_MUTE_PATH = "mix/chan/48/matrix/mute"
METER_PATH = "mix/level"
# The MOTU keeps the meter levels in a ring buffer of this many slots.
METER_SLOTS = 15
ERR_SCALES = "'scale' must be one of: linear, db, fader"
INIT_COMMANDS = 8  # what RawPanel.initialize() sends on connect
# Seconds a test or fake waits for the code under test to finish.
WAIT_TIMEOUT = 1
# PanelSupervisor retry intervals short enough for tests, in seconds. The max
# is not a doubling of the min, so a delay that reaches it is cut to it.
SUPERVISOR_MIN_RETRY_INTERVAL = 0.001
SUPERVISOR_MAX_RETRY_INTERVAL = 0.003


async def wait_forever() -> None:
    """Wait until canceled: a loop or a call that never finishes."""
    await asyncio.Event().wait()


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
# The map lines of a panel that goes to sleep: its controls are unavailable.
RAW_PANEL_SLEEPING_MAP_LINES = ["map=1:0", "map=2:0"]
# A panel without components finishes its session start with these two lines.
RAW_PANEL_EMPTY_TOPOLOGY_LINE = '_panelTopology_HWC={"HWc":[]}'
RAW_PANEL_SESSION_START_LINES = [
    RAW_PANEL_MODEL_LINE,
    RAW_PANEL_TOPOLOGY_LINE,
    *RAW_PANEL_MAP_LINES,
]


def raw_panel_map_lines(hwcids: Iterable[int]) -> list[str]:
    """The map lines of a Raw Panel whose controls use their own ids."""
    return [f"map={hwcid}:{hwcid}" for hwcid in hwcids]


async def handle_raw_panel_lines(panel: raw_panel.RawPanel, *lines: str) -> None:
    """Handle the lines as if the Raw Panel had sent them to the bridge."""
    for line in lines:
        await panel.handle_request(line)


async def handle_raw_panel_lines_one_per_turn(
    panel: raw_panel.RawPanel, *lines: str
) -> None:
    """Handle the lines like handle_raw_panel_lines, each in its own turn of the
    event loop, as they arrive from a real connection."""
    for line in lines:
        await panel.handle_request(line)
        await asyncio.sleep(0)


async def wait_until_panel_hwcids_availability_reported(
    panel: raw_panel.RawPanel,
) -> None:
    """Wait until the task that reports the panel hwcids that became available
    has finished, if one is running."""
    task = panel._availability_report_task
    if task is not None:
        async with asyncio.timeout(WAIT_TIMEOUT):
            await task
    assert panel._availability_report_task is None


async def handle_raw_panel_map_until_reported(
    panel: raw_panel.RawPanel, hwcids: Iterable[int]
) -> None:
    """Handle the map lines of the controls with these ids, and wait until the
    ready panel has reported them available."""
    await handle_raw_panel_lines(panel, *raw_panel_map_lines(hwcids))
    await wait_until_panel_hwcids_availability_reported(panel)
