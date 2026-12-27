"""OutageLog: logging an outage once.
PanelSupervisor: connecting the panel, backing off and reconnecting.
MotuSupervisor: syncing and polling the MOTU, retrying and polling again."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

import supervisors
from fakes import (
    EndpointCall,
    FailingDrain,
    FakeSupervisedEndpoint,
    FakeSupervisedPanel,
    PanelAttempt,
)
from helpers import (
    INIT_COMMANDS,
    METER_PATH,
    MUTE_PATH,
    RAW_PANEL_SESSION_START_LINES,
    SUPERVISOR_MAX_RETRY_INTERVAL,
    SUPERVISOR_MIN_RETRY_INTERVAL,
    WAIT_TIMEOUT,
    raw_panel_sent_line,
    wait_forever,
)
from motu import MotuRequestError

# The exceptions unexpected failures raise in these tests.
UNEXPECTED_ERROR = RuntimeError("boom")

REFUSED = PanelAttempt(connects=False, connect_error=ConnectionRefusedError("no"))
NOT_CONNECTED = PanelAttempt(connects=False)
LOST_BEFORE_READY = PanelAttempt(lost=True)
LOST_WHEN_READY = PanelAttempt(ready=True, lost=True)
STAYS_CONNECTED = PanelAttempt(ready=True)
CONNECT_RAISES_UNEXPECTEDLY = PanelAttempt(connect_error=UNEXPECTED_ERROR)
REQUESTS_LOOP_RAISES = PanelAttempt(
    ending_loop="handle_requests",
    loop_error=UNEXPECTED_ERROR,
)
REQUESTS_LOOP_RAISES_WHEN_READY = replace(REQUESTS_LOOP_RAISES, ready=True)
BUFFERS_LOOP_RETURNS = PanelAttempt(ending_loop="process_buffers")
LOST_MESSAGE = "Connection to %s:%s was lost (%s)"
MOTU_CALL_RETURNS = EndpointCall()
MOTU_REQUEST_FAILS = EndpointCall(error=MotuRequestError("down"))
MOTU_RAISES_UNEXPECTEDLY = EndpointCall(error=UNEXPECTED_ERROR)
# MotuSupervisor's retry interval for these tests, in seconds.
MOTU_POLL_TEST_RETRY_INTERVAL = 0.001
# The subjects of the OutageLogs the supervisors create.
PANEL_SUBJECT = "Panel session"
DATASTORE_SUBJECT = "MOTU datastore poll"
# The calls an OutageLog gets, as the outage_calls fixture records them.
OUTAGE_RECOVERED = ("recovered",)
MOTU_REQUEST_FAILED = ("failed", "down", MOTU_POLL_TEST_RETRY_INTERVAL)
MOTU_REQUEST_FAILED_RETRIED_AT_ONCE = ("failed", "down", 0)
MOTU_UNEXPECTED_FAILED = (
    "failed",
    "unexpected RuntimeError",
    MOTU_POLL_TEST_RETRY_INTERVAL,
    UNEXPECTED_ERROR,
)
MOTU_POLL_ENDED = ("failed", "poll ended unexpectedly", MOTU_POLL_TEST_RETRY_INTERVAL)
# What supervise_motu yields: it starts a MotuSupervisor for a datastore and
# meters, and returns it with the task that runs it.
type StartMotuSupervisor = Callable[
    [supervisors.SupervisedEndpoint, supervisors.SupervisedEndpoint],
    tuple[supervisors.MotuSupervisor, asyncio.Task],
]


def supervisor_failure_logs(
    caplog,
) -> list[tuple[int, str, type[BaseException] | None]]:
    """The supervisor's warning, error and debug records, in order, with the
    exception type attached to each."""
    return [
        (r.levelno, r.getMessage(), r.exc_info[0] if r.exc_info else None)
        for r in caplog.records
        if r.name == "supervisors" and r.levelno != logging.INFO
    ]


@pytest.fixture
def outage_calls(monkeypatch) -> defaultdict[str, list[tuple]]:
    """Replace the logging of OutageLog with a record, per subject, of the
    calls it gets, in order: ("failed", reason, retry_in), followed by the
    error when one is given, and ("recovered",)."""
    calls: defaultdict[str, list[tuple]] = defaultdict(list)

    def failed(
        self, reason: str, retry_in: float, error: BaseException | None = None
    ) -> None:
        call = ("failed", reason, retry_in)
        calls[self.subject].append(call if error is None else (*call, error))

    def recovered(self) -> None:
        calls[self.subject].append(OUTAGE_RECOVERED)

    monkeypatch.setattr(supervisors.OutageLog, "failed", failed)
    monkeypatch.setattr(supervisors.OutageLog, "recovered", recovered)
    return calls


@pytest.fixture
async def supervise_motu(monkeypatch) -> AsyncIterator[StartMotuSupervisor]:
    """Start a MotuSupervisor for a datastore and meters as a task, with the
    test retry interval. The tasks still running are canceled at teardown."""
    monkeypatch.setattr(
        supervisors, "MOTU_POLL_RETRY_INTERVAL", MOTU_POLL_TEST_RETRY_INTERVAL
    )
    tasks: list[asyncio.Task] = []

    def start(
        datastore: supervisors.SupervisedEndpoint,
        meters: supervisors.SupervisedEndpoint,
    ) -> tuple[supervisors.MotuSupervisor, asyncio.Task]:
        supervisor = supervisors.MotuSupervisor(datastore, meters)
        task = asyncio.create_task(supervisor.run(), name="MOTU supervisor")
        tasks.append(task)
        return supervisor, task

    yield start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# OutageLog
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("calls", "logged", "tracebacks"),
    [
        pytest.param(
            [("failed", "down", 5.0)],
            [(logging.WARNING, "The service failed (down); retrying...")],
            [],
            id="first-failure-is-a-warning",
        ),
        pytest.param(
            [
                ("failed", "down", 5.0),
                ("failed", "down", 10.0),
                ("failed", "down", 10.0),
            ],
            [
                (logging.WARNING, "The service failed (down); retrying..."),
                (
                    logging.DEBUG,
                    "The service failed again (down); retrying in 10.0 s"
                    " (failed attempts: 2)",
                ),
                (
                    logging.DEBUG,
                    "The service failed again (down); retrying in 10.0 s"
                    " (failed attempts: 3)",
                ),
            ],
            [],
            id="repeated-reason-is-debug-with-the-count",
        ),
        pytest.param(
            [
                ("failed", "TimeoutError", 5.0),
                ("failed", "TimeoutError", 5.0),
                ("failed", "ConnectionRefusedError", 5.0),
                ("failed", "ConnectionRefusedError", 5.0),
                OUTAGE_RECOVERED,
            ],
            [
                (
                    logging.WARNING,
                    "The service failed (TimeoutError); retrying...",
                ),
                (
                    logging.DEBUG,
                    "The service failed again (TimeoutError); retrying in 5.0 s"
                    " (failed attempts: 2)",
                ),
                (
                    logging.WARNING,
                    "The service failed (ConnectionRefusedError); retrying...",
                ),
                (
                    logging.DEBUG,
                    "The service failed again (ConnectionRefusedError);"
                    " retrying in 5.0 s (failed attempts: 4)",
                ),
                (logging.INFO, "The service recovered (failed attempts: 4)"),
            ],
            [],
            id="a-new-reason-is-a-warning-again",
        ),
        pytest.param(
            [
                ("failed", "unexpected RuntimeError", 5.0, UNEXPECTED_ERROR),
                ("failed", "unexpected RuntimeError", 5.0, UNEXPECTED_ERROR),
                ("failed", "unexpected ValueError", 5.0, ValueError("boom")),
            ],
            [
                (
                    logging.WARNING,
                    "The service failed (unexpected RuntimeError); retrying...",
                ),
                (
                    logging.DEBUG,
                    "The service failed again (unexpected RuntimeError);"
                    " retrying in 5.0 s (failed attempts: 2)",
                ),
                (
                    logging.WARNING,
                    "The service failed (unexpected ValueError); retrying...",
                ),
            ],
            [RuntimeError, ValueError],
            id="a-new-reason-carries-the-traceback-a-repeat-does-not",
        ),
        pytest.param([OUTAGE_RECOVERED], [], [], id="no-recovery-without-an-outage"),
        pytest.param(
            [("failed", "down", 5.0), OUTAGE_RECOVERED, ("failed", "down", 5.0)],
            [
                (logging.WARNING, "The service failed (down); retrying..."),
                (logging.INFO, "The service recovered (failed attempts: 1)"),
                (logging.WARNING, "The service failed (down); retrying..."),
            ],
            [],
            id="a-new-outage-is-a-warning-again",
        ),
    ],
)
def test_an_outage_is_logged_by_reason_and_so_is_its_end(
    caplog, calls, logged, tracebacks
):
    caplog.set_level(logging.DEBUG, logger="supervisors")
    outage = supervisors.OutageLog("The service")
    for name, *args in calls:
        getattr(outage, name)(*args)
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == logged
    assert [r.exc_info[0] for r in caplog.records if r.exc_info] == tracebacks


# ---------------------------------------------------------------------------
# A scripted FakeSupervisedPanel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "outage"),
    [
        pytest.param(
            [REFUSED] * 4,
            [
                ("failed", "ConnectionRefusedError", SUPERVISOR_MIN_RETRY_INTERVAL),
                ("failed", "ConnectionRefusedError", 2 * SUPERVISOR_MIN_RETRY_INTERVAL),
                ("failed", "ConnectionRefusedError", SUPERVISOR_MAX_RETRY_INTERVAL),
                ("failed", "ConnectionRefusedError", SUPERVISOR_MAX_RETRY_INTERVAL),
            ],
            id="refused-attempts-double-the-delay-up-to-the-max",
        ),
        pytest.param(
            [LOST_WHEN_READY, LOST_WHEN_READY],
            [OUTAGE_RECOVERED, OUTAGE_RECOVERED],
            id="connections-lost-when-ready-are-retried-at-once",
        ),
        pytest.param(
            [REFUSED, REFUSED, LOST_WHEN_READY, REFUSED],
            [
                ("failed", "ConnectionRefusedError", SUPERVISOR_MIN_RETRY_INTERVAL),
                ("failed", "ConnectionRefusedError", 2 * SUPERVISOR_MIN_RETRY_INTERVAL),
                OUTAGE_RECOVERED,
                ("failed", "ConnectionRefusedError", SUPERVISOR_MIN_RETRY_INTERVAL),
            ],
            id="a-ready-connection-starts-the-delay-over",
        ),
        pytest.param(
            [REQUESTS_LOOP_RAISES_WHEN_READY] * 3,
            [
                OUTAGE_RECOVERED,
                ("failed", "panel loop ended", SUPERVISOR_MIN_RETRY_INTERVAL),
                OUTAGE_RECOVERED,
                ("failed", "panel loop ended", 2 * SUPERVISOR_MIN_RETRY_INTERVAL),
                OUTAGE_RECOVERED,
                ("failed", "panel loop ended", SUPERVISOR_MAX_RETRY_INTERVAL),
            ],
            id="a-loop-ending-when-ready-keeps-backing-off",
        ),
        pytest.param(
            [REFUSED, LOST_BEFORE_READY, LOST_BEFORE_READY],
            [
                ("failed", "ConnectionRefusedError", SUPERVISOR_MIN_RETRY_INTERVAL),
                ("failed", "lost before ready", 2 * SUPERVISOR_MIN_RETRY_INTERVAL),
                ("failed", "lost before ready", SUPERVISOR_MAX_RETRY_INTERVAL),
            ],
            id="connections-lost-before-ready-keep-backing-off",
        ),
        pytest.param(
            [CONNECT_RAISES_UNEXPECTEDLY, REFUSED],
            [
                (
                    "failed",
                    "unexpected RuntimeError",
                    SUPERVISOR_MIN_RETRY_INTERVAL,
                    UNEXPECTED_ERROR,
                ),
                ("failed", "ConnectionRefusedError", 2 * SUPERVISOR_MIN_RETRY_INTERVAL),
            ],
            id="an-unexpected-connect-error-backs-off",
        ),
    ],
)
async def test_panel_supervisor_retries(supervise, outage_calls, script, outage):
    """Failed attempts are reported to the outage log with their reason and
    the delay before the retry, and a connection that becomes ready is
    reported as recovered, which ends the outage."""
    panel = FakeSupervisedPanel(*script)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert outage_calls[PANEL_SUBJECT] == outage
    # One connect() per scripted attempt, and one more that waits because the
    # script is used up. Each scripted attempt ends in one disconnect().
    assert panel.connect_calls == len(script) + 1
    assert panel.disconnect_calls == len(script)


@pytest.mark.parametrize(
    ("attempt", "logged", "cancelled_loops", "outage"),
    [
        pytest.param(
            REFUSED,
            [(logging.DEBUG, "ConnectionRefusedError('no')", None)],
            set(),
            [("failed", "ConnectionRefusedError", SUPERVISOR_MIN_RETRY_INTERVAL)],
            id="connect-refused",
        ),
        pytest.param(
            CONNECT_RAISES_UNEXPECTEDLY,
            [],
            set(),
            [
                (
                    "failed",
                    "unexpected RuntimeError",
                    SUPERVISOR_MIN_RETRY_INTERVAL,
                    UNEXPECTED_ERROR,
                )
            ],
            id="connect-raises-unexpectedly",
        ),
        pytest.param(
            NOT_CONNECTED,
            [],
            set(),
            [("failed", "not connected", SUPERVISOR_MIN_RETRY_INTERVAL)],
            id="connect-returns-without-a-connection",
        ),
        pytest.param(
            REQUESTS_LOOP_RAISES,
            [
                (
                    logging.ERROR,
                    "Panel loop panel requests ended unexpectedly",
                    RuntimeError,
                )
            ],
            {"process_buffers"},
            [("failed", "panel loop ended", SUPERVISOR_MIN_RETRY_INTERVAL)],
            id="requests-loop-raises",
        ),
        pytest.param(
            BUFFERS_LOOP_RETURNS,
            [
                (
                    logging.ERROR,
                    "Panel loop panel buffers ended unexpectedly",
                    None,
                )
            ],
            {"handle_requests"},
            [("failed", "panel loop ended", SUPERVISOR_MIN_RETRY_INTERVAL)],
            id="buffers-loop-returns",
        ),
        pytest.param(
            LOST_BEFORE_READY,
            [],
            {"handle_requests", "process_buffers"},
            [("failed", "lost before ready", SUPERVISOR_MIN_RETRY_INTERVAL)],
            id="connection-lost-before-ready",
        ),
        pytest.param(
            LOST_WHEN_READY,
            [],
            {"handle_requests", "process_buffers"},
            [OUTAGE_RECOVERED],
            id="connection-lost-when-ready",
        ),
    ],
)
async def test_an_attempt_ends_in_a_disconnect_and_a_reconnect(
    supervise, caplog, outage_calls, attempt, logged, cancelled_loops, outage
):
    """A refused connection is expected, so it is logged without a traceback.
    A panel loop that ends is a bug, logged with its traceback if it raised. A
    lost connection is logged by the panel that found it lost. A failed attempt
    is reported to the outage log with its reason, and with its error if it
    failed unexpectedly, and a connection that became ready ends the outage."""
    caplog.set_level(logging.DEBUG, logger="supervisors")
    panel = FakeSupervisedPanel(attempt)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert supervisor_failure_logs(caplog) == logged
    assert outage_calls[PANEL_SUBJECT] == outage
    assert panel.cancelled_loops == cancelled_loops
    # The supervisor calls disconnect() after every attempt, which closes the
    # connection if one is open, also a lost one.
    assert panel.disconnect_calls == 1
    assert panel.connect_calls == 2


@pytest.mark.parametrize(
    ("script", "wait", "cancelled_loops"),
    [
        pytest.param(
            [STAYS_CONNECTED],
            lambda panel: panel.wait_ready(),
            {"handle_requests", "process_buffers"},
            id="cancelled-while-connected",
        ),
        pytest.param(
            [],
            lambda panel: panel.wait_until_script_used_up(),
            set(),
            id="cancelled-while-connecting",
        ),
    ],
)
async def test_cancelling_the_supervisor_ends_it_with_a_disconnect(
    supervise, script, wait, cancelled_loops
):
    """A cancelled connect() or loop ends the supervisor instead of counting as
    a failed attempt, and the supervisor still calls disconnect()."""
    panel = FakeSupervisedPanel(*script)
    supervisor = supervise(panel)
    async with asyncio.timeout(WAIT_TIMEOUT):
        await wait(panel)
    supervisor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await supervisor
    assert panel.cancelled_loops == cancelled_loops
    assert (panel.disconnect_calls, panel.connected) == (1, False)


# ---------------------------------------------------------------------------
# A RawPanel client and a PanelServer
# ---------------------------------------------------------------------------


def reply_with_the_session_start(panel_server, panel, *more_lines: str) -> None:
    """Script panel_server to start the session when the panel asks for its
    info, so the panel becomes ready on every connection, and to send
    more_lines right after it."""
    panel_info_line = raw_panel_sent_line(panel.cmd_get_panel_info())
    panel_server.script[panel_info_line] = [
        *RAW_PANEL_SESSION_START_LINES,
        *more_lines,
    ]


async def wait_until_ready(panel, _monkeypatch) -> None:
    await panel.wait_ready()


async def wait_until_initialize_stalls(panel, monkeypatch) -> None:
    """Make initialize() wait until it is cancelled, and wait until connect()
    has made the connection and reached it. initialize() is replaced before
    this first waits, so the supervisor started just before cannot reach the
    real one."""
    started = asyncio.Event()

    async def stalled_initialize() -> None:
        started.set()
        await wait_forever()

    monkeypatch.setattr(panel, "initialize", stalled_initialize)
    await started.wait()


@pytest.mark.parametrize(
    ("failing_sends", "hang_up"),
    [
        pytest.param(0, True, id="panel-hangs-up"),
        pytest.param(1, False, id="send-fails"),
        pytest.param(3, True, id="sends-fail-and-panel-hangs-up-at-once"),
    ],
)
async def test_a_lost_connection_is_closed_once_and_reconnected(
    panel_server, panel_client, supervise, monkeypatch, caplog, failing_sends, hang_up
):
    """However many sends and reads find the connection lost at once, the
    panel reports it once and the supervisor closes it with one disconnect()
    before it connects again."""
    reply_with_the_session_start(panel_server, panel_client)
    disconnect = AsyncMock(wraps=panel_client.disconnect)
    monkeypatch.setattr(panel_client, "disconnect", disconnect)
    supervise(panel_client)
    async with asyncio.timeout(WAIT_TIMEOUT):
        await panel_client.wait_ready()
        monkeypatch.setattr(panel_client._writer, "drain", FailingDrain())
        if hang_up:
            panel_server.hang_up()
        wakeup = panel_client.cmd_wakeup()
        await asyncio.gather(*(panel_client.send(wakeup) for _ in range(failing_sends)))
        await panel_client.wait_lost()
        await panel_client.wait_ready()
    assert (disconnect.await_count, panel_server.clients) == (1, 2)
    assert [r.msg for r in caplog.records].count(LOST_MESSAGE) == 1


@pytest.mark.parametrize(
    "wait",
    [
        pytest.param(wait_until_ready, id="cancelled-while-ready"),
        pytest.param(wait_until_initialize_stalls, id="cancelled-while-initializing"),
    ],
)
async def test_cancelling_the_supervisor_closes_the_connection(
    panel_server, panel_client, supervise, monkeypatch, wait
):
    """Also a connection made by a connect() that is cancelled before
    initialize() ends."""
    reply_with_the_session_start(panel_server, panel_client)
    supervisor = supervise(panel_client)
    async with asyncio.timeout(WAIT_TIMEOUT):
        await wait(panel_client, monkeypatch)
    supervisor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await supervisor
    assert (panel_client.connected, panel_client._writer) == (False, None)
    assert panel_client.info["model"] is None


async def test_a_panel_recovery_is_logged_as_soon_as_the_panel_is_ready(
    panel_server, panel_client, supervise, monkeypatch, caplog
):
    """The recovery is logged right after the panel becomes ready, before the
    panel messages that follow in the same batch are handled. The first
    connect() fails, so there is an outage to recover from. The panel answers
    with its session start and then its sleep timeout."""
    caplog.set_level(logging.INFO)
    reply_with_the_session_start(panel_server, panel_client, "_sleepTimer=600000")
    connect = panel_client.connect
    connect_calls = 0

    async def connect_after_a_failed_attempt() -> None:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            raise ConnectionRefusedError("no")
        await connect()

    monkeypatch.setattr(panel_client, "connect", connect_after_a_failed_attempt)
    supervise(panel_client)
    await panel_server.wait_for_lines(INIT_COMMANDS + 1)  # + SetSleepTimeout
    messages = [r.getMessage() for r in caplog.records]
    ready = messages.index(f"Raw Panel {panel_client.host} is ready")
    assert messages[ready + 1 : ready + 3] == [
        "Panel session recovered (failed attempts: 1)",
        "Panel sleep timeout is 600000 ms, setting it to 0 ms",
    ]


# ---------------------------------------------------------------------------
# MotuSupervisor with scripted FakeSupervisedEndpoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("immediate_retries", "script", "calls", "outage"),
    [
        pytest.param(
            0,
            [MOTU_REQUEST_FAILS] * 3,
            ["refresh", "handle_outage", "refresh", "refresh", "refresh"],
            [MOTU_REQUEST_FAILED] * 3,
            id="no-immediate-retry-a-failed-sync-is-an-outage-at-once",
        ),
        pytest.param(
            1,
            [MOTU_REQUEST_FAILS] * 3,
            ["refresh", "refresh", "handle_outage", "refresh", "refresh"],
            [MOTU_REQUEST_FAILED_RETRIED_AT_ONCE] + [MOTU_REQUEST_FAILED] * 2,
            id="one-immediate-retry-a-failed-sync-is-retried-at-once-then-after-the-interval",
        ),
        pytest.param(
            0,
            [
                MOTU_REQUEST_FAILS,
                MOTU_CALL_RETURNS,
                MOTU_REQUEST_FAILS,
                MOTU_CALL_RETURNS,
            ],
            [
                "refresh",
                "handle_outage",
                "refresh",
                "poll",
                "handle_outage",
                "refresh",
                "poll",
            ],
            [
                MOTU_REQUEST_FAILED,
                OUTAGE_RECOVERED,
                MOTU_REQUEST_FAILED,
                OUTAGE_RECOVERED,
            ],
            id="no-immediate-retry-every-failed-request-is-an-outage",
        ),
        pytest.param(
            1,
            [MOTU_REQUEST_FAILS] * 2
            + [MOTU_CALL_RETURNS, MOTU_REQUEST_FAILS, MOTU_REQUEST_FAILS],
            [
                "refresh",
                "refresh",
                "handle_outage",
                "refresh",
                "poll",
                "refresh",
                "handle_outage",
                "refresh",
            ],
            [
                MOTU_REQUEST_FAILED_RETRIED_AT_ONCE,
                MOTU_REQUEST_FAILED,
                OUTAGE_RECOVERED,
                MOTU_REQUEST_FAILED_RETRIED_AT_ONCE,
                MOTU_REQUEST_FAILED,
            ],
            id="one-immediate-retry-the-outage-is-handled-once-per-outage",
        ),
        pytest.param(
            2,
            [MOTU_REQUEST_FAILS] * 4,
            [
                "refresh",
                "refresh",
                "refresh",
                "handle_outage",
                "refresh",
                "refresh",
            ],
            [MOTU_REQUEST_FAILED_RETRIED_AT_ONCE] * 2 + [MOTU_REQUEST_FAILED] * 2,
            id="two-immediate-retries-the-outage-is-handled-once",
        ),
    ],
)
async def test_motu_poll_retries(
    supervise_motu, outage_calls, monkeypatch, immediate_retries, script, calls, outage
):
    """The first immediate_retries failed requests after a successful refresh
    are retried at once, without telling the endpoint. The next one calls its
    handle_outage() and is retried after the retry interval, and so are the
    later ones. A successful refresh starts the count over."""
    monkeypatch.setattr(supervisors, "MOTU_POLL_IMMEDIATE_RETRIES", immediate_retries)
    datastore = FakeSupervisedEndpoint("datastore", *script)
    supervise_motu(datastore, FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS))
    await datastore.wait_until_script_used_up()
    assert datastore.calls == calls
    assert outage_calls[DATASTORE_SUBJECT] == outage


@pytest.mark.parametrize(
    ("script", "calls", "outage"),
    [
        pytest.param(
            [MOTU_CALL_RETURNS, MOTU_RAISES_UNEXPECTEDLY, MOTU_RAISES_UNEXPECTEDLY],
            ["refresh", "poll", "handle_outage", "refresh", "refresh"],
            [OUTAGE_RECOVERED, MOTU_UNEXPECTED_FAILED, MOTU_UNEXPECTED_FAILED],
            id="unexpected-errors-are-retried-after-the-interval",
        ),
        pytest.param(
            [MOTU_CALL_RETURNS, MOTU_CALL_RETURNS],
            ["refresh", "poll", "handle_outage", "refresh"],
            [OUTAGE_RECOVERED, MOTU_POLL_ENDED],
            id="a-poll-that-returns-is-retried-after-the-interval",
        ),
        pytest.param(
            [
                MOTU_CALL_RETURNS,
                MOTU_CALL_RETURNS,
                MOTU_RAISES_UNEXPECTEDLY,
                MOTU_CALL_RETURNS,
                MOTU_CALL_RETURNS,
            ],
            [
                "refresh",
                "poll",
                "handle_outage",
                "refresh",
                "refresh",
                "poll",
                "handle_outage",
                "refresh",
            ],
            [
                OUTAGE_RECOVERED,
                MOTU_POLL_ENDED,
                MOTU_UNEXPECTED_FAILED,
                OUTAGE_RECOVERED,
                MOTU_POLL_ENDED,
            ],
            id="a-poll-that-returns-is-handled-once-per-outage",
        ),
        pytest.param(
            [MOTU_REQUEST_FAILS, MOTU_RAISES_UNEXPECTEDLY],
            ["refresh", "refresh", "handle_outage", "refresh"],
            [MOTU_REQUEST_FAILED_RETRIED_AT_ONCE, MOTU_UNEXPECTED_FAILED],
            id="a-failed-request-retried-at-once-then-a-bug",
        ),
    ],
)
async def test_a_motu_poll_bug_is_an_outage_retried_after_the_interval(
    supervise_motu, outage_calls, script, calls, outage
):
    """An unexpected error or a poll that returns is not a failed request, so
    it is never retried at once. It is retried after the retry interval, and
    the first failed attempt of an outage that waits calls handle_outage(),
    once per outage."""
    datastore = FakeSupervisedEndpoint("datastore", *script)
    supervise_motu(datastore, FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS))
    await datastore.wait_until_script_used_up()
    assert datastore.calls == calls
    assert outage_calls[DATASTORE_SUBJECT] == outage


async def test_each_motu_attempt_refreshes_before_it_polls(supervise_motu):
    """A failed refresh is not followed by a poll."""
    datastore = FakeSupervisedEndpoint(
        "datastore", MOTU_REQUEST_FAILS, MOTU_CALL_RETURNS, MOTU_REQUEST_FAILS
    )
    supervise_motu(datastore, FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS))
    await datastore.wait_until_script_used_up()
    assert datastore.calls == ["refresh", "refresh", "poll", "refresh"]
    # The refresh that recovers returns None, so nothing is passed on.
    assert datastore.notified == []


async def test_a_failing_handle_outage_is_logged_and_polling_goes_on(
    supervise_motu, caplog
):
    """An error from handle_outage() must not end the poller, since it would
    end the supervisor's task group with it. It is logged after the warning of
    the failure that is handled as the outage."""
    caplog.set_level(logging.DEBUG, logger="supervisors")
    datastore = FakeSupervisedEndpoint(
        "datastore",
        MOTU_REQUEST_FAILS,
        MOTU_REQUEST_FAILS,
        MOTU_CALL_RETURNS,
        outage_error=UNEXPECTED_ERROR,
    )
    supervise_motu(datastore, FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS))
    await datastore.wait_until_script_used_up()
    assert datastore.calls == ["refresh", "refresh", "handle_outage", "refresh", "poll"]
    assert supervisor_failure_logs(caplog) == [
        (
            logging.WARNING,
            "MOTU datastore poll failed (down); retrying...",
            None,
        ),
        (
            logging.DEBUG,
            "MOTU datastore poll failed again (down); retrying in "
            f"{MOTU_POLL_TEST_RETRY_INTERVAL} s (failed attempts: 2)",
            None,
        ),
        (logging.ERROR, "Handling the MOTU datastore poll outage failed", RuntimeError),
    ]


@pytest.mark.parametrize(
    ("call", "logged"),
    [
        pytest.param(
            MOTU_RAISES_UNEXPECTEDLY,
            [
                (
                    logging.WARNING,
                    "MOTU datastore poll failed (unexpected RuntimeError); retrying...",
                    RuntimeError,
                )
            ],
            id="raises-unexpectedly",
        ),
        pytest.param(
            MOTU_CALL_RETURNS,
            [
                (logging.ERROR, "Polling MOTU datastore ended unexpectedly", None),
                (
                    logging.WARNING,
                    "MOTU datastore poll failed (poll ended unexpectedly); retrying...",
                    None,
                ),
            ],
            id="poll-returns",
        ),
    ],
)
async def test_an_unexpectedly_ended_motu_poll_is_logged(
    supervise_motu, caplog, call, logged
):
    """A poll that returns is a bug, logged as an error. An unexpected error is
    a bug too, reported by the outage log as a warning with its traceback."""
    caplog.set_level(logging.DEBUG, logger="supervisors")
    datastore = FakeSupervisedEndpoint("datastore", MOTU_CALL_RETURNS, call)
    supervise_motu(datastore, FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS))
    await datastore.wait_until_script_used_up()
    assert supervisor_failure_logs(caplog) == logged


async def test_a_failing_motu_endpoint_does_not_stop_the_other(supervise_motu):
    datastore = FakeSupervisedEndpoint(
        "datastore",
        MOTU_CALL_RETURNS,
        MOTU_RAISES_UNEXPECTEDLY,
        MOTU_RAISES_UNEXPECTEDLY,
    )
    meters = FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS)
    supervise_motu(datastore, meters)
    await datastore.wait_until_script_used_up()
    await meters.wait_until_script_used_up()
    assert (meters.calls, meters.canceled_calls) == (["refresh", "poll"], [])


@pytest.mark.parametrize(
    ("datastore_script", "meters_script", "synced"),
    [
        pytest.param([MOTU_CALL_RETURNS], [], False, id="datastore-synced"),
        pytest.param([MOTU_CALL_RETURNS], [MOTU_CALL_RETURNS], True, id="both-synced"),
    ],
)
async def test_wait_synced_waits_for_both_motu_endpoints(
    supervise_motu, datastore_script, meters_script, synced
):
    datastore = FakeSupervisedEndpoint("datastore", *datastore_script)
    meters = FakeSupervisedEndpoint("meters", *meters_script)
    supervisor, _ = supervise_motu(datastore, meters)
    await datastore.wait_until_script_used_up()
    await meters.wait_until_script_used_up()
    waiting = asyncio.create_task(supervisor.wait_synced())
    await asyncio.wait({waiting}, timeout=0.01)
    assert waiting.done() is synced
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


async def test_the_meters_start_only_after_the_datastore_syncs(supervise_motu):
    """The meters poller waits for the datastore poller's first successful
    refresh, and starts once it has synced."""
    datastore_refresh_released = asyncio.Event()
    datastore = FakeSupervisedEndpoint("datastore", MOTU_CALL_RETURNS)
    refresh = datastore.refresh

    async def held_refresh() -> dict | None:
        await datastore_refresh_released.wait()
        return await refresh()

    datastore.refresh = held_refresh
    meters = FakeSupervisedEndpoint("meters", MOTU_CALL_RETURNS)
    supervise_motu(datastore, meters)
    # Give the meters poller every chance to start while the datastore
    # refresh is held.
    await asyncio.sleep(0.01)
    assert meters.calls == []
    datastore_refresh_released.set()
    await meters.wait_until_script_used_up()
    assert (datastore.calls, meters.calls) == (
        ["refresh", "poll"],
        ["refresh", "poll"],
    )


@pytest.mark.parametrize(
    ("script", "canceled_calls"),
    [
        # The meters poller still waits for the datastore to sync.
        pytest.param([], [["refresh"], []], id="canceled-while-syncing"),
        pytest.param(
            [MOTU_CALL_RETURNS], [["poll"], ["poll"]], id="canceled-while-polling"
        ),
    ],
)
async def test_canceling_the_motu_supervisor_ends_both_loops(
    supervise_motu, script, canceled_calls
):
    datastore = FakeSupervisedEndpoint("datastore", *script)
    meters = FakeSupervisedEndpoint("meters", *script)
    _, task = supervise_motu(datastore, meters)
    await datastore.wait_until_script_used_up()
    if script:
        # The meters poller starts once the datastore has synced.
        await meters.wait_until_script_used_up()
    else:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [datastore.canceled_calls, meters.canceled_calls] == canceled_calls


# ---------------------------------------------------------------------------
# MotuSupervisor with a real DataStore and Meters and a FakeMotuServer
# ---------------------------------------------------------------------------


async def test_a_motu_sync_recovers_after_a_failed_request(
    motu_server, motu_datastore, motu_meters, supervise_motu, caplog
):
    """The failed sync is retried after the retry interval and loads the
    MOTU state. The outage is logged once, and so is its end. A short long poll
    frees the one HTTP connection for it."""
    caplog.set_level(logging.INFO, logger="supervisors")
    motu_server.long_poll_timeout = 0.01
    motu_server.datastore = {MUTE_PATH: 1.0}
    motu_server.meters = {f"{METER_PATH}/0": [1, 2]}
    motu_server.statuses = [500]
    supervisor, _ = supervise_motu(motu_datastore, motu_meters)
    async with asyncio.timeout(WAIT_TIMEOUT):
        await supervisor.wait_synced()
    assert motu_datastore.data == {MUTE_PATH: 1.0}
    assert motu_meters.data == {f"{METER_PATH}/0": [1, 2]}
    assert motu_meters.peaks == [1, 2]
    assert [r.levelno for r in caplog.records if r.name == "supervisors"] == [
        logging.WARNING,
        logging.INFO,
    ]


async def test_the_motu_supervisor_passes_changes_on_only_after_the_sync(
    motu_server, motu_datastore, motu_meters, supervise_motu, recorder, monkeypatch
):
    """The refresh that syncs an endpoint passes nothing on. A later change,
    and a change made while the MOTU was unreachable, are passed on."""
    motu_server.long_poll_timeout = 0.01
    motu_server.datastore = {MUTE_PATH: 0.0}
    motu_datastore.add_change_handler(recorder)
    supervisor, _ = supervise_motu(motu_datastore, motu_meters)
    async with asyncio.timeout(WAIT_TIMEOUT):
        await supervisor.wait_synced()
    assert recorder.changes == []

    await motu_server.change("datastore", {MUTE_PATH: 1.0})
    async with asyncio.timeout(WAIT_TIMEOUT):
        await recorder.changed.wait()
    assert recorder.changes == [({MUTE_PATH: 1.0}, "datastore", None)]

    # The MOTU stays unreachable until the poller has dropped the ETag, so the
    # change is found by the refresh that recovers, which fetches the full
    # state.
    outage = asyncio.Event()
    handle_outage = motu_datastore.handle_outage

    async def record_outage() -> None:
        await handle_outage()
        outage.set()

    monkeypatch.setattr(motu_datastore, "handle_outage", record_outage)
    motu_down = True

    async def fail_while_down() -> None:
        if motu_down:
            motu_server.statuses = [500]

    motu_server.before_response = fail_while_down
    async with asyncio.timeout(WAIT_TIMEOUT):
        await outage.wait()
    assert motu_datastore.etag is None
    recorder.changed.clear()
    await motu_server.change("datastore", {MUTE_PATH: 0.0})
    motu_down = False
    async with asyncio.timeout(WAIT_TIMEOUT):
        await recorder.changed.wait()
    assert recorder.changes[1:] == [({MUTE_PATH: 0.0}, "datastore", None)]
