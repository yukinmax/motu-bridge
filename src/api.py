import asyncio
import logging
import math
from collections.abc import Coroutine
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from quart import Quart, Response, request
from werkzeug.exceptions import BadRequest, HTTPException

import binding
import mappings
import mixer
import motu
import raw_panel
import supervisors
from feeds import FEED_DATASTORE, FEED_METERS, FEED_PANEL_EVENTS, FEED_PANEL_MAP
from settings import settings

METRICS_ROUTE = "/metrics"
MIX_ROUTE = "/api/v1/motu/mix/<path:path>"
# path label of requests that match no route.
UNMATCHED_PATH = "unmatched"
# REST API status for each MixerError.
ERROR_STATUS: dict[type[mixer.MixerError], int] = {
    mixer.NotLoaded: 503,
    mixer.Unavailable: 503,
    mixer.NotFound: 404,
    mixer.Rejected: 502,
    mixer.ReadOnly: 400,
    mixer.InvalidValue: 400,
    mixer.NotToggleable: 400,
}
HTTP_REQUESTS = Counter(
    "http_requests",
    "HTTP requests served, by method, route and status.",
    ["method", "path", "status"],
)

logging.basicConfig(
    level=settings.log_level,
    format="%(levelname)s [%(name)s] %(message)s",
)

logger = logging.getLogger(__name__)
if settings.log_level != "INFO":
    logger.log(
        logging.getLevelNamesMapping()[settings.log_level],
        "Log level set to %s",
        settings.log_level,
    )

app = Quart("MOTU API")
app.config["BACKGROUND_TASK_SHUTDOWN_TIMEOUT"] = settings.shutdown_timeout
motu_http_client = motu.HTTPClient(connector_limit=settings.motu_connector_limit)
motu_ds = motu.DataStore(
    motu_http_client,
    host=settings.motu_host,
    port=settings.motu_port,
    refresh_timeout=settings.motu_refresh_timeout,
    mutate_timeout=settings.motu_mutate_timeout,
    mutate_retries=settings.motu_mutate_retries,
    mutate_retry_interval=settings.motu_mutate_retry_interval,
)
motu_ms = motu.Meters(
    motu_http_client,
    host=settings.motu_host,
    port=settings.motu_port,
    refresh_timeout=settings.motu_refresh_timeout,
    idle_interval=settings.meters_idle_interval,
)
motu_supervisor = supervisors.MotuSupervisor(motu_ds, motu_ms)
skaarhoj_panel = raw_panel.RawPanel(
    host=settings.panel_host,
    port=settings.panel_port,
    delay=settings.panel_delay,
    idle_sleep=settings.panel_idle_sleep,
    sleep_timeout=settings.panel_sleep_timeout,
    sleep_mode=settings.panel_sleep_mode,
    sleep_screen_saver=settings.panel_sleep_screen_saver,
    panel_brightness=settings.panel_brightness,
    panel_dimmed_gain=settings.panel_dimmed_gain,
    connect_timeout=settings.panel_connect_timeout,
    send_timeout=settings.panel_send_timeout,
    wakeup_min_interval=settings.panel_wakeup_min_interval,
)
panel_supervisor = supervisors.PanelSupervisor(
    skaarhoj_panel,
    min_retry_interval=settings.panel_connect_retry_min_interval,
    max_retry_interval=settings.panel_connect_retry_max_interval,
)

# Shared by the REST API and the panel.
mixer_service = mixer.MixerService(motu_ds, scales=binding.FADER_SCALES)

control_map = binding.ControlMap.from_raw(mappings.control_map)
feedback_map = binding.FeedbackMap.from_raw(mappings.feedback_map)

motu_controller = binding.MotuController(control_map, mixer_service)
panel_controller = binding.PanelController(
    feedback_map,
    panel=skaarhoj_panel,
    datastore=motu_ds,
    meters=motu_ms,
    fader_scale=binding.FADER_TAPER_SCALE,
    meter_scale=binding.METER_TAPER_SCALE,
)

skaarhoj_panel.add_change_handler(motu_controller, feeds={FEED_PANEL_EVENTS})
skaarhoj_panel.add_change_handler(panel_controller, feeds={FEED_PANEL_MAP})
motu_ds.add_change_handler(panel_controller, feeds={FEED_DATASTORE})
motu_ms.add_change_handler(panel_controller, feeds={FEED_METERS})


def _log_loop_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("Background loop %s failed", task.get_name(), exc_info=error)


