"""Runtime settings for DroidPilot.

Every setting can be overridden with an environment variable prefixed with
``DROIDPILOT_`` (for example ``DROIDPILOT_ARTIFACT_DIR=/tmp/qa``). This keeps the
MCP server configurable from an agent's ``mcp.json`` ``env`` block without any
config files.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

ENV_PREFIX = "DROIDPILOT_"


class Settings(BaseModel):
    """DroidPilot configuration."""

    # --- Storage -----------------------------------------------------------------
    artifact_dir: Path = Field(
        default=Path("droidpilot_artifacts"),
        description="Root directory for screenshots, reports, crash traces and recordings.",
    )

    # --- ADB ---------------------------------------------------------------------
    adb_host: str = Field(default="127.0.0.1", description="ADB server host.")
    adb_port: int = Field(default=5037, description="ADB server port.")
    default_serial: str | None = Field(default=None, description="Serial used when a tool call does not specify one.")
    command_timeout: float = Field(default=30.0, description="Default shell command timeout (s).")
    install_timeout: float = Field(default=300.0, description="APK install timeout (s).")
    boot_timeout: float = Field(default=300.0, description="Emulator/container boot timeout (s).")

    # --- Perception --------------------------------------------------------------
    use_uiautomator2: bool = Field(
        default=True,
        description="Use the uiautomator2 on-device agent when available (faster, unicode input).",
    )
    screenshot_max_dim: int = Field(default=1280, description="Longest side (px) of images returned to the agent.")
    screenshot_format: Literal["jpeg", "png"] = Field(default="jpeg")
    screenshot_quality: int = Field(default=70, ge=10, le=100, description="JPEG quality.")
    ui_settle_seconds: float = Field(default=0.8, description="Wait after an action before re-reading the screen.")
    include_static_text: bool = Field(default=True, description="Include non-interactive text in the compact UI tree.")

    # --- Diagnostics -------------------------------------------------------------
    logcat_buffer_lines: int = Field(default=5000, description="Logcat ring buffer size (lines).")
    logcat_buffers: str = Field(default="main,system,crash", description="logcat -b buffers.")
    max_recording_seconds: int = Field(default=180, ge=1, le=180)

    # --- Emulators ---------------------------------------------------------------
    android_sdk_root: Path | None = Field(default=None)
    redroid_image: str = Field(default="redroid/redroid:14.0.0-latest")
    redroid_port: int = Field(default=5555)
    redroid_compose_file: Path | None = Field(default=None, description="Override path to docker-compose.redroid.yml.")

    @field_validator("artifact_dir", mode="after")
    @classmethod
    def _expand_artifact_dir(cls, value: Path) -> Path:
        return value.expanduser()

    @classmethod
    def from_env(cls, **overrides: Any) -> Settings:
        """Build settings from ``DROIDPILOT_*`` environment variables plus overrides."""
        values: dict[str, Any] = {}
        for name in cls.model_fields:
            raw = os.environ.get(f"{ENV_PREFIX}{name.upper()}")
            if raw is not None and raw != "":
                values[name] = raw
        # Respect the standard Android SDK variables as a fallback.
        if "android_sdk_root" not in values:
            sdk = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME")
            if sdk:
                values["android_sdk_root"] = sdk
        # ANDROID_SERIAL is the standard adb default-device variable.
        if "default_serial" not in values and os.environ.get("ANDROID_SERIAL"):
            values["default_serial"] = os.environ["ANDROID_SERIAL"]
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls.model_validate(values)

    def ensure_artifact_dir(self) -> Path:
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        return self.artifact_dir


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton."""
    return Settings.from_env()
