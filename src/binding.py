"""Panel tapers, control and feedback maps, and the panel-MOTU change
controllers (feeds.ChangeHandler).

MotuController writes panel input through the shared mixer.MixerService.
PanelController turns MOTU changes into panel feedback.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, fields
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, assert_never, override

if TYPE_CHECKING:
    import raw_panel

import mixer
import motu
from feeds import (
    FEED_DATASTORE,
    FEED_METERS,
    FEED_PANEL_EVENTS,
    FEED_PANEL_MAP,
    ChangeHandler,
)

logger = logging.getLogger(__name__)

# The MixerService level scale name for panel fader positions.
FADER_SCALE_NAME = "fader"

OVERRIDE_PATH = "mix/monitor/0/override"
OVERRIDE_BASE = 1024.0
OVERRIDE_DISABLED = -1.0

# Ends of the panel fader and meter tapers, in dB.
MIN_DB = -120
MAX_DB = 12

# Panel raw and MOTU dB.
FADER_RANGE_MAPPING = (
    (0, -math.inf),
    ((1, 5), (MIN_DB, -60)),
    ((5, 125), (-60, -30)),
    ((125, 1000), (-30, MAX_DB)),
)
METER_RANGE_MAPPING = (
    (0, -math.inf),
    ((1, 1000), (-60, MAX_DB)),
)


def _segments(mapping: tuple, *, reverse: bool = False) -> tuple:
    """Expand a point (src, dst) or range ((lo, hi), (dst_lo, dst_hi)) to segments."""
    out = []
    for src, dst in mapping:
        if not isinstance(src, tuple):
            src, dst = (src, src), (dst, dst)
        if reverse:
            src, dst = dst, src
        out.append((float(src[0]), float(src[1]), float(dst[0]), float(dst[1])))
    return tuple(out)


def _lerp(value: float, segments: tuple) -> float:
    """Map value through segments. Clamps outside. Intervals are half-open."""
    first_lo, _, first_dst, _ = segments[0]
    _, last_hi, _, last_dst = segments[-1]
    if value <= first_lo:
        return first_dst
    if value >= last_hi:
        return last_dst
    for lo, hi, dst_lo, dst_hi in segments:
        if hi == lo:
            continue
        if lo <= value < hi:
            return dst_lo + (value - lo) / (hi - lo) * (dst_hi - dst_lo)
    return first_dst


class PiecewiseTaper:
    """A DbTaper interpolated linearly between the points and ranges of a table."""

    def __init__(self, mapping: tuple) -> None:
        self._to_db = _segments(mapping)
        self._from_db = _segments(mapping, reverse=True)

    def to_db(self, position: float) -> float:
        return _lerp(float(position), self._to_db)

    def from_db(self, db: float) -> int:
        return int(_lerp(float(db), self._from_db))


FADER_TAPER = PiecewiseTaper(FADER_RANGE_MAPPING)
METER_TAPER = PiecewiseTaper(METER_RANGE_MAPPING)
FADER_TAPER_SCALE = mixer.TaperedScale(FADER_TAPER)
METER_TAPER_SCALE = mixer.TaperedScale(METER_TAPER)
# MixerService level scales for the panel, by name, besides linear and db.
FADER_SCALES: Mapping[str, mixer.LevelScale] = MappingProxyType(
    {FADER_SCALE_NAME: FADER_TAPER_SCALE}
)


class ControlRole(StrEnum):
    """The action a panel control applies to a MOTU path."""

    LEVEL = "level"
    MUTE = "mute"
    SOLO = "solo"
    MONITOR_OVERRIDE = "monitor_override"


_ROLE_BY_SEGMENT: dict[str, ControlRole] = {
    "send": ControlRole.LEVEL,
    "fader": ControlRole.LEVEL,
    "mute": ControlRole.MUTE,
    "solo": ControlRole.SOLO,
    "override": ControlRole.MONITOR_OVERRIDE,
}


def role_from_path(path: str) -> ControlRole:
    """Infers the control role from the last MOTU path segment. Raises
    ValueError if the segment names no known role."""
    role = _ROLE_BY_SEGMENT.get(path.rsplit("/", 1)[-1])
    if role is None:
        raise ValueError(f"Unknown control role for path {path!r}")
    return role


def kind_from_name(name: str) -> str:
    """Infer feedback kind from the raw target key."""

    if name.startswith("button"):
        return "button"
    if name == "fader":
        return "fader"
    if name == "display":
        return "display"
    if name.startswith("display") and name.removeprefix("display").isdigit():
        return "meter"
    return "unknown"


@dataclass(frozen=True, slots=True)
class LevelBinding:
    """A level binding, with the level a button press toggles to."""

    path: str
    default_level_db: float | None = None


@dataclass(frozen=True, slots=True)
class MuteBinding:
    """A mute binding."""

    path: str


@dataclass(frozen=True, slots=True)
class SoloBinding:
    """A solo binding."""

    path: str


@dataclass(frozen=True, slots=True)
class MonitorOverrideBinding:
    """A monitor override binding, with the override index it selects."""

    path: str
    override_index: int

    @property
    def override_value(self) -> float:
        """OVERRIDE_BASE + index."""
        return OVERRIDE_BASE + float(self.override_index)


type ControlBinding = LevelBinding | MuteBinding | SoloBinding | MonitorOverrideBinding


def _build_control_binding(
    hwcid: str, role: ControlRole, entry: Mapping[str, Any]
) -> ControlBinding:
    """Builds the binding for a resolved role from one raw control map entry."""
    path = entry["path"]
    match role:
        case ControlRole.LEVEL:
            default = entry.get("default_level_db")
            return LevelBinding(path, float(default) if default is not None else None)
        case ControlRole.MUTE:
            return MuteBinding(path)
        case ControlRole.SOLO:
            return SoloBinding(path)
        case ControlRole.MONITOR_OVERRIDE:
            override_index = entry.get("override_index")
            if override_index is None:
                raise ValueError(
                    f"Missing override_index for hwcid {hwcid} (path {path!r})"
                )
            return MonitorOverrideBinding(path, int(override_index))
        case _:
            assert_never(role)


def _control_binding_from_raw(hwcid: str, entry: Mapping[str, Any]) -> ControlBinding:
    """Builds the control binding for one raw control map entry, rejecting keys
    the binding has no field for."""
    if "role" in entry:
        raw_role = entry["role"]
        try:
            role = ControlRole(raw_role)
        except ValueError:
            raise ValueError(
                f"Unknown control role {raw_role!r} for hwcid {hwcid}"
            ) from None
    else:
        role = role_from_path(entry["path"])
    binding = _build_control_binding(hwcid, role, entry)
    unexpected = entry.keys() - {"role"} - {f.name for f in fields(binding)}
    if unexpected:
        raise ValueError(f"Unexpected keys {sorted(unexpected)} for hwcid {hwcid}")
    return binding


@dataclass(frozen=True, slots=True)
class FeedbackTarget:
    """Normalized feedback target. Built once from the raw table."""

    kind: str
    hwcid: int
    mode: dict | None = None
    color: dict | None = None
    value: float | None = None
    text: dict | None = None
    channels: tuple[int, ...] | None = None
    pre_fader: bool = True
    fader_path: str | None = None
    mute_path: str | None = None
    audio_meter: dict | None = None


class _Map[K, V](Mapping[K, V]):
    """Read-only key-to-value mapping. Subclasses only implement from_raw."""

    def __init__(self, entries: Mapping[K, V]) -> None:
        self._entries = dict(entries)

    def __getitem__(self, key: K) -> V:
        return self._entries[key]

    def __iter__(self) -> Iterator[K]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)


class ControlMap(_Map[str, ControlBinding]):
    """Maps hwcid to its control binding (roles resolved once at load)."""

    def __getitem__(self, key: str | int) -> ControlBinding:
        return self._entries[str(key)]

    @classmethod
    def from_raw(cls, raw: Mapping[str, Mapping[str, Any]]) -> ControlMap:
        return cls(
            {
                str(hwcid): _control_binding_from_raw(hwcid, entry)
                for hwcid, entry in raw.items()
            }
        )


class FeedbackMap(_Map[str, tuple[FeedbackTarget, ...]]):
    """Maps MOTU path to a tuple of feedback targets."""

    @classmethod
    def from_raw(cls, raw: Mapping[str, Mapping[str, Any]]) -> FeedbackMap:
        out: dict[str, tuple[FeedbackTarget, ...]] = {}
        for path, targets in raw.items():
            built: list[FeedbackTarget] = []
            for name, cfg in targets.items():
                channels = cfg.get("channels")
                built.append(
                    FeedbackTarget(
                        kind=kind_from_name(name),
                        hwcid=int(cfg["hwcid"]),
                        mode=cfg.get("mode"),
                        color=cfg.get("color"),
                        value=cfg.get("value"),
                        text=cfg.get("text"),
                        channels=tuple(channels) if channels is not None else None,
                        pre_fader=bool(cfg.get("pre_fader", True)),
                        fader_path=cfg.get("fader_path"),
                        mute_path=cfg.get("mute_path"),
                        audio_meter=cfg.get("audio_meter"),
                    )
                )
            out[path] = tuple(built)
        return cls(out)


class _BestEffortMixer:
    """Mixer reads, writes and toggles that log MixerError instead of raising."""

    def __init__(self, service: mixer.MixerService) -> None:
        self._service = service

    def read(self, path: str) -> Any | None:
        """The current value at path, or None (logged) if it can't be read."""
        try:
            return self._service.read(path).value
        except mixer.MixerError as e:
            logger.warning("Unable to read path %s: %s", path, e)
            return None

    async def write(
        self,
        path: str,
        value: object,
        scale: str | None = None,
        *,
        origin: str | None = None,
    ) -> None:
        try:
            await self._service.write(path, value, scale, origin=origin)
        except mixer.MixerError as e:
            log = logger.debug if isinstance(e, mixer.Unavailable) else logger.warning
            log("Unable to set path %s to %s: %s", path, value, e)

    async def toggle(self, path: str, *, origin: str | None = None) -> None:
        try:
            await self._service.toggle(path, origin=origin)
        except mixer.MixerError as e:
            log = logger.debug if isinstance(e, mixer.Unavailable) else logger.warning
            log("Unable to toggle path %s: %s", path, e)


