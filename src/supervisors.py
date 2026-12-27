"""The panel and MOTU supervisors."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

from errors import describe_error
from motu import MotuRequestError

# Seconds a MotuSupervisor waits before it starts a failed poll again.
MOTU_POLL_RETRY_INTERVAL = 5.0
# Failed MOTU requests of an outage that are retried at once, before the
# endpoint is told about the outage.
MOTU_POLL_IMMEDIATE_RETRIES = 1

logger = logging.getLogger(__name__)


class OutageLog:
    """Logs an outage of one thing the bridge depends on without flooding the
    log: a failed attempt as a warning when its reason differs from the
    previous attempt's, with the traceback of its error when one is given, a
    repeat of that reason at debug with the failed attempts so far, and the end
    of the outage as one info line."""

    def __init__(self, subject: str) -> None:
        """subject names what fails, as the start of a sentence."""
        self.subject = subject
        self._failed_attempts = 0
        self._last_reason: str | None = None

    def failed(
        self, reason: str, retry_in: float, error: BaseException | None = None
    ) -> None:
        """Log a failed attempt that is retried in retry_in seconds. A warning
        for a new reason includes the traceback of error when it is given."""
        self._failed_attempts += 1
        if reason != self._last_reason:
            logger.warning(
                "%s failed (%s); retrying...",
                self.subject,
                reason,
                exc_info=error,
            )
        else:
            logger.debug(
                "%s failed again (%s); retrying in %s s (failed attempts: %s)",
                self.subject,
                reason,
                retry_in,
                self._failed_attempts,
            )
        self._last_reason = reason

    def recovered(self) -> None:
        """End the outage, if there is one, with one info line."""
        if self._failed_attempts:
            logger.info(
                "%s recovered (failed attempts: %s)",
                self.subject,
                self._failed_attempts,
            )
            self._failed_attempts = 0
            self._last_reason = None


class _AttemptFailed(Exception):
    """An attempt that ended without an exception of its own. reason says why,
    like the reason of a MotuRequestError."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SupervisedPanel(Protocol):
    """The panel that a PanelSupervisor keeps connected (raw_panel.RawPanel)."""

    connected: bool

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    def set_ready_callback(self, callback: Callable[[], None]) -> None: ...

    async def wait_lost(self) -> None: ...

    async def handle_requests(self) -> None: ...

    async def process_buffers(self) -> None: ...


