"""Fakes for the MOTU, its HTTP API and the panel, used through the fixtures
in conftest.py."""

import asyncio
from dataclasses import dataclass
from typing import Any

import motu
import raw_panel

ACCEPTED = motu._HttpResult(204, "No Content")
_WAIT_TIMEOUT = 1  # seconds a fake waits for the code under test


class FakeStore:
    """An in-memory mixer.Store that records writes.

    With reject set, writes fail like a MOTU that does not accept them.
    """

    def __init__(self, data: dict) -> None:
        self.data = data
        self.writes: list[tuple[str, Any]] = []
        self.origins: list[str | None] = []
        self.reject = False

    def get(self, path: str) -> Any | None:
        return self.data.get(path)

    async def set(self, path: str, value: Any, *, origin: str | None = None) -> Any:
        self.writes.append((path, value))
        self.origins.append(origin)
        if self.reject:
            return None
        self.data[path] = value
        return value


class FakeHTTP:
    """A motu.HTTPClient that records requests.

    Returns the queued responses in order, then accepts every request.
    """

    def __init__(self) -> None:
        self.responses: list[motu._HttpResult | None] = []
        self.requests: list[dict] = []

    async def request(self, url: str, **kwargs) -> motu._HttpResult | None:
        self.requests.append({"url": url, **kwargs})
        return self.responses.pop(0) if self.responses else ACCEPTED


class RecordingHandler:
    """A change handler that records the changes it receives. Handlers that
    share a log show the order in which they were called."""

    def __init__(self, name: str = "handler", log: list[str] | None = None) -> None:
        self.name = name
        self.log = [] if log is None else log
        self.changes: list[tuple[dict, str, str | None]] = []
        self.changed = asyncio.Event()

    async def on_change(self, data: dict, *, feed: str, origin=None) -> None:
        self.log.append(self.name)
        self.changes.append((data, feed, origin))
        self.changed.set()


class RecordingPanel(raw_panel.RawPanel):
    """A RawPanel for unit tests: it records what it would send in sent and
    never connects. To test the real connection, use a RawPanel with a
    PanelServer (the panel_client and panel_server fixtures)."""

    def __init__(self, **settings) -> None:
        super().__init__(**settings)
        self.sent: list = []

    async def send(self, message) -> None:
        self.sent.append(message)


class PanelServer:
    """The device side of the panel connection: a local TCP server standing in
    for the panel, which is a TCP server too. A real RawPanel connects to it as
    the client.

    Records the lines a client sends. Lines in script are answered with the
    listed replies as soon as they arrive. send() writes a line to the current
    client and hang_up() closes its connection.
    """

    def __init__(self) -> None:
        self.received: list[str] = []
        self.script: dict[str, list[str]] = {}
        self.clients = 0
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._line = asyncio.Event()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.hang_up()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.clients += 1
        self._writer = writer
        try:
            while raw := await reader.readline():
                line = raw.decode().strip()
                self.received.append(line)
                for reply in self.script.get(line, ()):
                    self.send(reply)
                self._line.set()
        finally:
            writer.close()

    def send(self, line: str) -> None:
        assert self._writer is not None, "no client is connected"
        self._writer.write(f"{line}\r\n".encode())

    def hang_up(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    async def wait_for_lines(self, count: int) -> None:
        """Wait until the client has sent count lines in total."""
        async with asyncio.timeout(_WAIT_TIMEOUT):
            while len(self.received) < count:
                self._line.clear()
                await self._line.wait()


class FailingDrain:
    """A StreamWriter.drain() for a connection that is lost while a message is
    written: it raises ConnectionResetError once release is set, which it is
    from the start unless released is False. Each call first waits one turn of
    the event loop, so sends that start together all reach it."""

    def __init__(self, *, released: bool = True) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        if released:
            self.release.set()

    async def __call__(self) -> None:
        self.started.set()
        await asyncio.sleep(0)
        await self.release.wait()
        raise ConnectionResetError("lost")


@dataclass(frozen=True)
class PanelAttempt:
    """What one connect() of a FakeSupervisedPanel does.

    The connection is made unless connects is False. If connect_error is set,
    connect() raises it afterwards. Once the loops run, the panel becomes ready
    if ready is set, and loses the connection if lost is set. ending_loop names
    the loop that ends instead of running until it is cancelled: it raises
    loop_error, or returns when loop_error is None.
    """

    connects: bool = True
    connect_error: Exception | None = None
    ready: bool = False
    lost: bool = False
    ending_loop: str | None = None
    loop_error: Exception | None = None


class FakeSupervisedPanel:
    """A supervisors.SupervisedPanel that plays a script of PanelAttempts,
    one per connect(). Once the script is used up, connect() waits until it is
    cancelled.

    Counts the connect() and disconnect() calls in connect_calls and
    disconnect_calls, and records the loops that were cancelled.
    """

    def __init__(self, *script: PanelAttempt) -> None:
        self.host = "panel.invalid"
        self.port = 9923
        self.connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.cancelled_loops: set[str] = set()
        self._script = list(script)
        self._attempt: PanelAttempt | None = None
        self._ready = asyncio.Event()
        self._lost = asyncio.Event()
        self._script_used_up = asyncio.Event()

    async def connect(self) -> None:
        self.connect_calls += 1
        if not self._script:
            self._script_used_up.set()
            await asyncio.Event().wait()
        self._attempt = self._script.pop(0)
        if self._attempt.connects:
            self.connected = True
            self._lost.clear()
        if self._attempt.connect_error is not None:
            raise self._attempt.connect_error

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self._mark_not_connected()

    def _mark_not_connected(self) -> None:
        self.connected = False
        self._ready.clear()

    async def wait_ready(self) -> None:
        await self._ready.wait()

    async def wait_lost(self) -> None:
        await self._lost.wait()

    async def handle_requests(self) -> None:
        await self._run_loop("handle_requests")

    async def process_buffers(self) -> None:
        await self._run_loop("process_buffers")

    async def _run_loop(self, name: str) -> None:
        attempt = self._attempt
        assert attempt is not None, "the loops run only after connect()"
        try:
            if name == "handle_requests":
                # The session start and the loss arrive in later turns, as
                # they do from a real connection.
                await asyncio.sleep(0)
                if attempt.ready:
                    self._ready.set()
                await asyncio.sleep(0)
                if attempt.lost:
                    self._mark_not_connected()
                    self._lost.set()
            if attempt.ending_loop == name:
                if attempt.loop_error is not None:
                    raise attempt.loop_error
                return
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled_loops.add(name)
            raise

    async def wait_until_script_used_up(self) -> None:
        """Wait until every attempt in the script has been made."""
        async with asyncio.timeout(_WAIT_TIMEOUT):
            await self._script_used_up.wait()