class ControlHandler[B: ControlBinding](Protocol):
    """Applies one panel control value to a binding."""

    async def handle(self, cfg: B, value: str, *, origin: str) -> None: ...


class LevelControlHandler(ControlHandler[LevelBinding]):
    """Sets a level from a fader position, or toggles between the default
    level and unity on a button press."""

    def __init__(self, best_effort_mixer: _BestEffortMixer) -> None:
        self._best_effort_mixer = best_effort_mixer

    def _toggled_level(self, cfg: LevelBinding) -> float | None:
        """Next linear gain: toggles between the default level and unity."""
        current = self._best_effort_mixer.read(cfg.path)
        if current is None:
            return None
        if cfg.default_level_db is None:
            logger.debug("No default level for path %s", cfg.path)
            return 1.0
        # Rounded like the MOTU stores it, so it compares equal after a poll.
        default = round(
            mixer.db_to_gain(min(cfg.default_level_db, MAX_DB)),
            motu.DEVICE_DECIMALS,
        )
        return default if current != default else 1.0

    @override
    async def handle(self, cfg: LevelBinding, value: str, *, origin: str) -> None:
        try:
            position = int(value)
        except ValueError:
            if value != "Down":
                return
            level = self._toggled_level(cfg)
            if level is not None:
                await self._best_effort_mixer.write(
                    cfg.path, level, mixer.LINEAR_SCALE_NAME, origin=origin
                )
            return
        await self._best_effort_mixer.write(
            cfg.path, position, FADER_SCALE_NAME, origin=origin
        )


