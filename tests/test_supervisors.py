"""PanelSupervisor: connecting the panel, backing off and reconnecting."""

import asyncio
import logging
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from fakes import FailingDrain, FakeSupervisedPanel, PanelAttempt
from helpers import (
    RAW_PANEL_SESSION_START_LINES,
    SUPERVISOR_MAX_RETRY_INTERVAL,
    SUPERVISOR_MIN_RETRY_INTERVAL,
    WAIT_TIMEOUT,
    raw_panel_sent_line,
    wait_forever,
)

REFUSED = PanelAttempt(connects=False, connect_error=ConnectionRefusedError("no"))
LOST_BEFORE_READY = PanelAttempt(lost=True)
LOST_WHEN_READY = PanelAttempt(ready=True, lost=True)
STAYS_CONNECTED = PanelAttempt(ready=True)
CONNECT_RAISES_UNEXPECTEDLY = PanelAttempt(connect_error=RuntimeError("boom"))
REQUESTS_LOOP_RAISES = PanelAttempt(
    ending_loop="handle_requests",
    loop_error=RuntimeError("boom"),
)
REQUESTS_LOOP_RAISES_WHEN_READY = replace(REQUESTS_LOOP_RAISES, ready=True)
BUFFERS_LOOP_RETURNS = PanelAttempt(ending_loop="process_buffers")
RETRY_MESSAGE = "Next connection attempt in %s s"
LOST_MESSAGE = "Connection to %s:%s was lost (%s)"


def retry_delays(caplog) -> list[float]:
    """The delays the supervisor logged before its connection attempts."""
    return [r.args[0] for r in caplog.records if r.msg == RETRY_MESSAGE]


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


# ---------------------------------------------------------------------------
# A scripted FakeSupervisedPanel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "delays"),
    [
        pytest.param(
            [REFUSED] * 4,
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
            ],
            id="refused-attempts-double-the-delay-up-to-the-max",
        ),
        pytest.param(
            [LOST_WHEN_READY, LOST_WHEN_READY],
            [],
            id="connections-lost-when-ready-are-retried-at-once",
        ),
        pytest.param(
            [REFUSED, REFUSED, LOST_WHEN_READY, REFUSED],
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MIN_RETRY_INTERVAL,
            ],
            id="a-ready-connection-starts-the-delay-over",
        ),
        pytest.param(
            [REQUESTS_LOOP_RAISES_WHEN_READY] * 3,
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
            ],
            id="a-loop-ending-when-ready-keeps-backing-off",
        ),
        pytest.param(
            [REFUSED, LOST_BEFORE_READY, LOST_BEFORE_READY],
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
            ],
            id="connections-lost-before-ready-keep-backing-off",
        ),
        pytest.param(
            [CONNECT_RAISES_UNEXPECTEDLY, REFUSED],
            [SUPERVISOR_MIN_RETRY_INTERVAL, 2 * SUPERVISOR_MIN_RETRY_INTERVAL],
            id="an-unexpected-connect-error-backs-off",
        ),
    ],
)
async def test_retry_delays(supervise, caplog, script, delays):
    caplog.set_level(logging.INFO, logger="supervisors")
    panel = FakeSupervisedPanel(*script)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert retry_delays(caplog) == delays
    # One connect() per scripted attempt, and one more that waits because the
    # script is used up. Each scripted attempt ends in one disconnect().
    assert panel.connect_calls == len(script) + 1
    assert panel.disconnect_calls == len(script)


@pytest.mark.parametrize(
    ("attempt", "logged", "cancelled_loops"),
    [
        pytest.param(
            REFUSED,
            [
                (
                    logging.WARNING,
                    "Connecting to panel.invalid:9923 failed (ConnectionRefusedError)",
                    None,
                ),
                (logging.DEBUG, "ConnectionRefusedError('no')", None),
            ],
            set(),
            id="connect-refused",
        ),
        pytest.param(
            CONNECT_RAISES_UNEXPECTEDLY,
            [
                (
                    logging.ERROR,
                    "Connecting to panel.invalid:9923 failed unexpectedly",
                    RuntimeError,
                ),
            ],
            set(),
            id="connect-raises-unexpectedly",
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
            id="buffers-loop-returns",
        ),
        pytest.param(
            LOST_WHEN_READY,
            [],
            {"handle_requests", "process_buffers"},
            id="connection-lost",
        ),
    ],
)
async def test_an_attempt_ends_in_a_disconnect_and_a_reconnect(
    supervise, caplog, attempt, logged, cancelled_loops
):
    """A refused connection is expected, so it is logged without a traceback.
    Any other failure is a bug, logged with its traceback. A lost connection is
    logged by the panel that found it lost."""
    caplog.set_level(logging.DEBUG, logger="supervisors")
    panel = FakeSupervisedPanel(attempt)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert supervisor_failure_logs(caplog) == logged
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


def reply_with_the_session_start(panel_server, panel) -> None:
    """Script panel_server to start the session when the panel asks for its
    info, so the panel becomes ready on every connection."""
    panel_info_line = raw_panel_sent_line(panel.cmd_get_panel_info())
    panel_server.script[panel_info_line] = RAW_PANEL_SESSION_START_LINES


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