def _start_loop(coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task:
    loop = asyncio.create_task(coro, name=name)
    loop.add_done_callback(_log_loop_failure)
    return loop


async def run_loops() -> None:
    """Run the MOTU and panel supervisors until the app shuts down.

    The MOTU supervisor syncs and polls the MOTU, and startup waits until it
    has synced. The panel supervisor starts after that, so the panel gets the
    MOTU state from the start. It connects the panel in the background and runs
    the panel loops while it is connected, so startup does not wait for the
    panel. It closes the panel connection when it is canceled.

    Quart waits for its background tasks to end before it runs after_serving,
    so loops stopped there would always run out the shutdown timeout. This task
    owns them instead, and ends them as soon as Quart sets shutdown_event.
    """
    loops = [_start_loop(motu_supervisor.run(), "MOTU supervisor")]
    try:
        await motu_supervisor.wait_synced()
        loops.append(_start_loop(panel_supervisor.run(), "panel supervisor"))
        await app.shutdown_event.wait()
    finally:
        for loop in loops:
            loop.cancel()
        await asyncio.gather(*loops, return_exceptions=True)


@app.before_serving
async def startup() -> None:
    await motu_http_client.start()
    app.add_background_task(run_loops)
    await motu_supervisor.wait_synced()
    logger.info("Initial data refresh has completed")


@app.after_serving
async def shutdown() -> None:
    logger.info("Shutting down...")
    await motu_http_client.close()
    logger.info("Shutdown complete")


@app.route("/", methods=["GET"])
async def home() -> str:
    return "<h1>MOTU API</h1>"


@app.route(METRICS_ROUTE, methods=["GET"])
async def metrics() -> Response:
    """Return the metrics of the default registry in the text format."""
    return Response(generate_latest(), content_type=CONTENT_TYPE_LATEST)


@app.after_request
async def count_http_request(response: Response) -> Response:
    """Count the response, except for /metrics, and return it unchanged."""
    rule = request.url_rule
    if rule is not None and rule.rule == METRICS_ROUTE:
        return response
    HTTP_REQUESTS.labels(
        method=request.method,
        path=UNMATCHED_PATH if rule is None else rule.rule,
        status=str(response.status_code),
    ).inc()
    return response


@app.errorhandler(HTTPException)
async def handle_http_exception(
    error: HTTPException,
) -> HTTPException | tuple[dict, int, dict]:
    """Return Quart's own errors (404, 405, 500...) as JSON under /api/."""
    if not request.path.startswith("/api/"):
        return error
    headers = {
        name: value
        for name, value in error.get_headers()
        if name.lower() not in ("content-type", "content-length")
    }
    return {"error": error.description}, error.code or 500, headers


# ---------------------------------------------------------------------------
# MOTU mixer
# ---------------------------------------------------------------------------


@app.errorhandler(mixer.MixerError)
async def handle_mixer_error(error: mixer.MixerError) -> tuple[dict, int]:
    return {"error": str(error)}, ERROR_STATUS.get(type(error), 500)


def _from_json(value: object) -> object:
    """JSON has no infinity: null is silence (-inf dB).

    Infinity and NaN, which the JSON parser also accepts, are not valid JSON.
    """
    if value is None:
        return -math.inf
    if isinstance(value, float) and not math.isfinite(value):
        raise BadRequest("'value' must be a finite number")
    return value


def _to_json(value: object) -> object:
    """JSON has no infinity: silence (-inf dB) is null."""
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _response(reading: mixer.Reading) -> dict:
    return {"value": _to_json(reading.value), **reading.meta}


async def _body() -> dict:
    body = await request.get_json(silent=True)
    if not isinstance(body, dict):
        raise BadRequest(
            "Request body must be a JSON object (Content-Type: application/json)"
        )
    if "value" not in body:
        raise BadRequest("Missing field 'value'")
    return body


@app.route(MIX_ROUTE, methods=["GET"])
async def mix_get(path: str) -> dict:
    return _response(mixer_service.read(f"mix/{path}", request.args.get("scale")))


@app.route(MIX_ROUTE, methods=["PUT"])
async def mix_put(path: str) -> dict:
    body = await _body()
    return _response(
        await mixer_service.write(
            f"mix/{path}",
            _from_json(body["value"]),
            body.get("scale"),
            request.args.get("scale"),
        )
    )


@app.route(MIX_ROUTE, methods=["POST"])
async def mix_toggle(path: str) -> dict:
    return _response(await mixer_service.toggle(f"mix/{path}"))


if __name__ == "__main__":
    app.run(host=settings.api_host, port=settings.api_port)
