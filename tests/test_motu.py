"""MOTU endpoints over the fake HTTP client."""

import asyncio
import logging
import time
from types import NoneType

import aiohttp
import pytest

import motu
from fakes import RecordingHandler
from helpers import (
    EQ_GAIN_PATH,
    METER_PATH,
    METER_SLOTS,
    MUTE_PATH,
    WAIT_TIMEOUT,
    wait_forever,
)

NOT_MODIFIED = motu._HttpResult(304, "Not Modified")


def _ok(body: dict, etag: str = "1") -> motu._HttpResult:
    return motu._HttpResult(200, "OK", etag, body)


async def _set_in_datastore(datastore, _http) -> None:
    await datastore.set(MUTE_PATH, 1.0)


async def _refresh_datastore(datastore, http) -> None:
    """The first refresh seeds the datastore, the second one changes it."""
    http.responses = [_ok({"a": 1}), _ok({"a": 2}, "2")]
    await datastore.refresh()
    await datastore.refresh()


async def _refresh_meters(meters, http) -> None:
    """The first refresh seeds the meters, the second one changes them."""
    http.responses = [
        _ok({f"{METER_PATH}/0": [1, 2]}),
        _ok({f"{METER_PATH}/0": [3, 4]}, "2"),
    ]
    await meters.refresh()
    await meters.refresh()


class _StopPollError(Exception):
    """Ends a poll after its first wait."""


@pytest.fixture
def datastore(http, recorder) -> motu.DataStore:
    ds = motu.DataStore(
        http,
        host="motu",
        port=80,
        refresh_timeout=None,
        mutate_timeout=2,
        mutate_retries=0,
        mutate_retry_interval=0,
    )
    ds.add_change_handler(recorder)
    return ds


@pytest.fixture
def meters(http, recorder) -> motu.Meters:
    ms = motu.Meters(http, host="motu", port=80, refresh_timeout=None, idle_interval=0)
    ms.add_change_handler(recorder)
    return ms


@pytest.fixture
def motu_endpoint(request, motu_datastore, motu_meters) -> motu._Endpoint:
    """The fake-server endpoint named by an indirect "datastore" or "meters"
    parameter."""
    return motu_datastore if request.param == "datastore" else motu_meters


# ---------------------------------------------------------------------------
# dict_diff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "diff"),
    [
        pytest.param(
            {"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4}, {"b": 3, "c": 4}, id="changed"
        ),
        pytest.param({"a": 1, "b": 2}, {"a": 1}, {}, id="unchanged"),
        pytest.param({}, {"a": 1}, {"a": 1}, id="new"),
    ],
)
def test_dict_diff(old, new, diff):
    assert motu.dict_diff(old, new) == diff


# ---------------------------------------------------------------------------
# HTTPClient, over a local aiohttp server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statuses", "expected_status", "expected_body"),
    [
        pytest.param([200], 200, {"a": 1}, id="ok"),
        pytest.param([304], 304, None, id="304"),
        pytest.param([500, 200], 200, {"a": 1}, id="retry-drops-etag"),
    ],
)
async def test_http_client_request(
    motu_server, motu_http, statuses, expected_status, expected_body
):
    """The server answers with `statuses` in order and records the If-None-Match
    header of each attempt. The client sends ETag 5 and may retry once, and a
    retry drops the ETag. A success carries the stored data and the server's
    ETag."""
    motu_server.datastore = {"a": 1}
    motu_server.statuses = list(statuses)
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    result = await motu_http.request(url, etag="5", retries=1)
    reason = "OK" if expected_status == 200 else "Not Modified"
    assert result == motu._HttpResult(
        expected_status, reason, motu_server.etag, expected_body
    )
    etags_sent = ["5"] if len(statuses) == 1 else ["5", None]
    assert motu_server.etags_sent == etags_sent


@pytest.mark.parametrize(
    ("statuses", "hangs", "stopped", "reason", "cause_type"),
    [
        pytest.param(
            [500],
            False,
            False,
            "HTTP 500 Internal Server Error",
            NoneType,
            id="bad-status",
        ),
        pytest.param(
            [], True, False, "TimeoutError", TimeoutError, id="attempt-timeout"
        ),
        pytest.param(
            [],
            False,
            True,
            "Connection refused",
            aiohttp.ClientConnectorError,
            id="connection-refused",
        ),
    ],
)
async def test_http_client_request_failure_has_a_reason_and_its_cause(
    motu_server, motu_http, statuses, hangs, stopped, reason, cause_type
):
    """A failed request raises MotuRequestError with the reason of the last
    attempt: the OS message of its OS error, the name of its exception class,
    or the bad HTTP status. The exception is the cause, if there is one."""
    motu_server.statuses = list(statuses)
    if hangs:
        motu_server.before_response = wait_forever
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    if stopped:
        await motu_server.stop()
    with pytest.raises(motu.MotuRequestError) as failed:
        await motu_http.request(url, retries=0, attempt_timeout=0.05)
    assert failed.value.reason == reason
    assert type(failed.value.__cause__) is cause_type