class MuteControlHandler(ControlHandler[MuteBinding]):
    """Toggles the bound mute path on a button press."""

    def __init__(self, best_effort_mixer: _BestEffortMixer) -> None:
        self._best_effort_mixer = best_effort_mixer

    @override
    async def handle(self, cfg: MuteBinding, value: str, *, origin: str) -> None:
        if value != "Down":
            return
        await self._best_effort_mixer.toggle(cfg.path, origin=origin)


class SoloControlHandler(ControlHandler[SoloBinding]):
    """Solos the bound path on a button press while override is active,
    toggles it otherwise, and turns override off."""

    def __init__(self, best_effort_mixer: _BestEffortMixer) -> None:
        self._best_effort_mixer = best_effort_mixer

    @override
    async def handle(self, cfg: SoloBinding, value: str, *, origin: str) -> None:
        if value != "Down":
            return
        override = self._best_effort_mixer.read(OVERRIDE_PATH)
        if override is not None and override != OVERRIDE_DISABLED:
            await self._best_effort_mixer.write(cfg.path, True, origin=origin)
        else:
            await self._best_effort_mixer.toggle(cfg.path, origin=origin)
        await self._best_effort_mixer.write(
            OVERRIDE_PATH, OVERRIDE_DISABLED, origin=origin
        )


