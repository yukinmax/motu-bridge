"""Fakes for the MOTU, its HTTP API and the panel, used through the fixtures
in conftest.py."""

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

import motu
import raw_panel
from helpers import WAIT_TIMEOUT, wait_forever

ACCEPTED = motu._HttpResult(204, "No Content")
OK_STATUSES = (200, 204, 304)


class FakeStore:
    """An in-memory mixer.Store that records writes.

    With reject set, writes fail like a MOTU that does not answer them. With
    unreachable set, writes are skipped as during an outage.
    """

    def __init__(self, data: dict) -> None:
        self.data = data
        self.writes: list[tuple[str, Any]] = []
        self.origins: list[str | None] = []
        self.reject = False
        self.unreachable = False

    def get(self, path: str) -> Any | None:
        return self.data.get(path)

    async def set(self, path: str, value: Any, *, origin: str | None = None) -> Any:
        if self.unreachable:
            raise motu.MotuUnreachableError("MOTU is unreachable")
        self.writes.append((path, value))
        self.origins.append(origin)
        if self.reject:
            raise motu.MotuRequestError("down")
        self.data[path] = value
        return value


class FakeHTTP:
    """A motu.HTTPClient that records requests.

    Returns the queued responses in order, then accepts every request. A queued
    MotuRequestError is raised instead, as a request that failed.
    """

    def __init__(self) -> None:
        self.responses: list[motu._HttpResult | motu.MotuRequestError] = []
        self.requests: list[dict] = []

    async def request(self, url: str, **kwargs) -> motu._HttpResult:
        self.requests.append({"url": url, **kwargs})
        response = self.responses.pop(0) if self.responses else ACCEPTED
        if isinstance(response, motu.MotuRequestError):
            raise response
        return response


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

    async def send(self, message) -> bool:
        self.sent.append(message)
        return True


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
        async with asyncio.timeout(WAIT_TIMEOUT):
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
        self.connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.cancelled_loops: set[str] = set()
        self._script = list(script)
        self._attempt: PanelAttempt | None = None
        self._ready = asyncio.Event()
        self._ready_callback: Callable[[], None] | None = None
        self._lost = asyncio.Event()
        self._script_used_up = asyncio.Event()

    async def connect(self) -> None:
        self.connect_calls += 1
        if not self._script:
            self._script_used_up.set()
            await wait_forever()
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

    def set_ready_callback(self, callback: Callable[[], None]) -> None:
        self._ready_callback = callback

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
                    if self._ready_callback is not None:
                        self._ready_callback()
                await asyncio.sleep(0)
                if attempt.lost:
                    self._mark_not_connected()
                    self._lost.set()
            if attempt.ending_loop == name:
                if attempt.loop_error is not None:
                    raise attempt.loop_error
                return
            await wait_forever()
        except asyncio.CancelledError:
            self.cancelled_loops.add(name)
            raise

    async def wait_until_script_used_up(self) -> None:
        """Wait until every attempt in the script has been made."""
        async with asyncio.timeout(WAIT_TIMEOUT):
            await self._script_used_up.wait()


@dataclass(frozen=True)
class EndpointCall:
    """What one refresh() or poll() of a FakeSupervisedEndpoint does: it raises
    error, or returns when error is None."""

    error: Exception | None = None


class FakeSupervisedEndpoint:
    """A supervisors.SupervisedEndpoint that plays a script of EndpointCalls,
    one per refresh() or poll(). Once the script is used up, the call waits
    until it is canceled.

    Records each call in calls, as "refresh", "poll" or "handle_outage", and
    the calls that were canceled in canceled_calls. handle_outage() is not
    scripted: it raises outage_error when one is given. notify() records the
    changes it is given in notified.
    """

    def __init__(
        self,
        base_path: str,
        *script: EndpointCall,
        outage_error: Exception | None = None,
    ) -> None:
        self.base_path = base_path
        self._outage_error = outage_error
        self.calls: list[str] = []
        self.canceled_calls: list[str] = []
        self.notified: list[dict] = []
        self._script = list(script)
        self._script_used_up = asyncio.Event()

    async def refresh(self) -> dict | None:
        self.calls.append("refresh")
        await self._run_next_call("refresh")
        return None

    async def notify(self, changes: dict) -> None:
        self.notified.append(changes)

    async def poll(self) -> None:
        self.calls.append("poll")
        await self._run_next_call("poll")

    async def handle_outage(self) -> None:
        self.calls.append("handle_outage")
        if self._outage_error is not None:
            raise self._outage_error

    async def _run_next_call(self, name: str) -> None:
        """Run the next scripted call, or wait until canceled when the script is
        used up. name is the call recorded in canceled_calls."""
        try:
            if not self._script:
                self._script_used_up.set()
                await wait_forever()
            call = self._script.pop(0)
            if call.error is not None:
                raise call.error
        except asyncio.CancelledError:
            self.canceled_calls.append(name)
            raise

    async def wait_until_script_used_up(self) -> None:
        """Wait until every call in the script has been made."""
        async with asyncio.timeout(WAIT_TIMEOUT):
            await self._script_used_up.wait()