async def test_http_client_request_ends_when_closed_between_attempts(
    motu_server, motu_http
):
    """A close() after a failed attempt ends the request instead of retrying."""

    async def close_client() -> None:
        await motu_http.close()

    motu_server.statuses = [500]
    motu_server.before_response = close_client
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    with pytest.raises(motu.MotuRequestError) as failed:
        await motu_http.request(url)
    assert failed.value.reason == "session closed"
    assert motu_server.requests == [("GET", "/datastore")]


async def test_http_client_request_before_the_session_start_fails():
    """A request before start() raises MotuRequestError."""
    with pytest.raises(motu.MotuRequestError) as failed:
        await motu.HTTPClient(connector_limit=1).request("http://motu/datastore")
    assert failed.value.reason == "session not started"


@pytest.mark.parametrize("retries", [0, 2], ids=["no-retries", "retries"])
async def test_http_client_request_waits_between_retries_and_logs_only_at_debug(
    motu_server, motu_http, caplog, retries
):
    """Every attempt fails. The client waits retry_interval before each retry,
    and logs nothing above debug, so a caller that retries often does not fill
    the log."""
    motu_server.statuses = [500] * (retries + 1)
    url = f"http://{motu_server.host}:{motu_server.port}/datastore"
    started = time.perf_counter()
    with (
        caplog.at_level(logging.INFO, logger="motu"),
        pytest.raises(motu.MotuRequestError),
    ):
        await motu_http.request(url, retries=retries, retry_interval=0.05)
    assert len(motu_server.requests) == retries + 1
    assert time.perf_counter() - started >= 0.05 * retries * 0.9
    assert caplog.records == []


@pytest.mark.parametrize(
    ("motu_endpoint", "stored", "expected"),
    [
        pytest.param("datastore", {MUTE_PATH: 1.0}, {MUTE_PATH: 1.0}, id="datastore"),
        pytest.param(
            "meters",
            {f"{METER_PATH}/0": [1, 2]},
            {f"{METER_PATH}/0": [1, 2]},
            id="meters",
        ),
    ],
    indirect=["motu_endpoint"],
)
async def test_fake_motu_server_refresh_returns_the_stored_data(
    motu_server, motu_endpoint, stored, expected
):
    getattr(motu_server, motu_endpoint.base_path).update(stored)
    assert await motu_endpoint.refresh() == expected
    assert motu_endpoint.data == expected


@pytest.mark.parametrize(
    "change_during_long_poll",
    [
        pytest.param(False, id="unchanged-times-out"),
        pytest.param(True, id="changed-while-waiting"),
    ],
)
@pytest.mark.parametrize(
    ("motu_endpoint", "before", "after", "expected"),
    [
        pytest.param(
            "datastore",
            {MUTE_PATH: 0.0},
            {MUTE_PATH: 1.0},
            {MUTE_PATH: 1.0},
            id="datastore",
        ),
        pytest.param(
            "meters",
            {f"{METER_PATH}/0": [0, 0]},
            {f"{METER_PATH}/0": [1, 2]},
            {f"{METER_PATH}/0": [1, 2]},
            id="meters",
        ),
    ],
    indirect=["motu_endpoint"],
)
async def test_fake_motu_server_long_poll(
    motu_server, motu_endpoint, before, after, expected, change_during_long_poll
):
    """A refresh with the current ETag waits. It returns None when nothing
    changes before the long-poll timeout, and the change when one arrives."""
    motu_server.long_poll_timeout = 0.05
    getattr(motu_server, motu_endpoint.base_path).update(before)
    await motu_endpoint.refresh()

    async def change() -> None:
        await asyncio.sleep(0.01)
        await motu_server.change(motu_endpoint.base_path, after)

    task = asyncio.create_task(change()) if change_during_long_poll else None
    diff = await motu_endpoint.refresh()
    if task is not None:
        await task
    assert diff == (expected if change_during_long_poll else None)


async def test_fake_motu_server_write_is_stored(motu_server, motu_datastore):
    assert await motu_datastore.set(MUTE_PATH, 1.0) == 1.0
    assert motu_server.datastore == {MUTE_PATH: 1.0}


