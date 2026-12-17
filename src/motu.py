from __future__ import annotations

import asyncio
import json
import logging
import random
import struct
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, override

import aiohttp

from errors import describe_error
from feeds import FEED_DATASTORE, FEED_METERS, ChangeHandler, ChangeHandlers

logger = logging.getLogger(__name__)

# Meter samples are kept in a ring buffer of this many slots, and
# current_index points at the newest one. A sample runs from 0 to METER_SCALE,
# which corresponds to linear gain 0 to 1.
METER_SLOTS = 15
METER_SCALE = 1000

# The MOTU keeps datastore numbers as float32 and serves them rounded to this
# many decimals, so it stores any level below 5e-7 as 0.
DEVICE_DECIMALS = 6


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def dict_diff(d_old: dict, d_new: dict) -> dict:
    """Keys from d_new that are new or different."""
    return {k: v for k, v in d_new.items() if k not in d_old or d_old[k] != v}


def generate_client_id() -> int:
    return random.getrandbits(32)


def device_value(value: Any) -> Any:
    """value as the MOTU stores and serves it.

    Floats become the nearest float32 rounded to DEVICE_DECIMALS, so a written
    27.000161 reads back as 27.00016. Other values are returned unchanged.
    """
    if not isinstance(value, float):
        return value
    try:
        single = struct.unpack("f", struct.pack("f", value))[0]
    except OverflowError:
        return value
    return round(single, DEVICE_DECIMALS)


@dataclass(slots=True)
class _HttpResult:
    """Minimal response shape used by _Endpoint and DataStore. 304 has no body."""

    status_code: int
    reason: str | None
    etag: str | None = None
    _body: Any = None

    def json(self) -> Any:
        return self._body