class MonitorOverrideControlHandler(ControlHandler[MonitorOverrideBinding]):
    """Switches the monitor between the bound override value and off on a
    button press."""

    def __init__(self, best_effort_mixer: _BestEffortMixer) -> None:
        self._best_effort_mixer = best_effort_mixer

    @override
    async def handle(
        self, cfg: MonitorOverrideBinding, value: str, *, origin: str
    ) -> None:
        if value != "Down":
            return
        current = self._best_effort_mixer.read(cfg.path)
        if current is None:
            return
        if current == cfg.override_value:
            override_value = OVERRIDE_DISABLED
        else:
            override_value = cfg.override_value
        await self._best_effort_mixer.write(cfg.path, override_value, origin=origin)


class MotuController(ChangeHandler):
    """Panel HWC to MOTU mixer, through the shared MixerService."""

    def __init__(self, control_map: ControlMap, service: mixer.MixerService) -> None:
        self._control_map = control_map
        best_effort_mixer = _BestEffortMixer(service)
        self._control_handlers: dict[type[ControlBinding], ControlHandler[Any]] = {
            LevelBinding: LevelControlHandler(best_effort_mixer),
            MuteBinding: MuteControlHandler(best_effort_mixer),
            SoloBinding: SoloControlHandler(best_effort_mixer),
            MonitorOverrideBinding: MonitorOverrideControlHandler(best_effort_mixer),
        }

    @override
    async def on_change(
        self, data: dict, *, feed: str, origin: str | None = None
    ) -> None:
        if feed != FEED_PANEL_EVENTS:
            logger.debug("MotuController: ignore feed=%s", feed)
            return
        await self.process_hwc(data["hwcid"], data["value"])

    async def process_hwc(self, hwcid: str | int, value: str) -> None:
        """Apply one normalized HWC value ('Down' / 'Up' / fader level)."""
        origin = str(hwcid)
        cfg = self._control_map.get(origin)
        if cfg is None:
            logger.debug("hwcid %s is not mapped", hwcid)
            return
        logger.debug("hwcid %s value=%r binding=%r", hwcid, value, cfg)
        await self._control_handlers[type(cfg)].handle(cfg, value, origin=origin)