@pytest.mark.parametrize(
    ("statuses", "cancel", "ending"),
    [
        pytest.param([], True, asyncio.CancelledError, id="canceled"),
        pytest.param([500], False, motu.MotuRequestError, id="request-failed"),
    ],
)
async def test_poll_ends_only_with_an_exception(
    motu_server, motu_datastore, caplog, statuses, cancel, ending
):
    """A failed request ends the poll in one attempt, without an error of its
    own, and a canceled poll ends canceled. Either way the poll logs that it
    stopped."""
    caplog.set_level(logging.INFO, logger="motu")
    motu_server.statuses = list(statuses)
    poll = asyncio.create_task(motu_datastore.poll())
    await asyncio.sleep(0)
    if cancel:
        poll.cancel()
    with pytest.raises(ending):
        async with asyncio.timeout(WAIT_TIMEOUT):
            await poll
    assert caplog.messages[-1] == (
        f"Stopped polling MOTU datastore ({motu_server.host}:{motu_server.port})"
    )
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.parametrize(
    ("samples", "wait"),
    [
        pytest.param([0, 0], 60, id="idle"),
        pytest.param([0, 3], 0, id="signal"),
    ],
)
async def test_meters_poll_waits_the_idle_interval_only_while_idle(
    meters, http, monkeypatch, samples, wait
):
    """A refresh that brings changes still waits idle_interval while the
    meters are idle."""
    meters.idle_interval = 60
    http.responses = [_ok({f"{METER_PATH}/0": samples})]
    slept = []

    async def sleep(delay):
        slept.append(delay)
        raise _StopPollError

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(_StopPollError):
        await meters.poll()
    assert slept == [pytest.approx(wait, abs=5)]


# ---------------------------------------------------------------------------
# Change handlers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "change", "feed"),
    [
        pytest.param("datastore", _set_in_datastore, "datastore", id="datastore-set"),
        pytest.param(
            "datastore", _refresh_datastore, "datastore", id="datastore-refresh"
        ),
        pytest.param("meters", _refresh_meters, "meters", id="meters-refresh"),
    ],
)
async def test_a_second_change_handler_gets_the_change(
    request, http, recorder, source, change, feed
):
    second = RecordingHandler()
    endpoint = request.getfixturevalue(source)
    endpoint.add_change_handler(second)
    await change(endpoint, http)
    assert [c[1] for c in recorder.changes] == [feed]
    assert second.changes == recorder.changes


# ---------------------------------------------------------------------------
# DataStore
# ---------------------------------------------------------------------------


async def test_datastore_set_patches_and_notifies(datastore, http, recorder):
    assert await datastore.set(MUTE_PATH, 1.0, origin="7") == 1.0
    assert http.requests == [
        {
            "url": "http://motu:80/datastore",
            "params": {"client": datastore.client_id},
            "method": "PATCH",
            "data": f'json={{"{MUTE_PATH}": 1.0}}'.encode(),
            "retries": 0,
            "retry_interval": 0,
            "attempt_timeout": 2,
        }
    ]
    assert datastore.data == {MUTE_PATH: 1.0}
    assert recorder.changes == [({MUTE_PATH: 1.0}, "datastore", "7")]


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        pytest.param(0.1, 0.1, id="float32-rounds-back"),
        pytest.param(27.000161, 27.00016, id="float32-step"),
        pytest.param(0.562341, 0.562341, id="level"),
        pytest.param(3.981072, 3.981072, id="level-max"),
        pytest.param(4e-7, 0.0, id="below-resolution"),
        pytest.param(-1, -1, id="int-unchanged"),
        pytest.param(True, True, id="bool-unchanged"),
        pytest.param("1:0", "1:0", id="string-unchanged"),
        pytest.param(1e39, 1e39, id="beyond-float32"),
    ],
)
def test_device_value(value, stored):
    assert motu.device_value(value) == stored
    assert type(motu.device_value(value)) is type(stored)


async def test_datastore_set_stores_the_device_value(datastore, http, recorder):
    """The write, the local copy and the change carry what the MOTU stores."""
    assert await datastore.set(EQ_GAIN_PATH, 27.000161, origin="7") == 27.00016
    assert http.requests[0]["data"] == f'json={{"{EQ_GAIN_PATH}": 27.00016}}'.encode()
    assert datastore.data == {EQ_GAIN_PATH: 27.00016}
    assert recorder.changes == [({EQ_GAIN_PATH: 27.00016}, "datastore", "7")]