class PanelSupervisor:
    """Connects the panel, runs its loops while it is connected, and connects it
    again after the connection is lost, until run() is canceled. It is the
    only caller of the panel's connect() and disconnect(), and it closes every
    connection, also a lost one or one cut short by cancellation, before it
    connects again or ends.

    A failed attempt is retried after min_retry_interval, and the wait doubles
    with each further failure up to max_retry_interval. It starts over when a
    connection that had become ready is lost, and that connection is retried at
    once. A connection that is lost before it is ready, or that ends because a
    panel loop ended unexpectedly, counts as a failed attempt, so a panel that
    accepts the connection and closes it at once keeps backing off.

    A run of failed attempts is one outage, logged by an OutageLog: it ends
    when a connection becomes ready.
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
        self._outage = OutageLog("Panel session")
        # Whether the panel became ready on the connection _serve() runs.
        self._became_ready = False
        panel.set_ready_callback(self._on_panel_ready)

    async def run(self) -> None:
        """Keep the panel connected until canceled."""
        retry_interval = self._min_retry_interval
        while True:
            error = None
            try:
                await self._connect()
                await self._serve()
            except OSError as e:  # includes ConnectionError and TimeoutError
                logger.debug("%r", e)
                reason = describe_error(e)
            except _AttemptFailed as e:
                reason = e.reason
            except Exception as e:
                error = e
                reason = f"unexpected {type(e).__name__}"
            else:
                reason = None
            finally:
                await self._panel.disconnect()
            if reason is None:
                retry_interval = self._min_retry_interval
                continue
            self._outage.failed(reason, retry_interval, error)
            await asyncio.sleep(retry_interval)
            retry_interval = min(retry_interval * 2, self._max_retry_interval)

    async def _connect(self) -> None:
        """Make one connection attempt. Raises OSError when it fails, and
        _AttemptFailed when the panel is not connected after it."""
        await self._panel.connect()
        if not self._panel.connected:
            raise _AttemptFailed("not connected")

    async def _serve(self) -> None:
        """Run the panel loops until the connection is lost or a loop ends.
        Returns when the panel became ready on this connection and the
        connection was then lost, and raises _AttemptFailed otherwise."""
        self._became_ready = False
        lost = asyncio.create_task(self._panel.wait_lost())
        loops = [
            asyncio.create_task(self._panel.handle_requests(), name="panel requests"),
            asyncio.create_task(self._panel.process_buffers(), name="panel buffers"),
        ]
        tasks = [lost, *loops]
        try:
            await asyncio.wait([lost, *loops], return_when=asyncio.FIRST_COMPLETED)
            lost_when_ready = self._became_ready and lost.done()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        ended_loops = [loop for loop in loops if not loop.cancelled()]
        for loop in ended_loops:
            logger.error(
                "Panel loop %s ended unexpectedly",
                loop.get_name(),
                exc_info=loop.exception(),
            )
        if not lost_when_ready:
            raise _AttemptFailed(
                "panel loop ended" if ended_loops else "lost before ready"
            )

    def _on_panel_ready(self) -> None:
        """End the outage when the panel becomes ready."""
        self._became_ready = True
        self._outage.recovered()


class SupervisedEndpoint(Protocol):
    """A MOTU endpoint that a MotuSupervisor keeps polled (motu.DataStore and
    motu.Meters)."""

    base_path: str

    async def refresh(self) -> dict | None: ...

    async def notify(self, changes: dict) -> None: ...

    async def poll(self) -> None: ...

    async def handle_outage(self) -> None: ...


class _EndpointPoller:
    """Keeps one MOTU endpoint refreshed and polled, and retries a failed
    attempt after MOTU_POLL_RETRY_INTERVAL. A run of failed attempts is one
    outage, logged by an OutageLog: it ends when a refresh succeeds.

    The first MOTU_POLL_IMMEDIATE_RETRIES failed requests of an outage are
    retried at once, in case the MOTU only dropped the connection. Any other
    failed attempt waits MOTU_POLL_RETRY_INTERVAL, and the first one of an
    outage that does tells the endpoint with handle_outage(), once per
    outage."""

    def __init__(
        self,
        endpoint: SupervisedEndpoint,
        *,
        starts_after: asyncio.Event | None = None,
    ) -> None:
        """starts_after, when given, is waited for before the first attempt."""
        self.name = f"MOTU {endpoint.base_path} poll"
        # Set by the first successful refresh.
        self.synced = asyncio.Event()
        self._endpoint = endpoint
        self._starts_after = starts_after
        self._outage = OutageLog(self.name)
        # The failed requests since the last successful refresh.
        self._request_failures = 0
        # Whether the endpoint was told about the current outage.
        self._outage_handled = False

    async def run(self) -> None:
        """Attempt, and attempt again after a failure, until canceled. A
        failure that is not a failed request is a bug, which is retried after
        MOTU_POLL_RETRY_INTERVAL, so it does not flood the log."""
        if self._starts_after is not None:
            await self._starts_after.wait()
        while True:
            error = None
            retry_in = MOTU_POLL_RETRY_INTERVAL
            try:
                await self._attempt()
            except MotuRequestError as e:
                reason = e.reason
                self._request_failures += 1
                if self._request_failures <= MOTU_POLL_IMMEDIATE_RETRIES:
                    retry_in = 0
            except _AttemptFailed as e:
                reason = e.reason
            except Exception as e:
                error = e
                reason = f"unexpected {type(e).__name__}"
            self._outage.failed(reason, retry_in, error)
            if retry_in and not self._outage_handled:
                self._outage_handled = True
                await self._handle_outage()
            await asyncio.sleep(retry_in)

    async def _handle_outage(self) -> None:
        """Tell the endpoint about the outage. An error is logged and goes no
        further, since it would end run()."""
        try:
            await self._endpoint.handle_outage()
        except Exception:
            logger.exception("Handling the %s outage failed", self.name)

    async def _attempt(self) -> None:
        """Refresh the endpoint, then poll it until the poll ends. Raises
        MotuRequestError when a request fails, which is expected when the MOTU
        is unreachable, and _AttemptFailed when the poll returns, which is a
        bug that is logged here.

        Once the endpoint is synced, the changes of the refresh are passed to
        the change handlers."""
        changes = await self._endpoint.refresh()
        if self.synced.is_set() and changes:
            await self._endpoint.notify(changes)
        self.synced.set()
        self._outage.recovered()
        self._request_failures = 0
        self._outage_handled = False
        await self._endpoint.poll()
        logger.error("Polling MOTU %s ended unexpectedly", self._endpoint.base_path)
        raise _AttemptFailed("poll ended unexpectedly")


class MotuSupervisor:
    """Syncs the MOTU datastore and meters, keeps them polled, and starts
    again after a poll ends, until run() is canceled. Each endpoint has its own
    poller, so a failure in one never stops the other. The meters poller starts
    only after the datastore poller has synced, because the post-fader meter
    scaling reads the fader and mute values from the datastore.

    Each attempt refreshes the endpoint, then polls it. An endpoint is synced
    by its first successful refresh; wait_synced() waits for both.
    """

    def __init__(
        self, datastore: SupervisedEndpoint, meters: SupervisedEndpoint
    ) -> None:
        datastore_poller = _EndpointPoller(datastore)
        meters_poller = _EndpointPoller(meters, starts_after=datastore_poller.synced)
        self._pollers = [datastore_poller, meters_poller]

    async def run(self) -> None:
        """Keep both endpoints polled until canceled."""
        async with asyncio.TaskGroup() as group:
            for poller in self._pollers:
                group.create_task(poller.run(), name=poller.name)

    async def wait_synced(self) -> None:
        """Wait until both endpoints are synced."""
        await asyncio.gather(*(poller.synced.wait() for poller in self._pollers))
