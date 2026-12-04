"""PanelSupervisor: connecting the panel, backing off and reconnecting."""

import asyncio
import logging

import pytest
from pytest import param

from fakes import FakeSupervisedPanel, PanelAttempt
from helpers import (
    RAW_PANEL_SESSION_START_LINES,
    SUPERVISOR_MAX_RETRY_INTERVAL,
    SUPERVISOR_MIN_RETRY_INTERVAL,
    raw_panel_sent_line,
)

REFUSED = PanelAttempt(connects=False)
LOST_BEFORE_READY = PanelAttempt(lost=True)
LOST_WHEN_READY = PanelAttempt(ready=True, lost=True)
STAYS_CONNECTED = PanelAttempt(ready=True)
CONNECT_RAISES = PanelAttempt(connect_error=RuntimeError("boom"))
REQUESTS_LOOP_RAISES = PanelAttempt(
    ending_loop="handle_requests",
    loop_error=RuntimeError("boom"),
)
BUFFERS_LOOP_RETURNS = PanelAttempt(ending_loop="process_buffers")
RETRY_MESSAGE = "Next connection attempt in %s s"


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
        param(
            [REFUSED] * 4,
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
            ],
            id="refused-attempts-double-the-delay-up-to-the-max",
        ),
        param(
            [LOST_WHEN_READY, LOST_WHEN_READY],
            [],
            id="connections-lost-when-ready-are-retried-at-once",
        ),
        param(
            [REFUSED, REFUSED, LOST_WHEN_READY, REFUSED],
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MIN_RETRY_INTERVAL,
            ],
            id="a-ready-connection-starts-the-delay-over",
        ),
        param(
            [REFUSED, LOST_BEFORE_READY, LOST_BEFORE_READY],
            [
                SUPERVISOR_MIN_RETRY_INTERVAL,
                2 * SUPERVISOR_MIN_RETRY_INTERVAL,
                SUPERVISOR_MAX_RETRY_INTERVAL,
            ],
            id="connections-lost-before-ready-keep-backing-off",
        ),
        param(
            [CONNECT_RAISES, REFUSED],
            [SUPERVISOR_MIN_RETRY_INTERVAL, 2 * SUPERVISOR_MIN_RETRY_INTERVAL],
            id="a-connect-that-raises-backs-off",
        ),
    ],
)
async def test_retry_delays(supervise, caplog, script, delays):
    caplog.set_level(logging.INFO, logger="supervisors")
    panel = FakeSupervisedPanel(*script)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert retry_delays(caplog) == delays
    # One connect(retries=0) per scripted attempt, and one more that waits
    # because the script is used up. The supervisor does the retrying.
    assert panel.connect_retries == [0] * (len(script) + 1)


@pytest.mark.parametrize(
    ("attempt", "logged", "cancelled_loops"),
    [
        param(
            CONNECT_RAISES,
            [
                (
                    logging.WARNING,
                    "Connecting to panel.invalid:9923 failed (RuntimeError)",
                    None,
                ),
                (logging.DEBUG, "RuntimeError('boom')", None),
            ],
            set(),
            id="connect-raises",
        ),
        param(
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
        param(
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
    ],
)
async def test_a_failure_is_logged_and_the_panel_reconnected(
    supervise, caplog, attempt, logged, cancelled_loops
):
    caplog.set_level(logging.DEBUG, logger="supervisors")
    panel = FakeSupervisedPanel(attempt)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert supervisor_failure_logs(caplog) == logged
    assert panel.cancelled_loops == cancelled_loops
    # The connection was still open, so the supervisor called
    # disconnect(purge=True) before it connected again.
    assert panel.disconnect_purge_flags == [True]
    assert len(panel.connect_retries) == 2


async def test_a_lost_connection_cancels_the_loops(supervise):
    panel = FakeSupervisedPanel(LOST_WHEN_READY)
    supervise(panel)
    await panel.wait_until_script_used_up()
    assert panel.cancelled_loops == {"handle_requests", "process_buffers"}
    # The panel closed the lost connection itself, so the supervisor did not
    # call disconnect().
    assert panel.disconnect_purge_flags == []


async def test_cancelling_the_supervisor_cancels_the_loops(supervise):
    panel = FakeSupervisedPanel(STAYS_CONNECTED)
    supervisor = supervise(panel)
    async with asyncio.timeout(1):
        await panel.wait_ready()
    supervisor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await supervisor
    assert panel.cancelled_loops == {"handle_requests", "process_buffers"}


# ---------------------------------------------------------------------------
# A RawPanel client and a PanelServer
# ---------------------------------------------------------------------------


async def test_the_supervisor_reconnects_after_the_panel_hangs_up(
    panel_server, panel_client, supervise
):
    panel_info_line = raw_panel_sent_line(panel_client.cmd_get_panel_info())
    panel_server.script[panel_info_line] = RAW_PANEL_SESSION_START_LINES
    supervise(panel_client)
    async with asyncio.timeout(1):
        await panel_client.wait_ready()
        panel_server.hang_up()
        await panel_client.wait_disconnected()
        await panel_client.wait_ready()
    assert panel_server.clients == 2