async def test_datastore_set_failure_raises(datastore, http, recorder):
    """A failed write raises, for its caller to report, and changes nothing."""
    http.responses = [motu.MotuRequestError("down")]
    with pytest.raises(motu.MotuRequestError):
        await datastore.set(MUTE_PATH, 1.0)
    assert datastore.data == {}
    assert recorder.changes == []


async def test_datastore_set_during_an_outage_is_skipped(datastore, http, recorder):
    """During an outage a write raises without being sent, and changes
    nothing."""
    await datastore.handle_outage()
    with pytest.raises(motu.MotuUnreachableError, match="MOTU is unreachable"):
        await datastore.set(MUTE_PATH, 1.0)
    assert http.requests == []
    assert datastore.data == {}
    assert recorder.changes == []


async def test_datastore_failed_refresh_during_an_outage_keeps_writes_skipped(
    datastore, http
):
    """A refresh that fails during an outage does not end it, so writes stay
    skipped."""
    await datastore.handle_outage()
    http.responses = [motu.MotuRequestError("down")]
    with pytest.raises(motu.MotuRequestError):
        await datastore.refresh()
    with pytest.raises(motu.MotuUnreachableError):
        await datastore.set(MUTE_PATH, 1.0)
    assert len(http.requests) == 1


async def test_datastore_set_failure_does_not_block_the_next_write(datastore, http):
    """A failed write does not start an outage, so the next write is sent."""
    http.responses = [motu.MotuRequestError("down")]
    with pytest.raises(motu.MotuRequestError):
        await datastore.set(MUTE_PATH, 1.0)
    assert await datastore.set(MUTE_PATH, 1.0) == 1.0
    assert len(http.requests) == 2


async def test_datastore_refresh_diffs_and_sends_etags(datastore, http, recorder):
    """The first refresh seeds the local copy without notifying anyone."""
    http.responses = [
        _ok({"a": 1, "b": 2}, "1"),
        _ok({"b": 3}, "2"),
        NOT_MODIFIED,
    ]
    assert await datastore.refresh() == {"a": 1, "b": 2}
    assert recorder.changes == []
    assert await datastore.refresh() == {"b": 3}
    assert await datastore.refresh() is None
    assert [r["etag"] for r in http.requests] == [None, "1", "2"]
    assert datastore.data == {"a": 1, "b": 3}
    assert recorder.changes == [({"b": 3}, "datastore", None)]


async def test_datastore_refresh_after_an_outage_notifies_only_the_changes(
    datastore, http, recorder
):
    """After an outage is handled the ETag is gone, so the next refresh
    fetches the full state, and only what differs from the local copy is passed
    on."""
    http.responses = [
        _ok({"a": 1, "b": 2}, "1"),
        motu.MotuRequestError("down"),
        _ok({"a": 1, "b": 3, "c": 4}, "5"),
    ]
    await datastore.refresh()
    with pytest.raises(motu.MotuRequestError):
        await datastore.refresh()
    await datastore.handle_outage()
    assert await datastore.refresh() == {"b": 3, "c": 4}
    assert [r["etag"] for r in http.requests] == [None, "1", None]
    assert datastore.data == {"a": 1, "b": 3, "c": 4}
    assert recorder.changes == [({"b": 3, "c": 4}, "datastore", None)]


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(_ok({MUTE_PATH: 1.0}, "2"), id="changed"),
        pytest.param(_ok({MUTE_PATH: 0.0}, "2"), id="unchanged"),
        pytest.param(NOT_MODIFIED, id="not-modified"),
    ],
)
async def test_datastore_refresh_after_an_outage_allows_writes_again(
    datastore, http, response
):
    """The first successful refresh after an outage, changed or not, lets
    writes through again."""
    datastore.data = {MUTE_PATH: 0.0}
    await datastore.handle_outage()
    http.responses = [response]
    await datastore.refresh()
    assert await datastore.set(MUTE_PATH, 1.0) == 1.0


async def test_datastore_refresh_failure_raises_and_keeps_the_etag(datastore, http):
    http.responses = [_ok({"a": 1}, "1"), motu.MotuRequestError("down")]
    await datastore.refresh()
    with pytest.raises(motu.MotuRequestError):
        await datastore.refresh()
    assert datastore.etag == "1"
    assert [r["retries"] for r in http.requests] == [0, 0]


