from __future__ import annotations

import asyncio
import inspect
import json
import logging
import socket
import time
from collections.abc import Callable, Collection

from errors import describe_error
from feeds import FEED_PANEL_EVENTS, FEED_PANEL_MAP, ChangeHandler, ChangeHandlers

logger = logging.getLogger(__name__)

# Seconds without a new map entry before the new ones are reported. The
# panel can draw LEDs dimmed when their state arrives less than about 0.2 s
# after its last reply to a new connection, so this waits past that.
_AVAILABILITY_REPORT_SETTLE_DELAY = 0.3
_CLOSE_TIMEOUT = 2  # seconds to wait for a graceful disconnect

# TCP keepalive: a dead connection is detected in about 19 s
# (_KEEPALIVE_IDLE + _KEEPALIVE_INTERVAL * _KEEPALIVE_COUNT).
_KEEPALIVE_IDLE = 10
_KEEPALIVE_INTERVAL = 3
_KEEPALIVE_COUNT = 3
_USER_TIMEOUT_MS = 10_000  # unacknowledged data closes the connection after this

# HWCExtended Interpretation value for fader position.
_FADER_INTERPRETATION = 5

# Panel messages that can complete the session start (see RawPanel.ready).
_SESSION_START_COMMANDS = frozenset({"_model", "_panelTopology_HWC", "map"})
# Bit 31 of a map value: the control is available but off-screen.
_OFFSCREEN_FLAG = 1 << 31


def available_hwcid(map_value: str) -> int | None:
    """The id that events and feedback use for a map value, or None if the
    control is not available. A panel may map a control to any id, and bit 31
    flags a control that is off-screen, so it is masked off."""
    try:
        hwcid = int(map_value) & ~_OFFSCREEN_FLAG
    except ValueError:
        return None
    return hwcid or None


def normalize_hwc_value(value: str) -> str:
    """Panel protocol: strip optional prefix ('State:Down' → 'Down')."""
    try:
        _prefix, v = value.split(":", 1)
        return v
    except ValueError:
        return value


async def _wait_for_cancellation() -> None:
    """Suspend until the task is cancelled; the supervisor ends panel loops this way."""
    await asyncio.get_running_loop().create_future()


