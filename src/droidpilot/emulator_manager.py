"""Lifecycle for local Android SDK emulators (AVD) and Redroid Docker containers."""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from droidpilot.adb_manager import AdbManager, DroidPilotError, adb_binary
from droidpilot.config import Settings, get_settings
from droidpilot.models import DeviceInfo

log = logging.getLogger(__name__)

_AVD_NAME_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
_IS_WINDOWS = platform.system() == "Windows"

# Redroid tags known to work; the compose file reads REDROID_IMAGE.
REDROID_IMAGES: dict[str, str] = {
    "11": "redroid/redroid:11.0.0-latest",
    "12": "redroid/redroid:12.0.0_64only-latest",
    "13": "redroid/redroid:13.0.0-latest",
    "14": "redroid/redroid:14.0.0-latest",
}


def default_sdk_candidates() -> list[Path]:
    home = Path.home()
    candidates = [home / "Android" / "Sdk", home / "Library" / "Android" / "sdk", Path("/opt/android-sdk")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.insert(0, Path(local) / "Android" / "Sdk")
    return candidates


def _exe(path: Path) -> Path:
    if not _IS_WINDOWS:
        return path
    for suffix in (".exe", ".bat", ".cmd"):
        candidate = path.with_suffix(suffix)
        if candidate.exists():
            return candidate
    return path


class EmulatorManager:
    """Boot/stop AVDs and Redroid containers, then hand them to :class:`AdbManager`."""

    def __init__(self, adb: AdbManager, settings: Settings | None = None) -> None:
        self.adb = adb
        self.settings = settings or get_settings()
        self._processes: dict[str, subprocess.Popen[bytes]] = {}

    # ------------------------------------------------------------------ SDK

    def sdk_root(self) -> Path | None:
        if self.settings.android_sdk_root and self.settings.android_sdk_root.exists():
            return self.settings.android_sdk_root
        for candidate in default_sdk_candidates():
            if candidate.exists():
                return candidate
        return None

    def tool(self, name: str) -> Path | None:
        """Locate an SDK tool: ``emulator``, ``avdmanager`` or ``sdkmanager``."""
        root = self.sdk_root()
        if root:
            rel = {
                "emulator": ["emulator/emulator"],
                "avdmanager": ["cmdline-tools/latest/bin/avdmanager", "tools/bin/avdmanager"],
                "sdkmanager": ["cmdline-tools/latest/bin/sdkmanager", "tools/bin/sdkmanager"],
            }.get(name, [])
            for r in rel:
                candidate = _exe(root / r)
                if candidate.exists():
                    return candidate
        found = shutil.which(name)
        return Path(found) if found else None

    def list_avds(self) -> list[str]:
        emulator = self.tool("emulator")
        if not emulator:
            return []
        proc = subprocess.run([str(emulator), "-list-avds"], capture_output=True, text=True, timeout=30)
        return [line.strip() for line in proc.stdout.splitlines() if line.strip() and not line.startswith("INFO")]

    def create_avd(
        self,
        name: str,
        system_image: str = "system-images;android-34;google_apis;x86_64",
        device: str = "pixel_6",
        install_image: bool = True,
    ) -> str:
        if not _AVD_NAME_RE.match(name):
            raise DroidPilotError(f"Invalid AVD name: {name!r}")
        if not re.match(r"^system-images;[\w.\-]+;[\w.\-]+;[\w.\-]+$", system_image):
            raise DroidPilotError(f"Invalid system image id: {system_image!r}")
        avdmanager = self.tool("avdmanager")
        if not avdmanager:
            raise DroidPilotError("avdmanager not found. Install Android cmdline-tools and set ANDROID_SDK_ROOT.")
        if install_image:
            sdkmanager = self.tool("sdkmanager")
            if sdkmanager:
                subprocess.run(
                    [str(sdkmanager), "--install", system_image, "emulator", "platform-tools"],
                    input="y\n" * 10,
                    capture_output=True,
                    text=True,
                    timeout=1800,
                )
        proc = subprocess.run(
            [str(avdmanager), "create", "avd", "--force", "-n", name, "-k", system_image, "-d", device],
            input="no\n",
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0:
            raise DroidPilotError(f"avdmanager failed: {(proc.stderr or proc.stdout).strip()[-800:]}")
        return name

    def _free_console_port(self) -> int:
        used = {d.serial for d in self.adb.client.list()}
        for port in range(5554, 5684, 2):
            if f"emulator-{port}" not in used:
                return port
        raise DroidPilotError("No free emulator console port (5554-5682).")

    def boot_avd(
        self,
        name: str,
        headless: bool = True,
        wipe_data: bool = False,
        cold_boot: bool = False,
        gpu: str = "swiftshader_indirect",
        port: int | None = None,
        wait: bool = True,
        extra_args: list[str] | None = None,
    ) -> DeviceInfo | str:
        if not _AVD_NAME_RE.match(name):
            raise DroidPilotError(f"Invalid AVD name: {name!r}")
        emulator = self.tool("emulator")
        if not emulator:
            raise DroidPilotError(
                "Android emulator not found. Install it with `sdkmanager emulator` and set ANDROID_SDK_ROOT, "
                "or use `start_redroid` for a Docker-based Android."
            )
        avds = self.list_avds()
        if avds and name not in avds:
            raise DroidPilotError(f"AVD {name!r} not found. Available: {', '.join(avds)}")
        port = port or self._free_console_port()
        serial = f"emulator-{port}"
        args = [str(emulator), "-avd", name, "-port", str(port), "-gpu", gpu, "-no-boot-anim", "-no-audio"]
        if headless:
            args += ["-no-window"]
        if wipe_data:
            args += ["-wipe-data"]
        if cold_boot:
            args += ["-no-snapshot-load"]
        args += list(extra_args or [])
        log_path = self.settings.ensure_artifact_dir() / f"emulator-{name}-{port}.log"
        log_file = open(log_path, "wb")  # noqa: SIM115 - handle owned by the child process
        kwargs: dict[str, Any] = {"stdout": log_file, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
        if _IS_WINDOWS:
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        self._processes[serial] = subprocess.Popen(args, **kwargs)
        log.info("Booting AVD %s as %s (log: %s)", name, serial, log_path)
        if not wait:
            return serial
        try:
            return self.adb.wait_for_boot(serial, self.settings.boot_timeout)
        except DroidPilotError as exc:
            proc = self._processes.get(serial)
            if proc and proc.poll() is not None:
                tail = log_path.read_text(errors="replace")[-1500:]
                raise DroidPilotError(f"Emulator exited with code {proc.returncode}. Log tail:\n{tail}") from exc
            raise

    def stop_emulator(self, serial: str) -> str:
        if not serial.startswith("emulator-"):
            raise DroidPilotError(f"{serial} is not an emulator serial.")
        adb = adb_binary()
        stopped = False
        if adb:
            proc = subprocess.run(
                [adb, "-P", str(self.settings.adb_port), "-s", serial, "emu", "kill"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            stopped = proc.returncode == 0
        if not stopped:
            try:
                self.adb.shell("reboot -p", serial, timeout=10)
                stopped = True
            except Exception as exc:
                log.debug("reboot -p failed: %s", exc)
        child = self._processes.pop(serial, None)
        if child and child.poll() is None:
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
        return f"{serial} {'stopped' if stopped else 'stop requested'}"

    # -------------------------------------------------------------- Redroid

    def compose_file(self) -> Path:
        if self.settings.redroid_compose_file:
            return self.settings.redroid_compose_file
        here = Path(__file__).resolve()
        candidates = [
            Path.cwd() / "docker" / "docker-compose.redroid.yml",
            here.parents[2] / "docker" / "docker-compose.redroid.yml",  # source checkout
            here.parent / "docker" / "docker-compose.redroid.yml",  # packaged copy
        ]
        for c in candidates:
            if c.exists():
                return c
        raise DroidPilotError("docker-compose.redroid.yml not found; set DROIDPILOT_REDROID_COMPOSE_FILE.")

    @staticmethod
    def docker_compose_cmd() -> list[str] | None:
        docker = shutil.which("docker")
        if docker:
            proc = subprocess.run([docker, "compose", "version"], capture_output=True, text=True)
            if proc.returncode == 0:
                return [docker, "compose"]
        legacy = shutil.which("docker-compose")
        return [legacy] if legacy else None

    def start_redroid(
        self, android_version: str = "14", port: int | None = None, wait: bool = True
    ) -> DeviceInfo | str:
        if sys.platform != "linux":
            log.warning("Redroid needs a Linux kernel with binder; on macOS/Windows run it inside a Linux VM/WSL2.")
        compose = self.docker_compose_cmd()
        if not compose:
            raise DroidPilotError("Docker with the compose plugin is required for Redroid.")
        image = REDROID_IMAGES.get(str(android_version).split(".")[0], self.settings.redroid_image)
        port = int(port or self.settings.redroid_port)
        env = {**os.environ, "REDROID_IMAGE": image, "REDROID_PORT": str(port)}
        proc = subprocess.run(
            [*compose, "-f", str(self.compose_file()), "up", "-d"],
            capture_output=True,
            text=True,
            env=env,
            timeout=900,
        )
        if proc.returncode != 0:
            raise DroidPilotError(
                f"docker compose up failed: {(proc.stderr or proc.stdout).strip()[-1200:]}\n"
                "Hint: Redroid requires the binder kernel module "
                "(`sudo modprobe binder_linux devices=binder,hwbinder,vndbinder`)."
            )
        serial = f"127.0.0.1:{port}"
        if not wait:
            return serial
        import time

        deadline = time.monotonic() + self.settings.boot_timeout
        while time.monotonic() < deadline:
            try:
                self.adb.connect(serial, timeout=5)
                break
            except Exception:
                time.sleep(2)
        return self.adb.wait_for_boot(serial, max(10.0, deadline - time.monotonic()))

    def stop_redroid(self, port: int | None = None) -> str:
        compose = self.docker_compose_cmd()
        if not compose:
            raise DroidPilotError("Docker with the compose plugin is required for Redroid.")
        port = int(port or self.settings.redroid_port)
        with contextlib.suppress(Exception):
            self.adb.disconnect(f"127.0.0.1:{port}")
        env = {**os.environ, "REDROID_PORT": str(port)}
        proc = subprocess.run(
            [*compose, "-f", str(self.compose_file()), "down"], capture_output=True, text=True, env=env, timeout=300
        )
        if proc.returncode != 0:
            raise DroidPilotError(f"docker compose down failed: {proc.stderr.strip()[-800:]}")
        return "redroid stopped"