class Feedback(Protocol):
    """Builds the panel message for one feedback target."""

    def build(
        self,
        target: FeedbackTarget,
        value: Any,
        *,
        echo: bool = False,
        init: bool = False,
    ) -> dict: ...


class ButtonFeedback(Feedback):
    """Button feedback: the mode and color for the target's on/off state."""

    def __init__(self, panel: raw_panel.RawPanel) -> None:
        self._panel = panel

    @staticmethod
    def _resolve_style(style: dict | None, *, active: bool, init: bool) -> dict | None:
        """Resolve a mode or color dict for the on/off state. A pair is
        (on, off). Returns None when style is empty or static outside init."""
        if not style:
            return None
        resolved = {}
        status_dependent = False
        for key, value in style.items():
            if isinstance(value, (tuple, list)) and len(value) == 2:
                resolved[key] = value[0] if active else value[1]
                status_dependent = True
            else:
                resolved[key] = value
        return resolved if init or status_dependent else None

    @override
    def build(
        self,
        target: FeedbackTarget,
        value: Any,
        *,
        echo: bool = False,
        init: bool = False,
    ) -> dict:
        active = (value == target.value) if target.value is not None else bool(value)
        msg: dict = {}
        mode = self._resolve_style(target.mode, active=active, init=init)
        if mode is not None:
            msg.update(self._panel.hwc_mode(target.hwcid, **mode))
        color = self._resolve_style(target.color, active=active, init=init)
        if color is not None:
            msg.update(self._panel.hwc_color(target.hwcid, **color))
        return msg


class FaderFeedback(Feedback):
    """Fader feedback: static mode and color on init, and the fader position
    unless the change is an echo."""

    def __init__(
        self, panel: raw_panel.RawPanel, fader_scale: mixer.LevelScale
    ) -> None:
        self._panel = panel
        self._fader_scale = fader_scale

    @override
    def build(
        self,
        target: FeedbackTarget,
        value: Any,
        *,
        echo: bool = False,
        init: bool = False,
    ) -> dict:
        msg: dict = {}
        if init:
            if target.mode:
                msg.update(self._panel.hwc_mode(target.hwcid, **target.mode))
            if target.color:
                msg.update(self._panel.hwc_color(target.hwcid, **target.color))
        if not echo:
            position = int(self._fader_scale.from_gain(float(value)))
            msg.update(self._panel.hwc_fader(target.hwcid, position))
        return msg


class DisplayFeedback(Feedback):
    """Display feedback: the value as dB text."""

    def __init__(self, panel: raw_panel.RawPanel) -> None:
        self._panel = panel

    @override
    def build(
        self,
        target: FeedbackTarget,
        value: Any,
        *,
        echo: bool = False,
        init: bool = False,
    ) -> dict:
        txt = target.text or {}
        return self._panel.hwc_text(
            target.hwcid,
            text1=f"{mixer.gain_to_db(value): 5.1f}",
            **txt,
        )