class MotuRequestError(Exception):
    """A request to the MOTU failed, after its retries. reason says why, as the
    OS message of the OS error that ended the last attempt, such as "Connection
    refused", as the name of the exception class, such as TimeoutError, or as
    an HTTP status, such as "HTTP 500 Internal Server Error". The exception is
    the cause when there is one."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MotuUnreachableError(Exception):
    """A write was skipped because the MOTU is in an outage."""


class HTTPClient:
    """Shared aiohttp session with retries and Motu-oriented defaults."""

    def __init__(
        self,
        *,
        connector_limit: int,
    ) -> None:
        self._connector_limit = connector_limit
        self._session: aiohttp.ClientSession | None = None

    @property
    def started(self) -> bool:
        return self._session is not None and not self._session.closed

    async def start(self) -> None:
        if self.started:
            return
        timeout = aiohttp.ClientTimeout(total=None)
        connector = aiohttp.TCPConnector(
            limit=self._connector_limit,
            ttl_dns_cache=300,
        )
        self._session = aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            # Motu speaks plain HTTP on LAN; keep defaults otherwise.
            raise_for_status=False,
        )
        logger.info("HTTP client session started")

    async def close(self) -> None:
        if self.started:
            await self._session.close()
            logger.info("HTTP client session closed")
        self._session = None

    async def request(
        self,
        url: str,
        *,
        params: dict | None = None,
        etag: str | None = None,
        method: str = "GET",
        data: bytes | str | None = None,
        retries: int | None = None,
        retry_interval: float = 0.0,
        attempt_timeout: float | None = None,
    ) -> _HttpResult:
        """Send a request, retrying failed attempts.

        Returns the result for 200 and 204, and for 304 (not modified, with no
        body). Any other status or a connection error or timeout counts as a
        failed attempt, which is retried up to `retries` times (None retries
        forever) with `retry_interval` seconds between attempts. Retries never
        send the ETag. Raises MotuRequestError when the last attempt fails, and
        without retrying when the client is not started or is closed while
        waiting to retry. Failed attempts are logged at debug only; the caller
        logs a failure that matters.
        """
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if method.upper() == "PATCH":
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        client_timeout = aiohttp.ClientTimeout(total=attempt_timeout)
        attempt = 0

        while True:
            session = self._session
            if session is None or session.closed:
                raise MotuRequestError(
                    "session not started" if attempt == 0 else "session closed"
                )
            attempt += 1
            try:
                async with session.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    data=data,
                    timeout=client_timeout,
                ) as resp:
                    status = resp.status
                    reason_phrase = resp.reason
                    resp_etag = resp.headers.get("ETag")  # case-insensitive

                    if status in (200, 204, 304):
                        body = None
                        if status == 200:
                            body = await resp.json(content_type=None)
                        return _HttpResult(status, reason_phrase, resp_etag, body)
                    reason = f"HTTP {status} {reason_phrase}"
                    error = None
            except (aiohttp.ClientError, TimeoutError) as e:
                reason = describe_error(e)
                error = e
                logger.debug("%s", e)

            logger.debug("Request to %s failed (%s)", url, reason)
            # The MOTU resets its ETag sequence on reboot, so a stale ETag can
            # keep failing. Retry without it to fetch the full state.
            headers.pop("If-None-Match", None)
            if retries is not None and attempt > retries:
                raise MotuRequestError(reason) from error
            await asyncio.sleep(retry_interval)


class _Endpoint:
    """A MOTU HTTP endpoint, long-polled with ETags; keeps a local copy of its data."""

    # Whether every response holds the full state, not only the changes.
    _sends_full_state: bool = False

    def __init__(
        self,
        http: HTTPClient,
        *,
        host: str,
        port: int,
        refresh_timeout: float | None,
        idle_interval: float = 0.0,
    ) -> None:
        """refresh_timeout applies to every refresh() request, None meaning no
        timeout. poll() waits idle_interval seconds between refreshes while
        the endpoint is idle."""
        self.http = http
        self.host = host
        self.port = port
        self.refresh_timeout = refresh_timeout
        self.idle_interval = idle_interval
        self.base_path = ""
        # Names this endpoint's changes in on_change(feed=...).
        self.feed = ""
        self.refresh_params: dict | None = None
        self.etag: str | None = None
        self.client_id: int | None = None
        self.data: dict = {}
        # Set by the first refresh that stores data, so that the local copy is
        # something to compare the next refresh with.
        self._has_baseline = False
        # Set by handle_outage(), cleared by the next successful refresh.
        self._in_outage = False
        self._change_handlers = ChangeHandlers()

    @property
    def idle(self) -> bool:
        return False

    def _url(self) -> str:
        return f"http://{self.host}:{self.port}/{self.base_path}"

    async def refresh(self) -> dict | None:
        """Fetch the changes since the last refresh, in one attempt, and pass
        them to the change handlers. Returns them, or None when nothing
        changed. Raises MotuRequestError when the request fails.

        A response that holds the full state is diffed against the local copy,
        so only what differs from it counts as changed: either the endpoint
        always sends its full state, or the request had no ETag. A response to
        a request with an ETag otherwise holds the changes already.

        The first refresh that stores data is not passed to the change
        handlers: there is nothing to compare it with, and the panel seeds
        itself from the snapshot."""
        params: dict = {}
        if self.refresh_params:
            params.update(self.refresh_params)
        params["client"] = self.client_id

        sent_etag = self.etag
        response = await self.http.request(
            self._url(),
            params=params,
            etag=sent_etag,
            retries=0,
            attempt_timeout=self.refresh_timeout,
        )
        self._in_outage = False
        if response.status_code == 304:
            logger.debug("Not modified: %s", self.base_path)
            return None

        payload = response.json() or {}
        if self._sends_full_state or sent_etag is None:
            data_diff = dict_diff(self.data, payload)
        else:
            data_diff = payload

        etag = response.etag
        if etag:
            self.etag = etag
        else:
            logger.warning(
                "Missing ETag on %s response",
                self.base_path,
            )
        if not data_diff:
            return None
        self.data.update(data_diff)
        logger.debug("Modified: %s -> %s", self.base_path, data_diff)
        data_diff = self._with_derived_changes(data_diff)
        had_baseline = self._has_baseline
        self._has_baseline = True
        if had_baseline:
            await self._change_handlers.on_change(data_diff, feed=self.feed)
        return data_diff

    async def handle_outage(self) -> None:
        """Marks the endpoint as in an outage, until its next successful
        refresh, and drops the ETag, so that the next refresh fetches the full
        state: the MOTU may reboot during an outage, and it resets its ETag
        sequence on reboot."""
        self._in_outage = True
        self.etag = None

    def _with_derived_changes(self, data_diff: dict) -> dict:
        """data_diff, stored in the local copy, with the changes that follow
        from it, such as the meter peaks."""
        return data_diff

    def get(self, path: str) -> Any | None:
        return self.data.get(path)

    async def poll(self) -> None:
        """Refresh until canceled or a refresh raises, which ends the poll with
        that exception for its supervisor to start it again."""
        logger.info("Polling MOTU %s (%s:%s)...", self.base_path, self.host, self.port)
        try:
            while True:
                started = time.perf_counter()
                diff = await self.refresh()
                interval = 0.0 if (diff or not self.idle) else self.idle_interval
                wait = max(0, interval - (time.perf_counter() - started))
                await asyncio.sleep(wait)
        finally:
            logger.info(
                "Stopped polling MOTU %s (%s:%s)",
                self.base_path,
                self.host,
                self.port,
            )

    def add_change_handler(
        self, handler: ChangeHandler, *, feeds: Collection[str] | None = None
    ) -> None:
        self._change_handlers.add(handler, feeds=feeds)


class DataStore(_Endpoint):
    def __init__(
        self,
        http: HTTPClient,
        *,
        host: str,
        port: int,
        refresh_timeout: float | None,
        mutate_timeout: float | None,
        mutate_retries: int | None,
        mutate_retry_interval: float,
    ) -> None:
        super().__init__(http, host=host, port=port, refresh_timeout=refresh_timeout)
        self.mutate_timeout = mutate_timeout
        self.mutate_retries = mutate_retries
        self.mutate_retry_interval = mutate_retry_interval
        self.base_path = "datastore"
        self.feed = FEED_DATASTORE
        self.client_id = generate_client_id()

    async def set(
        self, path: str, value: Any, *, origin: str | None = None
    ) -> Any | None:
        """Write value to path; the stored value, or None if the MOTU answered
        with a status other than 200 and 204, which a write does not expect.
        Raises MotuRequestError, without changing the local copy, when the
        request fails. Raises MotuUnreachableError, without sending anything,
        while in an outage.

        value is first normalized to what the MOTU stores (device_value), and
        that is both sent and kept in the local copy. Our own writes are left
        out of the long poll, so the local copy then matches the device. origin
        is passed on to the change handler for echo suppression.
        """
        if self._in_outage:
            raise MotuUnreachableError("MOTU is unreachable")
        value = device_value(value)
        data = f"json={json.dumps({path: value})}".encode()
        response = await self.http.request(
            self._url(),
            params={"client": self.client_id},
            method="PATCH",
            data=data,
            retries=self.mutate_retries,
            retry_interval=self.mutate_retry_interval,
            attempt_timeout=self.mutate_timeout,
        )
        # 204 has no body, so the sent value is the result. 200 is accepted
        # the same way. request() also returns 304, which a write never expects.
        if response.status_code not in (200, 204):
            return None
        data_diff = {path: value}
        self.data.update(data_diff)
        logger.debug("Modified: %s -> %s", self.base_path, data_diff)
        await self._change_handlers.on_change(data_diff, feed=self.feed, origin=origin)
        return value


class Meters(_Endpoint):
    _sends_full_state = True

    def __init__(
        self,
        http: HTTPClient,
        *,
        host: str,
        port: int,
        refresh_timeout: float | None,
        idle_interval: float,
    ) -> None:
        super().__init__(
            http,
            host=host,
            port=port,
            refresh_timeout=refresh_timeout,
            idle_interval=idle_interval,
        )
        self.base_path = "meters"
        self.feed = FEED_METERS
        self.refresh_params = {"meters": "mix/level"}
        self.client_id = generate_client_id()
        self.current_index: int | None = None

    @property
    def previous_levels(self) -> list | None:
        """Previous meter samples, or None when everything should be sent."""
        if self.current_index is None:
            return None
        return self.get(f"mix/level/{(self.current_index - 1) % METER_SLOTS}")

    @property
    def idle(self) -> bool:
        """True when every peak is 0. False if peaks are not populated yet."""
        peaks = self.data.get("mix/level/peaks")
        if not peaks:
            return False  # not populated yet
        return not any(peaks)

    def _update_peaks(self) -> dict:
        """Peak of each channel across the METER_SLOTS sample slots."""
        filtered_data = {k: v for k, v in self.data.items() if not k.endswith("peaks")}
        if not filtered_data:
            return {}
        peaks = {
            "mix/level/peaks": [
                max(values) for values in zip(*filtered_data.values(), strict=True)
            ]
        }
        self.data.update(peaks)
        logger.debug("Modified: %s -> %s", self.base_path, peaks)
        return peaks

    def _set_current_index(self, data: dict) -> None:
        for key in data:
            if not key.startswith("mix/level/") or key.endswith("peaks"):
                continue
            try:
                self.current_index = int(key.rsplit("/", 1)[-1])
            except ValueError:
                continue
            return

    @override
    async def handle_outage(self) -> None:
        """Also zero every level slot and pass the current sample, with the
        peaks recomputed from the zeros, to the change handlers, so that the
        meters read empty instead of freezing on the last level. The
        next refresh sends the full state, which is diffed against the zeros,
        so it restores the levels."""
        await super().handle_outage()
        if not self.data:
            return
        for path, samples in self.data.items():
            if not path.endswith("/peaks"):
                self.data[path] = [0] * len(samples)
        current = f"mix/level/{self.current_index}"
        diff = self._with_derived_changes({current: self.data[current]})
        await self._change_handlers.on_change(diff, feed=self.feed)

    @override
    def _with_derived_changes(self, data_diff: dict) -> dict:
        self._set_current_index(data_diff)
        data_diff.update(self._update_peaks())
        return data_diff
