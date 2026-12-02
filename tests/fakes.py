"""Fakes for the MOTU, its HTTP API and the panel, used through the fixtures
in conftest.py."""

import asyncio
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
    """A change and feedback handler that records the changes it receives and
    how often it is asked to re-send feedback. Handlers that share a log show
    the order in which they were called."""

    def __init__(self, name: str = "handler", log: list[str] | None = None) -> None:
        self.name = name
        self.log = [] if log is None else log
        self.changes: list[tuple[dict, str, str | None]] = []
        self.changed = asyncio.Event()
        self.inits = 0

    async def on_change(self, data: dict, *, feed: str, origin=None) -> None:
        self.log.append(self.name)
        self.changes.append((data, feed, origin))
        self.changed.set()

    async def init_feedback(self) -> None:
        self.inits += 1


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