class PanelController(ChangeHandler):
    """MOTU to panel feedback.

    Reads the datastore and meters, and sends feedback to the panel.
    """

    def __init__(
        self,
        feedback_map: FeedbackMap,
        *,
        panel: raw_panel.RawPanel,
        datastore: mixer.Store,
        meters: motu.Meters,
        fader_scale: mixer.LevelScale,
        meter_scale: mixer.LevelScale,
    ) -> None:
        self._feedback_map = feedback_map
        self._panel = panel
        self._ds = datastore
        self._ms = meters
        self._fader_scale = fader_scale
        self._meter_scale = meter_scale
        self._meter_multipliers: dict[int, float] = {}
        # The last bundle built for each meter, by hwcid.
        self._last_meter_bundles: dict[int, tuple[int | None, ...]] = {}
        self._kind_handlers: dict[str, Feedback] = {
            "button": ButtonFeedback(panel),
            "fader": FaderFeedback(panel, fader_scale),
            "display": DisplayFeedback(panel),
        }

    @property
    def _meter_targets(self) -> tuple[FeedbackTarget, ...]:
        return tuple(
            target
            for target in (self._feedback_map.get("mix/level") or ())
            if target.kind == "meter"
        )

    def _update_meter_multiplier_for_path(self, path: str) -> None:
        for target in self._meter_targets:
            if path not in (target.fader_path, target.mute_path):
                continue
            multiplier = self._calculate_meter_multiplier(target)
            if multiplier is not None:
                self._meter_multipliers[target.hwcid] = multiplier

    @override
    async def on_change(
        self, data: dict, *, feed: str, origin: str | None = None
    ) -> None:
        if feed == FEED_DATASTORE:
            await self._process_data_feedback(data, origin=origin)
        elif feed == FEED_METERS:
            await self._process_meters_feedback()
        elif feed == FEED_PANEL_MAP:
            await self._resend_feedback(data["hwcids"])
        else:
            logger.debug("PanelController: ignore feed=%s", feed)

    async def _resend_feedback(self, hwcids: Collection[int]) -> None:
        """Seed the controls with these ids from the current MOTU snapshots, in
        one write."""
        dd = {}
        resend_meters = False
        for path, targets in self._feedback_map.items():
            selected = [target for target in targets if target.hwcid in hwcids]
            if not selected:
                continue
            if any(target.kind == "meter" for target in selected):
                if self._ms.levels is None:
                    logger.warning("Path %s is not available", path)
                else:
                    resend_meters = True
                continue
            v = self._ds.get(path)
            if v is None:
                logger.warning("Path %s is not available", path)
                continue
            dd[path] = v
        logger.debug("Init datastore feedback %s", dd)
        messages = self._data_feedback(dd, init=True, hwcids=hwcids)
        # Forget what the appeared meters were last sent, so that they are sent
        # even if unchanged.
        if resend_meters:
            logger.debug("Init meters feedback %s", self._ms.levels)
            for hwcid in hwcids:
                self._last_meter_bundles.pop(hwcid, None)
            messages += self._meter_feedback(hwcids=hwcids)
        sent_hwcids = {hwcid for message in messages for hwcid in message["HWCIDs"]}
        if sent_hwcids:
            logger.info("Sending the panel feedback for %d controls", len(sent_hwcids))
        await self._send(messages)

    async def _send(self, messages: list[dict]) -> None:
        batched = self._panel.batch_hwc(messages)
        if batched is not None:
            await self._panel.send(batched)

    async def _process_data_feedback(
        self, d: dict, *, origin: str | None = None
    ) -> None:
        await self._send(self._live_feedback(self._data_feedback(d, origin=origin)))

    def _data_feedback(
        self,
        d: dict,
        *,
        origin: str | None = None,
        init: bool = False,
        hwcids: Collection[int] | None = None,
    ) -> list[dict]:
        """The panel messages for a datastore diff, for the controls in hwcids
        or for all of them."""
        messages = []
        for path, value in d.items():
            if path.rsplit("/", 1)[-1] in ("mute", "fader", "send"):
                self._update_meter_multiplier_for_path(path)
            mapping = self._feedback_map.get(path)
            if mapping is None:
                logger.debug("path %s is not mapped", path)
                continue
            for target in mapping:
                if hwcids is not None and target.hwcid not in hwcids:
                    continue
                handler = self._kind_handlers.get(target.kind)
                if handler is None:
                    logger.debug(
                        "Unhandled target kind %s for path %s",
                        target.kind,
                        path,
                    )
                    continue
                echo = origin is not None and str(target.hwcid) == origin
                msg = handler.build(target, value, echo=echo, init=init)
                if msg:
                    messages.append(msg)
        return messages

    def _calculate_meter_multiplier(self, target: FeedbackTarget) -> float | None:
        if target.pre_fader:
            return 1.0
        fader = self._ds.get(target.fader_path)
        muted = self._ds.get(target.mute_path)
        if fader is None or muted is None:
            logger.warning(
                "Meter %d shows pre-fader levels: %s or %s has no value",
                target.hwcid,
                target.fader_path,
                target.mute_path,
            )
            return None
        return float(fader) * float(not muted)

    @staticmethod
    def _get_meter_sample(samples: list | None, index: int | None) -> float | None:
        try:
            return samples[index]
        except KeyError, IndexError, TypeError:
            return None

    def _get_channel_by_slot(self, channels: tuple[int, ...], slot: int) -> int | None:
        """Return the channels[slot], or None if missing."""
        try:
            return channels[slot]
        except IndexError:
            return None

    def _meter_level_to_raw(self, value: int, *, multiplier: float = 1.0) -> int:
        """Convert a meter sample (0 to METER_SCALE) to panel raw."""
        return int(self._meter_scale.from_gain(value * multiplier / motu.METER_SCALE))

    def _get_meter_multiplier(self, target: FeedbackTarget) -> float:
        try:
            return self._meter_multipliers[target.hwcid]
        except KeyError:
            multiplier = self._calculate_meter_multiplier(target)
            if multiplier is None:
                multiplier = 1.0
            self._meter_multipliers[target.hwcid] = multiplier
            return multiplier

    def _bundle_meter_samples(
        self,
        level_samples: list | None,
        peak_samples: list | None,
        channels: tuple[int, ...],
        multiplier: float,
    ) -> tuple[int | None, ...]:
        bundle = []
        for samples in (level_samples, peak_samples):
            for slot in (0, 1):
                channel = self._get_channel_by_slot(channels, slot)
                sample = self._get_meter_sample(samples, channel)
                bundle.append(
                    None
                    if sample is None
                    else self._meter_level_to_raw(sample, multiplier=multiplier)
                )
        return tuple(bundle)

    async def _process_meters_feedback(self) -> None:
        # Silence is still sent, so that the meters drop to empty, but it does
        # not wake the panel.
        if self._meter_targets and not self._ms.idle:
            self._panel.last_activity = time.perf_counter()
            # Awaited before the messages are built, so that they hold the state
            # at the time they are written.
            await self._panel.wakeup()
        await self._send(self._live_feedback(self._meter_feedback()))

    def _live_feedback(self, messages: list[dict]) -> list[dict]:
        """The live messages for the controls the panel has reported available.
        The others are held: the map report re-sends their feedback from the
        current snapshots, in one write with the other controls reported with
        it."""
        reported_available = self._panel.reported_available_hwcids
        return [
            message
            for message in messages
            if reported_available.issuperset(message["HWCIDs"])
        ]

    def _meter_feedback(self, *, hwcids: Collection[int] | None = None) -> list[dict]:
        """The panel messages for the newest meter levels, for the meters in
        hwcids or for all of them."""
        level_samples = self._ms.levels
        if level_samples is None:
            return []
        displays = self._meter_targets
        if not displays:
            logger.warning("path mix/level is not mapped")
            return []
        if hwcids is not None:
            displays = tuple(target for target in displays if target.hwcid in hwcids)

        peak_samples = self._ms.peaks
        messages = []
        for target in displays:
            audio_meter = target.audio_meter
            if audio_meter is None:
                continue
            bundle = self._bundle_meter_samples(
                level_samples,
                peak_samples,
                target.channels or (),
                self._get_meter_multiplier(target),
            )
            if bundle == self._last_meter_bundles.get(target.hwcid):
                continue
            self._last_meter_bundles[target.hwcid] = bundle
            messages.append(
                self._panel.hwc_meter(
                    target.hwcid,
                    data1=bundle[0],
                    data2=bundle[1],
                    peak1=bundle[2],
                    peak2=bundle[3],
                    **audio_meter,
                )
            )
        return messages
