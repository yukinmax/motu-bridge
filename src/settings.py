"""Application settings.

Priority, highest first: MOTU_BRIDGE_<KEY> environment variables, the optional
TOML file named by MOTU_BRIDGE_CONFIG, then the defaults below. A missing or
unset config file is skipped.

Conventions: a timeout of 0 disables the timeout, and a retry count of -1
means retry forever. Both are exposed as None on the settings object.
"""

import os
from typing import Annotated, Literal, override

from pydantic import (
    AfterValidator,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

Port = Annotated[int, Field(ge=1, le=65535)]
Brightness = Annotated[int, Field(ge=0, le=8)]
Interval = Annotated[float, Field(ge=0)]  # 0 means no wait
Timeout = Annotated[float, Field(ge=0), AfterValidator(lambda v: v or None)]
Retries = Annotated[int, Field(ge=-1), AfterValidator(lambda v: v if v >= 0 else None)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MOTU_BRIDGE_", extra="forbid", validate_default=True
    )

    # Devices and API
    motu_host: str = "ultralite-avb"
    motu_port: Port = 80
    panel_host: str = "waveboard"
    panel_port: Port = 9923
    api_host: str = "0.0.0.0"  # noqa: S104  # all interfaces, for the container
    api_port: Port = 5000
    log_level: Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"] = "INFO"

    # MOTU HTTP client
    # Applies to every refresh() request, at startup and in the poll loop.
    # The MOTU holds a long-poll for ~10 s.
    motu_refresh_timeout: Timeout = 15
    # Apply to writes only. Refreshes have no retry settings: the MOTU
    # supervisor starts a failed poll again.
    motu_mutate_timeout: Timeout = 2
    motu_mutate_retries: Retries = 0
    motu_mutate_retry_interval: Interval = 10
    motu_connector_limit: Annotated[int, Field(ge=1)] = 10
    meters_idle_interval: Interval = 0.2

    # Panel connection
    # At least 1 s: the wait doubles, so 0 would never back off.
    panel_connect_retry_min_interval: Annotated[float, Field(ge=1)] = 10
    panel_connect_retry_max_interval: Interval = 60
    panel_connect_timeout: Timeout = 10
    panel_send_timeout: Timeout = 1
    panel_wakeup_min_interval: Interval = 10

    # Panel behavior
    panel_delay: Interval = 0.001
    panel_idle_sleep: Annotated[float, Field(gt=0)] = 0.1
    # None: not set, so nothing is sent and the panel keeps its own value.
    panel_sleep_timeout: Annotated[int, Field(ge=0)] | None = None
    panel_sleep_mode: Annotated[int, Field(ge=0, le=1)] | None = None
    panel_sleep_screen_saver: Annotated[int, Field(ge=0, le=3)] | None = None
    # (LEDs, OLEDs). One command sets both, and a missing field means 0.
    panel_brightness: tuple[Brightness, Brightness] | None = None
    panel_dimmed_gain: Annotated[int, Field(ge=0, le=64)] | None = None

    # Server lifecycle
    startup_timeout: Timeout = 60
    shutdown_timeout: Annotated[float, Field(gt=0)] = 5

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value):
        return value.upper() if isinstance(value, str) else value

    @field_validator("panel_connect_retry_max_interval")
    @classmethod
    def _check_panel_connect_retry_max_interval(
        cls, value: float, info: ValidationInfo
    ) -> float:
        # Missing when panel_connect_retry_min_interval itself is invalid.
        interval = info.data.get("panel_connect_retry_min_interval")
        if interval is not None and value < interval:
            raise ValueError(
                f"must be at least panel_connect_retry_min_interval ({interval})"
            )
        return value

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        toml = TomlConfigSettingsSource(
            settings_cls, toml_file=os.environ.get("MOTU_BRIDGE_CONFIG")
        )
        return init_settings, env_settings, toml


try:
    settings = Settings()
except ValidationError as exc:
    raise SystemExit(f"Invalid configuration:\n{exc}") from None