class FakeMotuServer:
    """A local HTTP server standing in for the MOTU, with its ETag long-poll
    and write behavior.

    GET /datastore and GET /meters return the stored data with an ETag. When
    the request's If-None-Match matches the current ETag, the response waits
    until the data changes or long_poll_timeout passes, then answers 304.
    PATCH /datastore with a json={path: value} body stores the values, bumps
    the ETag and answers 204. Writes made by a client are visible to every
    other client's long poll, as on the MOTU.

    statuses, when not empty, replaces only the status code of the next
    request's answer, to script failures; the body and ETag are those of the
    normal answer. before_response, when set, is awaited at the start of every
    request. etags_sent records the If-None-Match header of every request.
    """

    def __init__(self, *, long_poll_timeout: float = 1.0) -> None:
        self.long_poll_timeout = long_poll_timeout
        self.datastore: dict[str, Any] = {}
        self.meters: dict[str, Any] = {}
        self.statuses: list[int] = []
        self.before_response: Callable[[], Awaitable[None]] | None = None
        self.etags_sent: list[str | None] = []
        self.requests: list[tuple[str, str]] = []
        self._etag = 0
        self._changed = asyncio.Condition()
        self._server: TestServer | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/datastore", self._get_datastore)
        app.router.add_patch("/datastore", self._patch_datastore)
        app.router.add_get("/meters", self._get_meters)
        self._server = TestServer(app)
        await self._server.start_server()

    async def stop(self) -> None:
        async with self._changed:
            self._changed.notify_all()
        if self._server is not None:
            await self._server.close()

    @property
    def etag(self) -> str:
        return str(self._etag)

    @property
    def host(self) -> str:
        assert self._server is not None
        return self._server.host

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.port

    async def change(self, store: str, changes: dict[str, Any]) -> None:
        """Change values of store ("datastore" or "meters") from outside, as a
        front-panel turn does."""
        async with self._changed:
            getattr(self, store).update(changes)
            self._etag += 1
            self._changed.notify_all()

    async def _scripted_response(self, request: web.Request) -> web.Response | None:
        self.requests.append((request.method, request.path))
        self.etags_sent.append(request.headers.get("If-None-Match"))
        if self.before_response is not None:
            await self.before_response()
        if self.statuses and self.statuses[0] not in OK_STATUSES:
            return web.Response(
                status=self.statuses.pop(0), headers=self._etag_headers()
            )
        return None

    def _with_scripted_status(self, response: web.Response) -> web.Response:
        """Replace the status of a normal answer with the next scripted one."""
        if self.statuses:
            response.set_status(self.statuses.pop(0))
        return response

    def _etag_headers(self) -> dict[str, str]:
        return {"ETag": self.etag}

    async def _long_poll(
        self, request: web.Request, data: dict[str, Any]
    ) -> web.Response:
        scripted = await self._scripted_response(request)
        if scripted is not None:
            return scripted
        sent_etag = request.headers.get("If-None-Match")
        async with self._changed:
            if sent_etag == self.etag:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), self.long_poll_timeout)
            if sent_etag == self.etag:
                response = web.Response(status=304, headers=self._etag_headers())
            else:
                response = web.json_response(dict(data), headers=self._etag_headers())
        return self._with_scripted_status(response)

    async def _get_datastore(self, request: web.Request) -> web.Response:
        return await self._long_poll(request, self.datastore)

    async def _get_meters(self, request: web.Request) -> web.Response:
        return await self._long_poll(request, self.meters)

    async def _patch_datastore(self, request: web.Request) -> web.Response:
        scripted = await self._scripted_response(request)
        if scripted is not None:
            return scripted
        body = await request.text()
        changes = json.loads(body.removeprefix("json="))
        async with self._changed:
            self.datastore.update(changes)
            self._etag += 1
            self._changed.notify_all()
        return self._with_scripted_status(
            web.Response(status=204, headers=self._etag_headers())
        )
