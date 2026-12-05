"""The panel supervisor."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

logger = logging.getLogger(__name__)


class SupervisedPanel(Protocol):
    """The panel that a PanelSupervisor keeps connected (raw_panel.RawPanel)."""

    host: str
    port: int
    connected: bool

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def wait_ready(self) -> None: ...

    async def wait_lost(self) -> None: ...

    async def handle_requests(self) -> None: ...

    async def process_buffers(self) -> None: ...


class PanelSupervisor:
    """Connects the panel, runs its loops while it is connected, and connects it
    again after the connection is lost, until run() is cancelled. It is the
    only caller of the panel's connect() and disconnect(), and it closes every
    connection, also a lost one or one cut short by cancellation, before it
    connects again or ends.

    A failed attempt is retried after min_retry_interval, and the wait doubles
    with each further failure up to max_retry_interval. It starts over when a
    connection that had become ready is lost, and that connection is retried at
    once. A connection that is lost before it is ready, or that ends because a
    panel loop ended unexpectedly, counts as a failed attempt, so a panel that
    accepts the connection and closes it at once keeps backing off.
    """

    def __init__(
        self,
        panel: SupervisedPanel,
        *,
        min_retry_interval: float,
        max_retry_interval: float,
    ) -> None:
        self._panel = panel
        self._min_retry_interval = min_retry_interval
        self._max_retry_interval = max_retry_interval

    async def run(self) -> None:
        """Keep the panel connected until cancelled."""
        retry_interval = self._min_retry_interval
        while True:
            try:
                lost_when_ready = await self._connect() and await self._serve()
            finally:
                await self._panel.disconnect()
            if lost_when_ready:
                retry_interval = self._min_retry_interval
                continue
            logger.info("Next connection attempt in %s s", retry_interval)
            await asyncio.sleep(retry_interval)
            retry_interval = min(retry_interval * 2, self._max_retry_interval)

    async def _connect(self) -> bool:
        """Make one connection attempt. Returns whether the panel is connected
        after it; an attempt that raised counts as failed."""
        try:
            await self._panel.connect()
        except OSError as e:  # includes ConnectionError and TimeoutError
            logger.warning(
                "Connecting to %s:%s failed (%s)",
                self._panel.host,
                self._panel.port,
                type(e).__name__,
            )
            logger.debug("%r", e)
            return False
        except Exception:
            logger.exception(
                "Connecting to %s:%s failed unexpectedly",
                self._panel.host,
                self._panel.port,
            )
            return False
        return self._panel.connected

    async def _serve(self) -> bool:
        """Run the panel loops until the connection is lost or a loop ends.
        Returns whether the panel became ready on this connection and the
        connection was then lost, not a loop that ended."""
        # The watchers start first, so they see the panel become ready even if
        # the connection is lost in the same turn of the event loop.
        ready = asyncio.create_task(self._panel.wait_ready())
        lost = asyncio.create_task(self._panel.wait_lost())
        loops = [
            asyncio.create_task(self._panel.handle_requests(), name="panel requests"),
            asyncio.create_task(self._panel.process_buffers(), name="panel buffers"),
        ]
        tasks = [ready, lost, *loops]
        try:
            await asyncio.wait([lost, *loops], return_when=asyncio.FIRST_COMPLETED)
            lost_when_ready = ready.done() and lost.done()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for loop in loops:
            if not loop.cancelled():
                logger.error(
                    "Panel loop %s ended unexpectedly",
                    loop.get_name(),
                    exc_info=loop.exception(),
                )
        return lost_when_ready