class RawPanel:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        delay: float,
        idle_sleep: float,
        sleep_timeout: int | None,
        sleep_mode: int | None,
        sleep_screen_saver: int | None,
        panel_brightness: tuple[int, int] | None,
        panel_dimmed_gain: int | None,
        connect_timeout: float | None,
        send_timeout: float | None,
        wakeup_min_interval: float,
    ) -> None:
        self.host = str(host)
        self.port = int(port)
        self.connected = False
        self._reader = None
        self._writer = None
        self._sys_stat = None
        self.connect_timeout = connect_timeout
        self.send_timeout = send_timeout
        self.delay = delay
        self.idle_sleep = idle_sleep
        self.sleep_timeout_ms = None if sleep_timeout is None else sleep_timeout * 1000
        self.sleep_mode = sleep_mode
        self.sleep_screen_saver = sleep_screen_saver
        self.info = {
            "model": None,
            "serial": None,
            "version": None,
            "name": None,
            "platform": None,
            "bluePillReady": None,
            "panelType": None,
            "support": None,
            "isSleeping": None,
            "panel_sleep_timeout": None,
            "EnvironmentalHealth": None,
            "DimmedGain": None,
        }
        self._panel_map = {}
        self._panel_topology = {"svgbase": None, "HWC": None}
        self._ready_event = asyncio.Event()
        self._ready_callback: Callable[[], None] | None = None
        # Set once send() or receive() finds the connection lost, until the
        # next connection is made.
        self._lost_event = asyncio.Event()
        self.panel_brightness = panel_brightness
        self.panel_dimmed_gain = panel_dimmed_gain
        self._commands = {
            "SysStat": self._update_sys_stat,
            "_model": self._update_model,
            "_serial": self._update_serial,
            "_version": self._update_version,
            "_name": self._update_name,
            "_platform": self._update_platform,
            "_bluePillReady": self._update_blue_pill_ready,
            "_panelType": self._update_panel_type,
            "_support": self._update_support,
            "_isSleeping": self._update_is_sleeping,
            "_sleepTimer": self._update_panel_sleep_timeout,
            "_panelTopology_svgbase": self._update_panel_topology_svgbase,
            "_panelTopology_HWC": self._update_panel_topology_hwc,
            "EnvironmentalHealth": self._update_environmental_health,
            "DimmedGain": self._update_dimmed_gain,
            "map": self._update_map,
            "HWC": self._hardware_change_schedule,
        }
        self._hw_change_buffer = {}
        self.last_activity = 0.0
        self._last_wakeup = 0.0
        self._wakeup_min_interval = wakeup_min_interval
        self._change_handlers = ChangeHandlers()
        # The ids that became available in the map and are not reported yet, when
        # the last one did, and the task that reports them.
        self._availability_report_hwcids: set[int] = set()
        self._availability_report_last_added_at = 0.0
        self._availability_report_task: asyncio.Task | None = None

    @property
    def ready(self) -> bool:
        """Whether the session start is done on this connection: the panel has
        sent its model, its topology and a map entry for every component in the
        topology. Only a lost connection or a disconnect clears it, so the
        panel's sleep state and later map or topology updates do not."""
        return self._ready_event.is_set()

    @property
    def available_hwcids(self) -> frozenset[int]:
        """The ids that events and feedback use for the controls the panel
        reports as available, from its map."""
        hwcids = (available_hwcid(value) for value in self._panel_map.values())
        return frozenset(hwcid for hwcid in hwcids if hwcid is not None)

    @property
    def reported_available_hwcids(self) -> frozenset[int]:
        """The available ids that the availability report has already sent on
        FEED_PANEL_MAP. Ids still waiting for that report are left out."""
        return self.available_hwcids - self._availability_report_hwcids

    def set_ready_callback(self, callback: Callable[[], None]) -> None:
        """Call callback each time the panel becomes ready."""
        self._ready_callback = callback

    async def wait_ready(self) -> None:
        """Wait until the panel is ready."""
        await self._ready_event.wait()

    async def wait_lost(self) -> None:
        """Wait until send() or receive() finds the connection lost. The
        connection is left open for the caller to close with disconnect()."""
        await self._lost_event.wait()

    def _session_started(self) -> bool:
        topology = self._panel_topology["HWC"]
        if self.info["model"] is None or topology is None:
            return False
        # The id of a component is the key of its map entry.
        hwcids = (component.get("id") for component in topology.get("HWc", []))
        return all(
            str(hwcid) in self._panel_map for hwcid in hwcids if hwcid is not None
        )

    def _refresh_ready(self) -> None:
        """Set the ready event when the session start is done, and clear it
        when the connection is gone. This is the only code that writes it."""
        ready = self.connected and (self.ready or self._session_started())
        if ready == self.ready:
            return
        if ready:
            self._ready_event.set()
            logger.info("Raw Panel %s is ready", self.host)
            if self._ready_callback is not None:
                self._ready_callback()
        else:
            self._ready_event.clear()
            logger.info("Raw Panel %s is not ready", self.host)

    def _update_sys_stat(self, value: str) -> None:
        self._sys_stat = value
        logger.debug("Updated System Stats")

    def _update_model(self, value: str) -> None:
        self.info["model"] = value

    def _update_serial(self, value: str) -> None:
        self.info["serial"] = value

    def _update_version(self, value: str) -> None:
        self.info["version"] = value

    def _update_name(self, value: str) -> None:
        self.info["name"] = value

    def _update_platform(self, value: str) -> None:
        self.info["platform"] = value

    def _update_blue_pill_ready(self, value: str) -> None:
        self.info["bluePillReady"] = value

    def _update_panel_type(self, value: str) -> None:
        self.info["panelType"] = value

    def _update_support(self, value: str) -> None:
        self.info["support"] = value

    def _update_is_sleeping(self, value: str) -> None:
        prev_state = self.info["isSleeping"]
        new_state = bool(int(value))
        if new_state == prev_state:
            return
        if prev_state is not None:
            sleep_state_str = f"{prev_state} -> {new_state}"
        else:
            sleep_state_str = f"{new_state}"
        logger.info("Sleeping: %s", sleep_state_str)
        self.info["isSleeping"] = new_state

    async def _update_panel_sleep_timeout(self, value: str) -> None:
        prev_state = self.info["panel_sleep_timeout"]
        new_state = int(value)
        if new_state == prev_state:
            return
        self.info["panel_sleep_timeout"] = new_state
        # The reply to GetSleepTimeout on connect, or to a set, drives this: send
        # the setting only when the panel reports a different timeout.
        if self.sleep_timeout_ms is None:
            change = (
                f"{prev_state} -> {new_state}"
                if prev_state is not None
                else f"{new_state}"
            )
            logger.info("Panel sleep timeout: %s ms", change)
        elif new_state != self.sleep_timeout_ms:
            logger.info(
                "Panel sleep timeout is %s ms, setting it to %s ms",
                new_state,
                self.sleep_timeout_ms,
            )
            await self.send(self.cmd_set_sleep_timeout(self.sleep_timeout_ms))
        else:
            logger.info("Panel sleep timeout is %s ms, as configured", new_state)

    def _update_environmental_health(self, value: str) -> None:
        self.info["EnvironmentalHealth"] = value

    def _update_dimmed_gain(self, value: str) -> None:
        self.info["DimmedGain"] = value

    def _update_map(self, value: str) -> None:
        k, v = value.split(":")
        hwcid = available_hwcid(v)
        if hwcid is not None and hwcid != available_hwcid(self._panel_map.get(k, "0")):
            self._availability_report_hwcids.add(hwcid)
            self._availability_report_last_added_at = time.perf_counter()
            if self._availability_report_task is None:
                self._availability_report_task = asyncio.create_task(
                    self._availability_report()
                )
        self._panel_map[k] = v

    async def _availability_report(self) -> None:
        """Report the ids that became available in the map as one change, when
        the panel is ready and no more have arrived for
        _AVAILABILITY_REPORT_SETTLE_DELAY. A burst of map entries, such as the
        whole map of a new connection or of a panel that wakes up, is one
        change."""
        try:
            while self._availability_report_hwcids:
                await self._ready_event.wait()
                quiet = time.perf_counter() - self._availability_report_last_added_at
                if quiet < _AVAILABILITY_REPORT_SETTLE_DELAY:
                    await asyncio.sleep(_AVAILABILITY_REPORT_SETTLE_DELAY - quiet)
                    continue
                hwcids = frozenset(self._availability_report_hwcids)
                self._availability_report_hwcids.clear()
                try:
                    await self._change_handlers.on_change(
                        {"hwcids": hwcids}, feed=FEED_PANEL_MAP
                    )
                except Exception:
                    logger.exception("Failed to process map change %s", sorted(hwcids))
        finally:
            if self._availability_report_task is asyncio.current_task():
                self._availability_report_task = None

    def _cancel_availability_report(self) -> None:
        """Drop the ids that are not reported yet."""
        self._availability_report_hwcids.clear()
        task, self._availability_report_task = self._availability_report_task, None
        if task is not None:
            task.cancel()

    def _update_panel_topology_svgbase(self, value: str) -> None:
        self._panel_topology["svgbase"] = value

    def _update_panel_topology_hwc(self, value: str) -> None:
        self._panel_topology["HWC"] = json.loads(value)

    def _hardware_change_schedule(self, hwcid: str, value: str) -> None:
        t = time.perf_counter()
        self.last_activity = t
        change = self._hw_change_buffer.setdefault(hwcid, {"time": t, "value": None})
        change["value"] = value

    async def _hardware_change_process(self, hwcid: str, value: str) -> None:
        await self.wakeup()
        if not self._change_handlers.handles(FEED_PANEL_EVENTS):
            logger.debug("No change handler; ignore hwcid %s", hwcid)
            return
        normalized = normalize_hwc_value(value)
        await self._change_handlers.on_change(
            {"hwcid": str(hwcid), "value": normalized},
            feed=FEED_PANEL_EVENTS,
        )

    def _configure_socket(self, writer: asyncio.StreamWriter) -> None:
        """Keepalive for dead-peer detection;
        TCP_NODELAY for low-latency meters."""
        sock = writer.get_extra_info("socket")
        if sock is None:
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # Linux; ignore if unsupported (e.g. some non-Linux builds)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, _KEEPALIVE_IDLE
                )
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _KEEPALIVE_INTERVAL
                )
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPCNT, _KEEPALIVE_COUNT
                )
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                sock.setsockopt(
                    socket.IPPROTO_TCP,
                    socket.TCP_USER_TIMEOUT,
                    _USER_TIMEOUT_MS,
                )
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            logger.debug("Could not configure panel socket options: %s", e)

    def add_change_handler(
        self, handler: ChangeHandler, *, feeds: Collection[str] | None = None
    ) -> None:
        self._change_handlers.add(handler, feeds=feeds)

    async def connect(self) -> None:
        """Make one connection attempt and initialize the panel. Raises OSError
        (including ConnectionError and TimeoutError) when the attempt fails.

        Only one caller connects and disconnects (supervisors.PanelSupervisor),
        and it closes the previous connection with disconnect() first."""
        logger.debug("Connecting to %s:%s...", self.host, self.port)
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=self.connect_timeout,
        )
        self._configure_socket(self._writer)
        self.connected = True
        self._lost_event.clear()
        logger.info("Connected to %s:%s", self.host, self.port)
        await self.initialize()

    async def initialize(self) -> None:
        # Responses from the panel are handled only after the panel
        # handlers are started
        # TODO: Try await self.receive() for each expected response,
        # may not work with handle_requests() loop.
        await self.send(self.cmd_get_panel_info())
        await self.send(self.cmd_get_panel_map())
        await self.send(self.cmd_get_panel_topology())
        await self.send(self.cmd_get_sleep_timeout())
        if self.sleep_mode is not None:
            await self.send(self.cmd_set_sleep_mode(self.sleep_mode))
        if self.sleep_screen_saver is not None:
            await self.send(self.cmd_set_sleep_screen_saver(self.sleep_screen_saver))
        if self.panel_brightness is not None:
            leds, oleds = self.panel_brightness
            await self.send(self.cmd_set_panel_brightness(leds=leds, oleds=oleds))
        if self.panel_dimmed_gain is not None:
            await self.send(self.cmd_set_dimmed_gain(self.panel_dimmed_gain))
        # Yield for other background tasks
        await asyncio.sleep(0)
        logger.info("Raw Panel %s is initialized", self.host)

    async def disconnect(self) -> None:
        """Close the connection, also one that send() or receive() found lost,
        and forget what the panel reported on it, so the next connection does
        not start with it. Does nothing when no connection is open."""
        if not self.connected and self._writer is None:
            return
        if self._lost_event.is_set():
            logger.info(
                "Cleaning up the lost connection to %s:%s", self.host, self.port
            )
        else:
            logger.info("Closing connection to %s:%s...", self.host, self.port)

        writer = self._writer
        self._reader = None
        self._writer = None
        self.connected = False
        self._refresh_ready()
        self._cancel_availability_report()
        # Changes buffered on this connection are not written after the next one.
        self._hw_change_buffer.clear()

        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=_CLOSE_TIMEOUT)
            except OSError as e:
                logger.warning(
                    "Can't close the connection gracefully (%s); aborting transport",
                    describe_error(e),
                )
                logger.debug("%r", e)
                transport = writer.transport
                if transport is not None:
                    transport.abort()
        logger.info("Connection to %s:%s is closed", self.host, self.port)
        self._purge_panel_state()

    def _purge_panel_state(self) -> None:
        """Forget what the panel reported on the connection that is closed."""
        for key in self.info:
            self.info[key] = None
        self._panel_map.clear()
        self._panel_topology.update(svgbase=None, HWC=None)
        logger.info("Panel info was purged")

    def _connection_lost(
        self, stream: asyncio.StreamReader | asyncio.StreamWriter, reason: str
    ) -> None:
        """Report that send() or receive() found the connection lost on stream:
        wake wait_lost() and mark the panel not connected and not ready at once.
        The connection stays open until disconnect() closes it. Logs one warning
        with reason, such as "EOF", "Connection reset by peer on send" or
        "ConnectionResetError on send". A loss found again, or on a connection
        that disconnect() has already closed, is ignored and not logged."""
        if self._lost_event.is_set() or stream not in (self._reader, self._writer):
            return
        logger.warning(
            "Connection to %s:%s was lost (%s)", self.host, self.port, reason
        )
        self._lost_event.set()
        self.connected = False
        self._refresh_ready()

    async def wakeup(self, *, force: bool = False) -> None:
        """Send wakeup message.

        Throttled by default so high-rate feedback does not spam the panel. A
        wakeup that was not sent does not count towards the throttle.
        """
        now = time.perf_counter()
        if not force and (now - self._last_wakeup) <= self._wakeup_min_interval:
            return
        if await self.send(self.cmd_wakeup()):
            self._last_wakeup = now

    async def handle_request(self, request: str) -> None:
        try:
            key, value = request.split("=", 1)
        except ValueError:
            if not len(request):
                logger.debug("Request is empty line")
                return
            if request == "nack":
                logger.warning("Request is 'nack'")
                return
            logger.warning("Invalid request: %s", request)
            return
        try:
            command, hwcid = key.split("#")
        except ValueError:
            command = key
            params = (value,)
        else:
            params = hwcid, value
        try:
            cmd = self._commands[command]
        except KeyError:
            logger.warning("Unhandled panel message: %s", request)
            return
        # Handle both async and sync methods
        if inspect.iscoroutinefunction(cmd):
            await cmd(*params)
        else:
            cmd(*params)
        if command in _SESSION_START_COMMANDS:
            self._refresh_ready()

    async def process_buffers(self) -> None:
        logger.info("Processing buffered hardware changes...")
        try:
            while True:
                if not self._hw_change_buffer:
                    await asyncio.sleep(self.idle_sleep)
                    continue
                for hwid, v in self._hw_change_buffer.items():
                    t = time.perf_counter()
                    value = v["value"]
                    if t - v["time"] >= self.delay:
                        del self._hw_change_buffer[hwid]
                        try:
                            await self._hardware_change_process(hwid, value)
                        except Exception:
                            logger.exception(
                                "Failed to process hardware change %s=%s", hwid, value
                            )
                    break
                await asyncio.sleep(self.delay)
        finally:
            logger.info("Buffer processing finished")

    async def handle_requests(self) -> None:
        logger.info("Handling requests from the panel...")
        try:
            while True:
                r = await self.receive()
                if r is None:
                    if not self.connected:
                        await _wait_for_cancellation()
                    continue
                try:
                    await self.handle_request(r)
                except Exception:
                    logger.exception("Failed to handle panel message: %s", r)
        finally:
            logger.info("Requests from the panel are not handled anymore")

    @staticmethod
    def batch_hwc(messages: list[dict]) -> dict | list | None:
        """Collapse panel messages into one write.

        Messages with the same body share one HWCIDs list. Different
        bodies are wrapped as [{"States": [...]}]. One unique body is
        sent as-is. Insertion order is kept.
        """
        if not messages:
            return None
        grouped: dict[str, dict] = {}
        for msg in messages:
            body = {k: v for k, v in msg.items() if k != "HWCIDs"}
            key = json.dumps(body, separators=(",", ":"), sort_keys=True)
            existing = grouped.setdefault(key, msg)
            if existing is not msg:
                existing["HWCIDs"].extend(msg["HWCIDs"])
        states = list(grouped.values())
        if len(states) == 1:
            return states[0]
        return [{"States": states}]

    async def send(self, message: dict | list) -> bool:
        """Write a message to the panel and return whether it was written. While
        the panel is not connected, which includes a connection found lost, the
        message is dropped: the feedback is re-sent for the controls that appear
        in the map once it is connected again. A failed write reports the
        connection lost."""
        writer = self._writer
        if not self.connected or writer is None:
            return False

        payload = json.dumps(message, separators=(",", ":"))
        logger.debug("%s", payload)
        try:
            writer.write(f"{payload}\n".encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout=self.send_timeout)
            logger.debug(
                "write_buf=%s closing=%s",
                writer.transport.get_write_buffer_size(),
                writer.is_closing(),
            )
        except OSError as e:
            logger.debug("Message was not delivered: %s", payload)
            logger.debug("%r", e)
            self._connection_lost(writer, f"{describe_error(e)} on send")
            return False
        return True

    async def receive(self) -> str | None:
        """Read one line from the panel. None means there is nothing to handle:
        the panel is not connected, the connection was lost, or the line was too
        long or could not be decoded. A failed read or the end of the stream
        reports the connection lost."""
        reader = self._reader
        if not self.connected or reader is None:
            return None
        try:
            raw_record = await reader.readline()
        except OSError as e:
            logger.debug("%r", e)
            self._connection_lost(reader, f"{describe_error(e)} on receive")
            return None
        except ValueError as e:
            # A line over the stream limit. The connection is still good.
            logger.warning("Dropped a panel line over the stream limit")
            logger.debug("%r", e)
            return None

        # Clean peer close or half-close
        if not raw_record:
            self._connection_lost(reader, "EOF")
            return None

        try:
            record = raw_record.decode().strip()
        except UnicodeDecodeError:
            logger.warning("Undecodable panel data: %r", raw_record)
            return None
        logger.debug("%s", record)
        return record

    # TODO: Refactor message building logic
    def cmd_get_panel_info(self) -> list:
        return [{"Command": {"SendPanelInfo": True}}]

    def cmd_get_panel_map(self) -> list:
        return [{"Command": {"ReportHWCavailability": True}}]

    def cmd_get_panel_topology(self) -> list:
        return [{"Command": {"SendPanelTopology": True}}]

    def cmd_wakeup(self) -> list:
        return [{"Command": {"WakeUp": True}}]

    def cmd_get_sleep_timeout(self) -> list:
        return [{"Command": {"GetSleepTimeout": True}}]

    def cmd_set_sleep_timeout(self, value: int) -> list:
        """Sleep timeout in milliseconds. 0 disables sleep, and {} means 0."""
        payload = {} if not value else {"Value": value}
        return [{"Command": {"SetSleepTimeout": payload}}]

    def cmd_set_sleep_mode(self, value: int) -> list:
        """Sleep mode.

        0 = FireWorks - LEDs animate on the panel
        1 = Buttons Off
        """
        payload = {} if not value else {"Mode": value}
        return [{"Command": {"SetSleepMode": payload}}]

    def cmd_set_sleep_screen_saver(self, value: int) -> list:
        """Screen saver while asleep.

        0 = "Wake Up On Key Press"
        1 = "Sheep And Goats"
        2 = "Save The Oleds"
        3 = Just Dimmed - keeps content, dims the panel
        """
        payload = {} if not value else {"Type": value}
        return [{"Command": {"SetSleepScreenSaver": payload}}]

    def cmd_set_dimmed_gain(self, value: int) -> list:
        """Gain is 0 or 1-64. Full gain is 64, a good dimmed value is 4-16.
        0, sent as {}, resets to the panel defaults (10-16).
        """
        payload = {} if not value else {"Value": value}
        return [{"Command": {"SetDimmedGain": payload}}]

    def cmd_set_panel_brightness(self, *, leds: int, oleds: int) -> list:
        """LED and OLED brightness, range 0-8.

        A missing field is set to 0 by the panel. {} sets both to 0.
        """
        payload = {}
        if leds:
            payload["LEDs"] = leds
        if oleds:
            payload["OLEDs"] = oleds
        return [{"Command": {"PanelBrightness": payload}}]

    def hwc_mode(
        self,
        hwcid: int,
        *,
        state: int | None = None,
        blink_pattern: int | None = None,
        output: bool = False,
    ) -> dict:
        """HWCMode message. A missing state is off."""
        payload = {}
        if state:
            payload["State"] = state
        if blink_pattern:
            payload["BlinkPattern"] = blink_pattern
        if output:
            payload["Output"] = True
        return {"HWCIDs": [hwcid], "HWCMode": payload}

    def hwc_fader(self, hwcid: int, value: int | None) -> dict:
        """Fader position message. A missing value is 0."""
        payload = {"Interpretation": _FADER_INTERPRETATION}
        if value:
            payload["Value"] = value
        return {"HWCIDs": [hwcid], "HWCExtended": payload}

    def hwc_color(
        self,
        hwcid: int,
        *,
        index: int | None = None,
        red: dict | None = None,
        green: dict | None = None,
        blue: dict | None = None,
    ) -> dict:
        payload = {}
        rgb = {}
        if red:
            rgb["Red"] = red
        if green:
            rgb["Green"] = green
        if blue:
            rgb["Blue"] = blue
        if rgb:
            payload["ColorRGB"] = rgb
        elif index:
            payload["ColorIndex"] = {"Index": index}
        return {"HWCIDs": [hwcid], "HWCColor": payload}

    def hwc_text(
        self,
        hwcid: int,
        *,
        value1: int | None = None,
        value2: int | None = None,
        title: str | None = None,
        solid_header: bool | None = None,
        text1: str | None = None,
        text2: str | None = None,
        formatting: int | None = None,  # Formatting for value1/value2
        state_icon: int | None = None,
        modifier_icon: int | None = None,
        pair_mode: int | None = None,
        inverted: bool | None = None,
        # TODO: Add scale-related properties (type/range/limit)
        # TODO: Add text_scroll properties if panel supports it (RawPanelSupport)
        # TODO: Add text_styling properties (font/padding, etc.)
    ) -> dict:
        payload = {}
        if value1:
            payload["IntegerValue"] = value1
        if value2:
            payload["IntegerValue2"] = value2
        if title:
            payload["Title"] = title
        if solid_header:
            payload["SolidHeaderBar"] = True
        if text1:
            payload["TextLine1"] = text1
        if text2:
            payload["TextLine2"] = text2
        if formatting:
            payload["Formatting"] = formatting
        if state_icon:
            payload["StateIcon"] = state_icon
        if modifier_icon:
            payload["ModifierIcon"] = modifier_icon
        if pair_mode:
            payload["PairMode"] = pair_mode
        if inverted:
            payload["Inverted"] = True
        return {"HWCIDs": [hwcid], "HWCText": payload}

    def hwc_meter(
        self,
        hwcid: int,
        *,
        meter_type: int | None = None,
        mono: bool | None = None,
        title: str | None = None,
        w: int = 176,  # TODO: Grab from the panel topology
        h: int = 32,  # TODO: Grab from the panel topology
        data1: int | None = None,
        peak1: int | None = None,
        data2: int | None = None,
        peak2: int | None = None,
    ) -> dict:
        """Audiometer message. A missing Data or Peak field is 0."""
        payload = {}
        if meter_type:
            payload["MeterType"] = meter_type
        if mono:
            payload["Mono"] = True
        if title:
            payload["Title"] = title
        if data1:
            payload["Data1"] = data1
        if peak1:
            payload["Peak1"] = peak1
        if data2:
            payload["Data2"] = data2
        if peak2:
            payload["Peak2"] = peak2
        if payload:
            payload["W"] = w
            payload["H"] = h
        return {"HWCIDs": [hwcid], "Processors": {"Audiometer": payload}}
