"""The settings, and the README table and example config that document them."""

import re
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from settings import Settings

pytestmark = pytest.mark.usefixtures("no_settings_environment")

ROOT = Path(__file__).parent.parent
EXAMPLE_CONFIG = tomllib.loads((ROOT / "config.example.toml").read_text())
# README table rows: | `MOTU_BRIDGE_KEY` | `key` | `default` | description |
README_ROWS = re.findall(
    r"^\| `(MOTU_BRIDGE_\w+)` \| `(\w+)` \| `([^`]*)` \|",
    (ROOT / "README.md").read_text(),
    flags=re.MULTILINE,
)
# What each field is set to when nothing sets it, before validation turns 0 and
# -1 into None.
DEFAULTS = {name: field.default for name, field in Settings.model_fields.items()}


def use_config(monkeypatch, path: Path) -> None:
    monkeypatch.setenv("MOTU_BRIDGE_CONFIG", str(path))


def test_readme_documents_every_setting():
    assert sorted(key for _, key, _ in README_ROWS) == sorted(DEFAULTS)


@pytest.mark.parametrize(("variable", "key", "documented"), README_ROWS)
def test_readme_row_matches_the_setting(variable, key, documented):
    assert variable == f"MOTU_BRIDGE_{key.upper()}"
    default = DEFAULTS[key]
    assert documented == (default if isinstance(default, str) else str(default))


def test_example_config_sets_every_setting_to_its_default():
    # Settings that default to None are not set, so the example config leaves
    # them out.
    assert {k: v for k, v in DEFAULTS.items() if v is not None} == EXAMPLE_CONFIG


def test_example_config_loads(monkeypatch):
    defaults = Settings()
    use_config(monkeypatch, ROOT / "config.example.toml")
    assert Settings() == defaults


@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param("motu_port", 0, id="port-zero"),
        pytest.param("panel_port", 65536, id="port-too-high"),
        pytest.param("log_level", "LOUD", id="unknown-log-level"),
        pytest.param("motu_mutate_retry_interval", -1, id="negative-interval"),
        pytest.param("motu_refresh_timeout", -1, id="negative-timeout"),
        pytest.param("motu_mutate_retries", -2, id="retries-below-minus-one"),
        pytest.param("shutdown_timeout", 0, id="shutdown-timeout-zero"),
        pytest.param(
            "panel_connect_retry_min_interval",
            0,
            id="panel-connect-retry-min-interval-zero",
        ),
        pytest.param(
            "panel_connect_retry_min_interval",
            0.5,
            id="panel-connect-retry-min-interval-below-one-second",
        ),
        pytest.param(
            "panel_connect_retry_max_interval",
            9,
            id="panel-connect-retry-max-interval-below-the-interval",
        ),
        pytest.param("panel_brightness", [9, 6], id="panel-brightness-leds-above-8"),
        pytest.param("panel_brightness", [8, -1], id="panel-brightness-oleds-below-0"),
        pytest.param("panel_brightness", [8], id="panel-brightness-one-value"),
    ],
)
def test_invalid_values_are_rejected(key, value):
    with pytest.raises(ValidationError, match=key):
        Settings(**{key: value})


def test_panel_connect_retry_max_interval_may_equal_the_interval():
    settings = Settings(
        panel_connect_retry_min_interval=30, panel_connect_retry_max_interval=30
    )
    assert settings.panel_connect_retry_max_interval == 30


def test_panel_connect_retry_min_interval_may_be_one_second():
    settings = Settings(panel_connect_retry_min_interval=1)
    assert settings.panel_connect_retry_min_interval == 1


def test_zero_timeout_and_minus_one_retries_mean_none():
    settings = Settings(motu_refresh_timeout=0, motu_mutate_retries=-1)
    assert (settings.motu_refresh_timeout, settings.motu_mutate_retries) == (
        None,
        None,
    )


def test_log_level_is_case_insensitive():
    assert Settings(log_level="debug").log_level == "DEBUG"


def test_environment_overrides_the_config_file(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("api_port = 6000\nmotu_port = 81\n")
    use_config(monkeypatch, config)
    monkeypatch.setenv("MOTU_BRIDGE_API_PORT", "7000")
    settings = Settings()
    assert (settings.api_port, settings.motu_port) == (7000, 81)


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("no_such_setting", id="unknown"),
        pytest.param("panel_connect_retries", id="retired-panel-connect-retries"),
        pytest.param(
            "panel_connect_retry_interval",
            id="renamed-panel-connect-retry-interval",
        ),
        pytest.param("motu_refresh_retries", id="retired-motu-refresh-retries"),
        pytest.param("motu_retry_interval", id="renamed-motu-retry-interval"),
    ],
)
def test_unknown_key_in_the_config_file_is_rejected(monkeypatch, tmp_path, key):
    config = tmp_path / "config.toml"
    config.write_text(f"{key} = 1\n")
    use_config(monkeypatch, config)
    with pytest.raises(ValidationError, match=key):
        Settings()