# ---------------------------------------------------------------------------
# Meters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("peaks", "idle"),
    [
        pytest.param(None, False, id="no-peaks"),
        pytest.param([], False, id="empty"),
        pytest.param([0, 0], True, id="silent"),
        pytest.param([0, 3], False, id="signal"),
    ],
)
def test_meters_idle(meters, peaks, idle):
    meters.peaks = peaks
    assert meters.idle is idle


async def test_meters_refresh_computes_peaks_and_notifies_after_the_first(
    meters, http, recorder
):
    """The first refresh seeds the meters and computes their peaks, without
    notifying."""
    http.responses = [
        _ok({f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [3, 0]}),
        _ok({f"{METER_PATH}/1": [3, 5]}, "2"),
    ]
    assert await meters.refresh() == {
        f"{METER_PATH}/0": [1, 2],
        f"{METER_PATH}/1": [3, 0],
    }
    assert meters.peaks == [3, 2]
    assert meters.levels == [3, 0]
    assert http.requests[0]["params"] == {
        "meters": METER_PATH,
        "client": meters.client_id,
    }
    assert recorder.changes == []
    diff = await meters.refresh()
    assert diff == {f"{METER_PATH}/1": [3, 5]}
    assert meters.peaks == [3, 5]
    assert meters.levels == [3, 5]
    assert recorder.changes == [(diff, "meters", None)]


@pytest.mark.parametrize(
    ("seed", "update", "passed", "levels", "peaks"),
    [
        pytest.param(
            {f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [3, 0]},
            {f"{METER_PATH}/1": [3, 0]},
            True,
            [3, 0],
            [3, 2],
            id="repeated-frame",
        ),
        pytest.param(
            {f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [3, 0]},
            {
                f"{METER_PATH}/{METER_SLOTS - 1}": [0, 1],
                f"{METER_PATH}/0": [4, 0],
                f"{METER_PATH}/1": [0, 6],
            },
            True,
            [0, 6],
            [4, 6],
            id="batch-across-the-wrap",
        ),
        pytest.param(
            {f"{METER_PATH}/0": [0, 0], f"{METER_PATH}/1": [0, 0]},
            {f"{METER_PATH}/0": [0, 0], f"{METER_PATH}/1": [0, 0]},
            False,
            [0, 0],
            [0, 0],
            id="repeated-silence",
        ),
        pytest.param(
            {f"{METER_PATH}/0": [0, 0], f"{METER_PATH}/1": [0, 0]},
            {f"{METER_PATH}/0": [4, 0], f"{METER_PATH}/1": [0, 0]},
            True,
            [0, 0],
            [4, 0],
            id="batch-ending-silent",
        ),
    ],
)
async def test_meters_refresh_passes_a_frame_unless_idle_and_already_stored(
    meters, http, recorder, seed, update, passed, levels, peaks
):
    """A frame is passed on even when its slot already holds it, unless the
    meters are idle, and the last frame of a batch is the newest."""
    http.responses = [_ok(seed), _ok(update, "2")]
    await meters.refresh()
    assert await meters.refresh() == (update if passed else None)
    assert (meters.levels, meters.peaks) == (levels, peaks)
    assert recorder.changes == ([(update, "meters", None)] if passed else [])


async def test_meters_handle_outage_zeroes_the_levels_and_notifies(
    meters, http, recorder
):
    """The change is every zeroed slot, and levels become the zeros."""
    http.responses = [_ok({f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [3, 0]})]
    await meters.refresh()
    await meters.handle_outage()
    zeroed = {f"{METER_PATH}/0": [0, 0], f"{METER_PATH}/1": [0, 0]}
    assert meters.data == zeroed
    assert (meters.levels, meters.peaks) == ([0, 0], [0, 0])
    assert recorder.changes == [(zeroed, "meters", None)]


async def test_meters_handle_outage_before_any_data_does_not_notify(meters, recorder):
    await meters.handle_outage()
    assert (meters.data, meters.levels, meters.peaks) == ({}, None, None)
    assert recorder.changes == []


async def test_meters_refresh_after_an_outage_restores_the_levels(
    meters, http, recorder
):
    """The full state is passed on as is, so it brings the levels back even
    when the newest slot is silent, as the zeros are."""
    levels = {f"{METER_PATH}/0": [1, 2], f"{METER_PATH}/1": [0, 0]}
    http.responses = [_ok(levels), _ok(levels, "5")]
    await meters.refresh()
    await meters.handle_outage()
    diff = await meters.refresh()
    assert diff == levels
    assert meters.data == diff
    assert meters.peaks == [1, 2]
    assert meters.levels == [0, 0]
    assert recorder.changes[-1] == (diff, "meters", None)
    assert [r["etag"] for r in http.requests] == [None, None]
