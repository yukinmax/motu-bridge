# motu-bridge

[![CI](https://github.com/yukinmax/motu-bridge/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/yukinmax/motu-bridge/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fyukinmax%2Fmotu-bridge%2Fbadges%2Fcoverage.json)](https://github.com/yukinmax/motu-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/yukinmax/motu-bridge)](https://github.com/yukinmax/motu-bridge/releases/latest)
[![License](https://img.shields.io/github/license/yukinmax/motu-bridge)](LICENSE)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/yukinmax/motu-bridge/badge)](https://scorecard.dev/viewer/?uri=github.com/yukinmax/motu-bridge)

A bridge between a [SKAARHOJ](https://www.skaarhoj.com/) RAW control panel and a MOTU AVB audio interface, with a REST API and Prometheus metrics. The panel's faders, buttons, displays and level meters become a physical mixer surface for the interface's monitor mixes.

## Overview

MOTU AVB interfaces expose their mixer state over an HTTP API, and SKAARHOJ panels can be driven over a plain TCP "RAW panel" protocol. motu-bridge connects the two. Moving a fader or pressing a button on the panel changes the MOTU mixer, and changes made on the MOTU side (or through the REST API) are reflected back on the panel's fader positions, button lights, displays and level meters.

It is an asyncio service built on [Quart](https://quart.palletsprojects.com/), served by [Hypercorn](https://hypercorn.readthedocs.io/). The MOTU device is followed with HTTP long-polling through [aiohttp](https://docs.aiohttp.org/), and the panel connection is a TCP socket managed by the application.

## Features

- Two-way sync between the panel and the MOTU mixer: panel input is written to the MOTU datastore, and MOTU changes are pushed to the panel
- Faders control aux send levels through a fader taper that spends most of the fader travel on the -30 dB to +12 dB range
- Mute and solo buttons with lit feedback, plus a monitor override button
- Per-button default send level: pressing the button toggles a send between its default level and unity
- Displays showing the current level in dB
- Level meters with peak hold, in pre-fader or post-fader mode (post-fader meters follow the send level and mute state), updated only when a channel's level or peak changes
- Echo suppression, so a fader position is not sent back to the control that just moved it
- Panel sleep and wake handling: the panel sleep timeout is configured on connect, activity wakes the panel, and the feedback is re-sent, in one write, for the controls that appear in the panel's map after it connects, reconnects or wakes up; live feedback for a control is held until that write, so the feedback appears together on connect and on wake
- Panel connection resilience: TCP keepalive, `TCP_NODELAY`, lost-connection handling, and automatic reconnect with exponential backoff that never gives up
- Panel feedback is batched into as few writes as possible
- REST API for reading and changing every MOTU mixer control, validated against the control specifications published by the interface
- Prometheus HTTP metrics at `/metrics`
- Graceful startup and shutdown: the MOTU session is seeded before the panel connects, the panel connects in the background so an unreachable panel does not hold up the API or MOTU polling, and all loops and connections are closed on shutdown
- Multi-stage Docker build with a small Alpine runtime image that runs as a non-root user

## Architecture

```mermaid
flowchart TB
    Panel["SKAARHOJ RAW panel"] <-->|"TCP, JSON to panel,<br>ASCII from panel"| RP["RawPanel (raw_panel.py)"]
    RP -->|"hardware changes"| MC["MotuController (binding.py)"]
    MC --> MS["MixerService (mixer.py)"]
    MS -->|"PATCH datastore"| DS["DataStore + Meters (motu.py)"]
    DS <-->|"HTTP long-polling"| Motu["MOTU AVB interface"]
    DS -->|"state and meter changes"| PC["PanelController (binding.py)"]
    PC -->|"feedback"| RP
    API["Quart REST API (api.py)"] --> MS
    Prom["Prometheus"] -->|"GET /metrics"| API
```

The application is wired together in `src/api.py`. At startup it opens the shared HTTP session and starts one background task that runs the MOTU supervisor and, once the MOTU supervisor has loaded an initial snapshot of the MOTU datastore and meters, the panel supervisor. Startup waits for that snapshot. The panel supervisor connects to the panel in the background and runs the loops for panel I/O and buffered hardware-change processing while the panel is connected. On shutdown that task stops the loops as soon as the server begins to shut down.

- `RawPanel` owns the TCP connection to the panel. It parses panel messages, debounces hardware changes, handles sleep/wake, and builds the panel's JSON messages.
- `PanelSupervisor` keeps the panel connected and is the only code that connects and disconnects it. It retries a failed connection attempt after a wait that doubles up to a maximum, runs the panel loops while the panel is connected, and closes a lost connection before it connects again. It also closes the connection on shutdown.
- `MotuSupervisor` loads the initial MOTU snapshot and keeps the datastore and meters polled, each in its own loop, so a failure in one never stops the other. A poll that had reached the MOTU before its request failed starts again at once, and other failures are retried every 5 seconds, so startup waits until the MOTU is reachable or `startup_timeout` runs out.
- `DataStore` and `Meters` long-poll the MOTU's `datastore` and `meters` HTTP endpoints using ETags, and keep a local copy of the state. `DataStore` also writes values back to the device.
- `MixerService` reads and writes MOTU mixer controls. It validates values against the control specifications and converts levels between scales. The REST API and the panel share one instance.
- `MotuController` translates panel events into mixer writes and toggles through `MixerService`, so panel input gets the same validation, limits and rounding as the REST API.
- `PanelController` translates MOTU changes into panel feedback: fader positions, button states, display text and meters.
- `settings.py` loads the configuration from environment variables, an optional TOML file and built-in defaults.
- `mappings.py` holds the static tables that bind panel hardware controls (HWC IDs) to MOTU datastore paths, and MOTU paths to panel feedback.

## Project structure

```text
.
├── .github/
│   ├── dependabot.yml             Dependabot config for version and security updates
│   └── workflows/
│       ├── ci.yml                 CI: ruff, pytest with coverage, the Docker image build and the pull request version check
│       ├── dependency-review.yml  Dependency review for pull requests
│       ├── osv-scanner.yml        Checks uv.lock for known vulnerabilities with OSV-Scanner, weekly and on pushes to master that change it
│       ├── osv-scanner-pr.yml     Checks uv.lock for known vulnerabilities with OSV-Scanner on pull requests
│       ├── pr-title.yml           Checks pull request titles against the convention in CONTRIBUTING.md
│       ├── release.yml            release-please release PRs, GitHub Releases, Docker images and the Trivy scan of each new image
│       ├── scorecard.yml          OpenSSF Scorecard analysis, published for the README badge
│       └── trivy.yml              Trivy vulnerability scan of the published image, weekly and after each release
├── .dockerignore                  Files kept out of the Docker build context
├── .gitignore                     Files kept out of Git
├── .release-please-manifest.json  The current released version, kept by release-please
├── CHANGELOG.md                   Release notes, written by release-please
├── CONTRIBUTING.md                Development setup, checks and pull request conventions
├── Dockerfile                     Multi-stage build, runs as a non-root user
├── LICENSE                        GNU Affero General Public License v3.0
├── SECURITY.md                    Security policy and how to report a vulnerability
├── TODO.md                        Roadmap
├── config.example.toml            Commented example configuration file
├── pyproject.toml                 Project metadata and dependencies (uv)
├── release-please-config.json     release-please settings
├── uv.lock                        Locked dependencies
├── src/
│   ├── api.py                     Quart app, REST API, /metrics, startup and shutdown wiring
│   ├── mixer.py                   MOTU mixer controls, value validation and level scale conversion
│   ├── binding.py                 Panel fader and meter tapers, control and feedback maps, change controllers
│   ├── feeds.py                   Change-handler protocol and change feeds shared by the MOTU endpoints, the panel and the controllers
│   ├── mappings.py                HWC to MOTU path control table and MOTU path to panel feedback table
│   ├── motu.py                    Async HTTP client, MOTU datastore and meters long-polling
│   ├── raw_panel.py               SKAARHOJ RAW panel TCP client and message builders
│   ├── supervisors.py             Panel and MOTU supervisors
│   ├── settings.py                Layered settings (environment, TOML file, defaults)
│   └── hypercorn_config.py        Hypercorn settings (bind address, log level, startup timeout, log propagation)
└── tests/                         pytest suite, with a trimmed MOTU datastore as its fixture
```

## Requirements

- A MOTU AVB interface reachable over HTTP on the local network (the code defaults target a MOTU UltraLite-AVB)
- A SKAARHOJ panel with the RAW panel interface enabled, reachable over TCP (port 9923 by default)
- Docker, or Python 3.14+ with [uv](https://docs.astral.sh/uv/)
- Python dependencies (see `pyproject.toml`): aiohttp, hypercorn, prometheus-client, pydantic, pydantic-settings and quart

## Configuration

Settings are layered. In order of priority, highest first:

1. Environment variables named `MOTU_BRIDGE_<KEY>`, for example `MOTU_BRIDGE_API_PORT`
2. An optional [TOML](https://toml.io/) config file, whose path is set with `MOTU_BRIDGE_CONFIG`
3. Built-in defaults

If `MOTU_BRIDGE_CONFIG` is unset, or the file does not exist, the file layer is skipped. [`config.example.toml`](config.example.toml) lists every key with its default and a comment. Settings are validated at startup, and an invalid value stops the application with a message naming the setting.

Conventions used by the settings:

- A timeout of `0` means no timeout
- A retry count of `-1` means retry forever, and `0` means do not retry
- Intervals are in seconds, and `0` means no wait

### Devices and API

| Environment variable | TOML key | Default | Description |
| --- | --- | --- | --- |
| `MOTU_BRIDGE_MOTU_HOST` | `motu_host` | `ultralite-avb` | MOTU interface host name or IP address |
| `MOTU_BRIDGE_MOTU_PORT` | `motu_port` | `80` | MOTU interface HTTP port |
| `MOTU_BRIDGE_PANEL_HOST` | `panel_host` | `waveboard` | SKAARHOJ panel host name or IP address |
| `MOTU_BRIDGE_PANEL_PORT` | `panel_port` | `9923` | Panel TCP port |
| `MOTU_BRIDGE_API_HOST` | `api_host` | `127.0.0.1` | Address the REST API listens on |
| `MOTU_BRIDGE_API_PORT` | `api_port` | `5000` | Port the REST API listens on |
| `MOTU_BRIDGE_LOG_LEVEL` | `log_level` | `INFO` | `CRITICAL`, `ERROR`, `WARNING`, `INFO` or `DEBUG` (case-insensitive) |

### MOTU connection

| Environment variable | TOML key | Default | Description |
| --- | --- | --- | --- |
| `MOTU_BRIDGE_MOTU_REFRESH_TIMEOUT` | `motu_refresh_timeout` | `15` | Seconds to wait for each refresh request to the MOTU, at startup and in the polling loop. The MOTU holds a long-poll request for about 10 seconds. `0` waits indefinitely. |
| `MOTU_BRIDGE_MOTU_MUTATE_TIMEOUT` | `motu_mutate_timeout` | `2` | Seconds to wait for a write to the MOTU to complete. `0` waits indefinitely. |
| `MOTU_BRIDGE_MOTU_MUTATE_RETRIES` | `motu_mutate_retries` | `0` | Retries for a failed write to the MOTU. `0` does not retry, and `-1` retries forever. |
| `MOTU_BRIDGE_MOTU_MUTATE_RETRY_INTERVAL` | `motu_mutate_retry_interval` | `10` | Seconds between retries of a failed write to the MOTU |
| `MOTU_BRIDGE_MOTU_CONNECTOR_LIMIT` | `motu_connector_limit` | `10` | Maximum simultaneous HTTP connections to the MOTU |
| `MOTU_BRIDGE_METERS_IDLE_INTERVAL` | `meters_idle_interval` | `0.2` | Seconds between meter polls while all meters are silent |

### Panel connection

| Environment variable | TOML key | Default | Description |
| --- | --- | --- | --- |
| `MOTU_BRIDGE_PANEL_CONNECT_RETRY_MIN_INTERVAL` | `panel_connect_retry_min_interval` | `10` | Seconds to wait after the first failed connection attempt, at least `1`. Each further failure doubles the wait, up to `panel_connect_retry_max_interval`. |
| `MOTU_BRIDGE_PANEL_CONNECT_RETRY_MAX_INTERVAL` | `panel_connect_retry_max_interval` | `60` | Longest wait in seconds between connection attempts. Must be at least `panel_connect_retry_min_interval`. |
| `MOTU_BRIDGE_PANEL_CONNECT_TIMEOUT` | `panel_connect_timeout` | `10` | Seconds to wait for each connection attempt. `0` waits indefinitely. |
| `MOTU_BRIDGE_PANEL_SEND_TIMEOUT` | `panel_send_timeout` | `1` | Seconds to wait for a message to be written to the panel. `0` waits indefinitely. |
| `MOTU_BRIDGE_PANEL_WAKEUP_MIN_INTERVAL` | `panel_wakeup_min_interval` | `10` | Minimum seconds between wake-up commands sent to the panel |

The application connects to the panel in the background and reconnects whenever the connection is down, with no retry limit, so a panel that is switched on later is picked up without a restart. Startup does not wait for the panel. The wait between attempts starts over when a connection that was ready is lost, and that connection is retried at once. A connection lost before it is ready, or one that ends because a panel loop failed, counts as a failed attempt and keeps backing off.

### Panel behavior

| Environment variable | TOML key | Default | Description |
| --- | --- | --- | --- |
| `MOTU_BRIDGE_PANEL_DELAY` | `panel_delay` | `0.001` | Seconds a hardware change is buffered before it is processed |
| `MOTU_BRIDGE_PANEL_IDLE_SLEEP` | `panel_idle_sleep` | `0.1` | Seconds to wait between checks when no hardware changes are buffered (greater than `0`) |
| `MOTU_BRIDGE_PANEL_SLEEP_TIMEOUT` | `panel_sleep_timeout` | `None` | Panel sleep timeout in seconds. `0` disables sleep. When the panel reports its sleep timeout and it differs from this setting, the bridge sets it. When unset, nothing is sent and the panel keeps its own value. |
| `MOTU_BRIDGE_PANEL_SLEEP_MODE` | `panel_sleep_mode` | `None` | `0` animates the panel LEDs while asleep, `1` turns the buttons off. When unset, nothing is sent and the panel keeps its own value. |
| `MOTU_BRIDGE_PANEL_SLEEP_SCREEN_SAVER` | `panel_sleep_screen_saver` | `None` | Screen saver while asleep: `0` wake up on key press, `1` Sheep And Goats, `2` Save The Oleds, `3` Just Dimmed. When unset, nothing is sent and the panel keeps its own value. |
| `MOTU_BRIDGE_PANEL_BRIGHTNESS` | `panel_brightness` | `None` | LED and OLED brightness as `[LEDs, OLEDs]` (0-8 each), e.g. `[4, 2]`. One command sets both. Sent only when set; otherwise the panel keeps its own values. |
| `MOTU_BRIDGE_PANEL_DIMMED_GAIN` | `panel_dimmed_gain` | `None` | Gain used while the panel is dimmed (0-64, where 64 is full gain and `0` resets to the panel defaults). When unset, nothing is sent and the panel keeps its own value. |

### Server

| Environment variable | TOML key | Default | Description |
| --- | --- | --- | --- |
| `MOTU_BRIDGE_STARTUP_TIMEOUT` | `startup_timeout` | `60` | Seconds the server waits for application startup to finish. `0` waits indefinitely. |
| `MOTU_BRIDGE_SHUTDOWN_TIMEOUT` | `shutdown_timeout` | `5` | Upper bound, in seconds, on stopping the background loops at shutdown (greater than `0`) |

Hypercorn is configured through `src/hypercorn_config.py` (`--config file:hypercorn_config.py`) and must be started with `python -m hypercorn` from the `src` directory so the settings module is importable. It takes the bind address, startup timeout and log level from the settings above, and propagates Hypercorn's loggers to the application's log output. A `--bind` option on the Hypercorn command line takes precedence over `MOTU_BRIDGE_API_HOST` and `MOTU_BRIDGE_API_PORT`.

### Panel layout

The panel layout is defined by two tables in `src/mappings.py`: `control_map` maps panel hardware controls to MOTU datastore paths (with an optional `default_level_db` and `override_index`; an optional `role` of `level`, `mute`, `solo` or `monitor_override` overrides the role inferred from the path's last segment), and `feedback_map` maps MOTU paths back to the panel's buttons, faders, displays and meters (`hwcid`, `mode`, `color`, `text`, `channels`, `pre_fader`, `fader_path`, `mute_path` and `audio_meter`).

## Running

### Docker

Release images for linux/amd64 and linux/arm64 are published to `ghcr.io/yukinmax/motu-bridge`, tagged `X.Y.Z`, `X.Y` and `latest`. [Verifying the image](#verifying-the-image) shows how to check one. To build the image yourself instead:

```bash
docker build -t motu-bridge .
docker run --rm -p 5000:5000 \
  -e MOTU_BRIDGE_MOTU_HOST=motu.example.local \
  -e MOTU_BRIDGE_PANEL_HOST=panel.example.local \
  motu-bridge
```

The container runs Hypercorn as `python -m hypercorn api:app --config file:hypercorn_config.py` under a non-root user (UID 8888) and exposes port 5000, the default `MOTU_BRIDGE_API_PORT`. If you change the API port, publish that port instead. The MOTU interface and the panel must be reachable from the container.

The image sets `MOTU_BRIDGE_API_HOST=0.0.0.0`, so the API listens on all interfaces inside the container and can be reached through a published port. To limit exposure, publish the port on one host address, for example `-p 192.168.1.10:5000:5000`. With `network_mode: host`, set `MOTU_BRIDGE_API_HOST` to the LAN address instead. Because it is set in the image, it overrides `api_host` in a config file, so change it with `-e MOTU_BRIDGE_API_HOST=...`.

To use a config file, mount it into the container and point `MOTU_BRIDGE_CONFIG` at it:

```bash
cp config.example.toml config.toml   # edit as needed
docker run --rm -p 5000:5000 \
  -v "$PWD/config.toml:/config/config.toml:ro" \
  -e MOTU_BRIDGE_CONFIG=/config/config.toml \
  motu-bridge
```

The file must be readable by the container user (UID 8888). Environment variables passed with `-e` still override values from the file.

Bare host names such as the default `ultralite-avb` and `waveboard` can resolve on the Docker host but not inside the container. Docker cannot use the host's systemd-resolved stub (`127.0.0.53`), so it falls back to the upstream DNS servers, which often do not include the host's DNS search domain. Compose networks use Docker's embedded DNS (`127.0.0.11`). If the names do not resolve in the container, either:

- Use fully qualified host names (or IP addresses) in `MOTU_BRIDGE_MOTU_HOST` and `MOTU_BRIDGE_PANEL_HOST`, or in the `motu_host` and `panel_host` keys of the config file
- Add the search domain to the container with `dns_search` in the Compose service (`--dns-search` with `docker run`)

```yaml
services:
  motu-bridge:
    dns_search:
      - example.lan
```

### Local

```bash
uv sync
cd src
uv run python -m hypercorn api:app --config file:hypercorn_config.py
```

The API listens on `127.0.0.1:5000` unless configured otherwise. For example, to listen on all interfaces and use a config file:

```bash
MOTU_BRIDGE_CONFIG=../config.toml MOTU_BRIDGE_API_HOST=0.0.0.0 uv run python -m hypercorn api:app --config file:hypercorn_config.py
```

Then open <http://127.0.0.1:5000/>.

## REST API

The mixer API mirrors the MOTU datastore: the URL path after `/api/v1/motu/mix/` is the datastore path after `mix/`, for example `chan/0/matrix/mute`, `chan/0/matrix/aux/0/send`, `chan/0/eq/mid1/gain` or `reverb/0/reverb/predelay`. `GET` reads a value. `PUT` sets it, with the new value, and for levels optionally its `scale`, as a JSON object in the request body (`Content-Type: application/json`). `POST` toggles an on/off control and takes no body. Every response under `/api/` is JSON, errors included.

| Method | Path | Body | Response |
| --- | --- | --- | --- |
| `GET` | `/` | | Landing page (HTML) |
| `GET` | `/api/v1/motu/mix/<path>?scale=<scale>` | | `{"value": 0.5, "scale": "linear"}` |
| `PUT` | `/api/v1/motu/mix/<path>?scale=<scale>` | `{"value": -20, "scale": "db"}` | `{"value": -20.0, "scale": "db"}` with the value that was applied |
| `POST` | `/api/v1/motu/mix/<path>` | none | `{"value": true}` with the new state after toggling |

Each control is validated against the specification the MOTU publishes for it under `mix/ctrls`:

- On/off controls such as `matrix/mute`, `matrix/solo` or `eq/mid1/enable` take `true` or `false`, and are the only controls `POST` can toggle
- Numeric controls such as `eq/mid1/gain` (dB), `eq/mid1/freq` (Hz) or `comp/attack` (ms) take a number within the control's range
- Choice controls such as `comp/peak` or `eq/lowshelf/mode` take the number of one of the choices
- Levels such as `matrix/fader`, sends such as `matrix/aux/<aux>/send`, `gate/threshold` and `talkback/dim` take a number on the scale given by the body's `scale`
- Values without a specification, such as `config/format`, can be read but not changed

Levels can be read and written on any of these scales:

- `linear` (default): linear gain, the MOTU's native value
- `db`: decibels
- `fader`: the panel's fader position, from 0 to 1000

The `scale` field in a `PUT` body sets the scale of `value`. The optional `scale` query parameter sets the scale of the response, and defaults to the body's `scale` on `PUT`. Both apply to levels only.

Level responses include the `scale` of `value`. Numeric control responses include the control's `unit`, such as `Hz` or `ms`, or `null` when it has none. On/off and choice controls return only `value`.

A `PUT` response carries the value as the MOTU stores it, in single precision rounded to six decimal places, so it matches what a later `GET` returns: `27.000161` is stored as `27.00016`.

When setting a level, the value is limited to the control's maximum, which is 4.0 linear (about +12 dB) for faders and sends, and rounded to the MOTU's resolution of six decimal places, so the lowest level above silence is -120 dB. A level of 0 is silence, which is minus infinity in dB. JSON has no infinity, so on the `db` scale silence is `null`, both in responses and when setting a level. On the `fader` scale silence is `0`.

Errors are returned as JSON of the form `{"error": "description"}` with one of these status codes:

- `400`: an invalid value or `scale`, a `scale` in the query or body on a control that is not a level, a change to a read-only value, a `POST` to a control that is not on/off, or a request body that is not a JSON object with a `value` field
- `404`: the MOTU has no value at the requested path, or the URL does not exist
- `405`: the HTTP method is not supported for the URL
- `502`: the MOTU did not accept a change
- `503`: the MOTU data has not been loaded yet, or the MOTU is unreachable and a change is skipped

For example:

```bash
curl http://127.0.0.1:5000/api/v1/motu/mix/chan/0/matrix/mute
curl -X PUT http://127.0.0.1:5000/api/v1/motu/mix/chan/0/matrix/mute -H 'Content-Type: application/json' -d '{"value": true}'
curl -X POST http://127.0.0.1:5000/api/v1/motu/mix/chan/0/matrix/mute
curl "http://127.0.0.1:5000/api/v1/motu/mix/chan/0/matrix/aux/0/send?scale=db"
curl -X PUT http://127.0.0.1:5000/api/v1/motu/mix/chan/0/matrix/aux/0/send -H 'Content-Type: application/json' -d '{"value": -10, "scale": "db"}'
curl -X PUT "http://127.0.0.1:5000/api/v1/motu/mix/chan/0/matrix/aux/0/send?scale=fader" -H 'Content-Type: application/json' -d '{"value": -10, "scale": "db"}'
curl -X PUT http://127.0.0.1:5000/api/v1/motu/mix/chan/0/eq/mid1/gain -H 'Content-Type: application/json' -d '{"value": 3.5}'
```

## Metrics

Prometheus metrics are exposed at `GET /metrics` by [prometheus_client](https://github.com/prometheus/client_python). `http_requests_total` counts the HTTP requests served, labeled by `method`, `path` and `status`. `path` is the route template, or `unmatched` when no route matches, and requests to `/metrics` itself are not counted. The default Python runtime and process metrics are included as well.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, the checks CI runs and the pull request conventions.

## Releases

Releases are automated with [release-please](https://github.com/googleapis/release-please) from the Conventional Commits titles of squash-merged pull requests, described in [CONTRIBUTING.md](CONTRIBUTING.md). Until 1.0, `feat` and breaking changes bump the minor version, `fix`, `perf`, `docs` and `revert` bump the patch version, and the other types don't trigger a release.

release-please keeps a release pull request open that bumps the version in `pyproject.toml` and `uv.lock` and adds the changes to [CHANGELOG.md](CHANGELOG.md). Merging it tags the release as `vX.Y.Z`, creates a GitHub Release and publishes the Docker image to `ghcr.io/yukinmax/motu-bridge` with a build provenance attestation and an SBOM. The release notes end with the image tags, its digest and the `gh attestation verify` command for it.

### Verifying the image

Each release image comes with a build provenance attestation from GitHub and an SBOM. The release notes list the image digest, which identifies the exact image:

```bash
docker pull ghcr.io/yukinmax/motu-bridge@sha256:<digest>
```

To check that an image was built by this repository's release workflow, use the [GitHub CLI](https://cli.github.com/), signed in with `gh auth login`:

```bash
gh attestation verify oci://ghcr.io/yukinmax/motu-bridge:X.Y.Z --owner yukinmax
```

The image can be named by its digest instead of the tag, and `--repo yukinmax/motu-bridge` pins the repository instead of the owner.

The SBOM lists the packages in the image for each platform. GitHub signs the SBOM of each platform too, so it can be verified the same way:

```bash
gh attestation verify oci://ghcr.io/yukinmax/motu-bridge:X.Y.Z --owner yukinmax --predicate-type https://spdx.dev/Document/v2.3
```

The SBOM is also stored in the image index, so Docker can print it without signing in:

```bash
docker buildx imagetools inspect ghcr.io/yukinmax/motu-bridge:X.Y.Z --format '{{ json .SBOM }}'
```

With `.Provenance` instead of `.SBOM`, the same command prints BuildKit's record of the build.

## Roadmap

Planned and completed work is tracked in [TODO.md](TODO.md).

## Security

Report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## License

Copyright (C) 2020-present Maxim Yukin

This project is licensed under the GNU Affero General Public License v3.0. See [LICENSE](LICENSE) for the full text. If you run a modified version as a network service, you must offer its source code to the users of that service.
