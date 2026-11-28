"""ADB device management: discovery, app lifecycle, permissions, network and input.

Everything that talks to a device goes through :class:`AdbManager`, which wraps
``adbutils`` (pure-Python ADB protocol client). Most operations are plain shell
commands so they work on any Android target (USB, Wi-Fi, AVD, Redroid) without an
on-device agent. ``uiautomator2`` is used opportunistically for faster UI dumps and
unicode text input, with a transparent pure-ADB fallback.
"""

from __future__ import annotations

import contextlib
import logging
import re
import shlex
import shutil
import struct
import subprocess
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from droidpilot.config import Settings, get_settings
from droidpilot.models import ActionResult, DeviceInfo, DeviceKind

if TYPE_CHECKING:  # pragma: no cover
    from PIL import Image

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Input validation (trust boundary: values come from LLM tool calls)
# ---------------------------------------------------------------------------

_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_ACTIVITY_RE = re.compile(r"^[A-Za-z0-9_.$]+$")
_PERMISSION_RE = re.compile(r"^[A-Za-z0-9_.]+$")
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9_.\-\[\]:]+$")


class DroidPilotError(RuntimeError):
    """Raised for user-actionable failures (shown verbatim to the agent)."""


def validate_package(package: str) -> str:
    package = package.strip()
    if not _PACKAGE_RE.match(package):
        raise DroidPilotError(f"Invalid Android package name: {package!r}")
    return package


def validate_activity(activity: str) -> str:
    activity = activity.strip()
    if not _ACTIVITY_RE.match(activity):
        raise DroidPilotError(f"Invalid activity name: {activity!r}")
    return activity


def validate_permission(permission: str) -> str:
    permission = permission.strip()
    if "." not in permission:
        permission = f"android.permission.{permission.upper()}"
    if not _PERMISSION_RE.match(permission):
        raise DroidPilotError(f"Invalid permission name: {permission!r}")
    return permission


def validate_address(address: str) -> str:
    address = address.strip()
    if not _ADDRESS_RE.match(address):
        raise DroidPilotError(f"Invalid device address: {address!r}")
    return address


# ---------------------------------------------------------------------------
# Key codes
# ---------------------------------------------------------------------------

KEY_ALIASES: dict[str, str] = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "enter": "KEYCODE_ENTER",
    "recent": "KEYCODE_APP_SWITCH",
    "recents": "KEYCODE_APP_SWITCH",
    "app_switch": "KEYCODE_APP_SWITCH",
    "menu": "KEYCODE_MENU",
    "power": "KEYCODE_POWER",
    "delete": "KEYCODE_DEL",
    "del": "KEYCODE_DEL",
    "backspace": "KEYCODE_DEL",
    "forward_delete": "KEYCODE_FORWARD_DEL",
    "tab": "KEYCODE_TAB",
    "escape": "KEYCODE_ESCAPE",
    "search": "KEYCODE_SEARCH",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "mute": "KEYCODE_VOLUME_MUTE",
    "up": "KEYCODE_DPAD_UP",
    "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT",
    "center": "KEYCODE_DPAD_CENTER",
    "move_end": "KEYCODE_MOVE_END",
    "move_home": "KEYCODE_MOVE_HOME",
    "wakeup": "KEYCODE_WAKEUP",
    "sleep": "KEYCODE_SLEEP",
    "camera": "KEYCODE_CAMERA",
    "paste": "KEYCODE_PASTE",
}


def resolve_keycode(key: str) -> str:
    raw = key.strip()
    if raw.isdigit():
        return raw
    alias = KEY_ALIASES.get(raw.lower())
    if alias:
        return alias
    code = raw.upper()
    if not code.startswith("KEYCODE_"):
        code = f"KEYCODE_{code}"
    if not re.match(r"^KEYCODE_[A-Z0-9_]+$", code):
        raise DroidPilotError(f"Unknown key: {key!r}")
    return code


def escape_input_text(text: str) -> str:
    """Escape text for ``adb shell input text``.

    ``input text`` treats ``%s`` as a space and cannot take literal spaces, and the
    whole argument passes through the device shell, so it is single-quoted.
    """
    if not text.isascii():
        raise DroidPilotError(
            "`input text` only supports ASCII. Enable uiautomator2 "
            "(DROIDPILOT_USE_UIAUTOMATOR2=true) for unicode input."
        )
    return shlex.quote(text.replace("%", r"\%").replace(" ", "%s"))


# ---------------------------------------------------------------------------
# Output parsers (pure functions, unit tested)
# ---------------------------------------------------------------------------

_GETPROP_RE = re.compile(r"^\[(?P<key>[^\]]+)\]: \[(?P<value>.*)\]$")


def parse_getprop(output: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in output.splitlines():
        m = _GETPROP_RE.match(line.strip())
        if m:
            props[m.group("key")] = m.group("value")
    return props


def parse_wm_size(output: str) -> tuple[int, int] | None:
    override = re.search(r"Override size:\s*(\d+)x(\d+)", output)
    physical = re.search(r"Physical size:\s*(\d+)x(\d+)", output)
    m = override or physical
    return (int(m.group(1)), int(m.group(2))) if m else None


def parse_wm_density(output: str) -> int | None:
    override = re.search(r"Override density:\s*(\d+)", output)
    physical = re.search(r"Physical density:\s*(\d+)", output)
    m = override or physical
    return int(m.group(1)) if m else None


_COMPONENT_RE = re.compile(r"(?P<pkg>[A-Za-z][\w.]*)/(?P<act>[\w.$]+)")


def parse_current_focus(output: str) -> tuple[str | None, str | None]:
    """Parse ``dumpsys window`` / ``dumpsys activity`` focus lines."""
    for key in ("mCurrentFocus", "mFocusedApp", "mResumedActivity", "topResumedActivity"):
        for line in output.splitlines():
            if key in line:
                m = _COMPONENT_RE.search(line)
                if m:
                    pkg, act = m.group("pkg"), m.group("act")
                    if act.startswith("."):
                        act = pkg + act
                    return pkg, act
    return None, None


def parse_am_start(output: str) -> dict[str, Any]:
    """Parse ``am start -W`` output."""
    result: dict[str, Any] = {"ok": True}
    for line in output.splitlines():
        line = line.strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key in ("TotalTime", "WaitTime", "ThisTime") and value.isdigit():
            result[key] = int(value)
        elif key in ("Status", "LaunchState", "Activity"):
            result[key] = value
        elif key == "Error" or line.startswith("Error"):
            result["ok"] = False
            result["error"] = value or line
        elif key == "Warning":
            result.setdefault("warnings", []).append(value)
    if result.get("Status") not in (None, "ok"):
        result["ok"] = False
    return result


def parse_resolve_activity(output: str) -> str | None:
    """Last line of ``cmd package resolve-activity --brief`` is ``pkg/.Activity``."""
    for line in reversed(output.strip().splitlines()):
        line = line.strip()
        if "/" in line and " " not in line:
            return line.split("/", 1)[1]
    return None


_INSTALL_HINTS: dict[str, str] = {
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "Signature mismatch with installed app: uninstall it first.",
    "INSTALL_FAILED_VERSION_DOWNGRADE": "Installed version is newer: retry with allow_downgrade=true.",
    "INSTALL_FAILED_NO_MATCHING_ABIS": "APK native libs don't match the device ABI (arm vs x86_64).",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "Device is out of storage.",
    "INSTALL_FAILED_OLDER_SDK": "Device API level is below the app's minSdk.",
    "INSTALL_PARSE_FAILED_NO_CERTIFICATES": "APK is unsigned: build a signed (debug) APK.",
    "INSTALL_FAILED_TEST_ONLY": "Test-only APK: install with -t (enabled by default).",
    "INSTALL_FAILED_ALREADY_EXISTS": "App exists: retry with replace=true.",
    "INSTALL_FAILED_USER_RESTRICTED": "Device blocked install: enable 'Install via USB' in dev options.",
}


def parse_pm_install(output: str) -> tuple[bool, str | None, str | None]:
    """Return (success, failure_code, hint)."""
    if re.search(r"^Success", output, re.MULTILINE):
        return True, None, None
    m = re.search(r"(INSTALL_[A-Z_]+)", output)
    code = m.group(1) if m else None
    return False, code, _INSTALL_HINTS.get(code or "")


def parse_package_permissions(dumpsys_output: str) -> dict[str, bool | None]:
    """Map permission -> granted (None if requested but install/runtime state unknown)."""
    perms: dict[str, bool | None] = {}
    in_requested = False
    for raw in dumpsys_output.splitlines():
        line = raw.strip()
        if line == "requested permissions:":
            in_requested = True
            continue
        granted = re.match(r"^([\w.]+): granted=(true|false)", line)
        if granted:
            perms[granted.group(1)] = granted.group(2) == "true"
            continue
        if in_requested:
            requested = re.match(r"^([\w.]+)(?::\s*restricted=\w+)?$", line)
            if requested:
                perms.setdefault(requested.group(1), None)
            else:
                in_requested = False
    return perms


# ---------------------------------------------------------------------------
# Minimal binary AndroidManifest.xml reader (to learn package name of an APK)
# ---------------------------------------------------------------------------

_RES_STRING_POOL = 0x0001
_RES_XML_START_ELEMENT = 0x0102
_UTF8_FLAG = 0x100
_TYPE_STRING = 0x03
_TYPE_INT_DEC = 0x10
_TYPE_INT_HEX = 0x11


def _read_string_pool(data: bytes, offset: int) -> list[str]:
    _, header_size, _ = struct.unpack_from("<HHI", data, offset)
    count, _style_count, flags, strings_start, _ = struct.unpack_from("<IIIII", data, offset + 8)
    utf8 = bool(flags & _UTF8_FLAG)
    offsets = struct.unpack_from(f"<{count}I", data, offset + header_size)
    base = offset + strings_start
    strings: list[str] = []
    for off in offsets:
        pos = base + off
        if utf8:
            # utf16 length then utf8 length, each 1 or 2 bytes
            n = data[pos]
            pos += 2 if n & 0x80 else 1
            n = data[pos]
            if n & 0x80:
                n = ((n & 0x7F) << 8) | data[pos + 1]
                pos += 2
            else:
                pos += 1
            strings.append(data[pos : pos + n].decode("utf-8", errors="replace"))
        else:
            (n,) = struct.unpack_from("<H", data, pos)
            pos += 2
            if n & 0x8000:
                (low,) = struct.unpack_from("<H", data, pos)
                n = ((n & 0x7FFF) << 16) | low
                pos += 2
            strings.append(data[pos : pos + n * 2].decode("utf-16-le", errors="replace"))
    return strings


def parse_binary_manifest(data: bytes) -> dict[str, str]:
    """Extract ``package``, ``versionName`` and ``versionCode`` from binary AXML."""
    strings: list[str] = []
    offset = 8  # skip RES_XML_TYPE file header
    while offset + 8 <= len(data):
        chunk_type, header_size, chunk_size = struct.unpack_from("<HHI", data, offset)
        if chunk_size == 0:
            break
        if chunk_type == _RES_STRING_POOL:
            strings = _read_string_pool(data, offset)
        elif chunk_type == _RES_XML_START_ELEMENT:
            ext = offset + header_size
            _ns, name_idx, attr_start, attr_size, attr_count = struct.unpack_from("<IIHHH", data, ext)
            if 0 <= name_idx < len(strings) and strings[name_idx] == "manifest":
                info: dict[str, str] = {}
                for i in range(attr_count):
                    a = ext + attr_start + i * attr_size
                    _ans, aname, raw, _sz, _r0, dtype, value = struct.unpack_from("<IIIHBBI", data, a)
                    key = strings[aname] if aname < len(strings) else ""
                    if key not in ("package", "versionName", "versionCode"):
                        continue
                    if raw != 0xFFFFFFFF and raw < len(strings):
                        info[key] = strings[raw]
                    elif dtype == _TYPE_STRING and value < len(strings):
                        info[key] = strings[value]
                    elif dtype in (_TYPE_INT_DEC, _TYPE_INT_HEX):
                        info[key] = str(value)
                return info
        offset += chunk_size
    return {}


def read_apk_manifest(apk_path: str | Path) -> dict[str, str]:
    """Best-effort package metadata from an APK file (empty dict on failure)."""
    try:
        with zipfile.ZipFile(apk_path) as zf:
            return parse_binary_manifest(zf.read("AndroidManifest.xml"))
    except (zipfile.BadZipFile, KeyError, struct.error, OSError, IndexError) as exc:
        log.debug("Could not parse manifest of %s: %s", apk_path, exc)
        return {}


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


def adb_binary() -> str | None:
    """Path to an ``adb`` executable (system or the one bundled with adbutils)."""
    found = shutil.which("adb")
    if found:
        return found
    try:
        import adbutils

        path = adbutils.adb_path()
        return path if path and Path(path).exists() else None
    except Exception:  # pragma: no cover - depends on platform wheel
        return None


class AdbManager:
    """Thread-safe facade over adbutils for all device operations."""

    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self.settings = settings or get_settings()
        if client is None:
            import adbutils

            client = adbutils.AdbClient(host=self.settings.adb_host, port=self.settings.adb_port)
        self.client = client
        self._u2_cache: dict[str, Any] = {}
        self._u2_failed: set[str] = set()
        self._info_cache: dict[str, DeviceInfo] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ devices

    def server_version(self) -> int | None:
        try:
            return int(self.client.server_version())
        except Exception as exc:
            log.debug("adb server not reachable: %s", exc)
            return None

    def list_devices(self, detailed: bool = True) -> list[DeviceInfo]:
        devices: list[DeviceInfo] = []
        for entry in self.client.list():
            serial, state = entry.serial, entry.state
            if detailed and state == "device":
                try:
                    devices.append(self.device_info(serial, refresh=True))
                    continue
                except Exception as exc:  # device may disappear mid-query
                    log.debug("device_info(%s) failed: %s", serial, exc)
            devices.append(DeviceInfo(serial=serial, state=state, kind=self._classify(serial, {})))
        return devices

    def resolve_serial(self, serial: str | None = None) -> str:
        """Pick the target device: explicit > configured default > the only one online."""
        if serial:
            return serial
        if self.settings.default_serial:
            return self.settings.default_serial
        online = [str(d.serial) for d in self.client.list() if d.state == "device"]
        if len(online) == 1:
            return online[0]
        if not online:
            raise DroidPilotError(
                "No Android device online. Connect a USB device, run `connect_device`, "
                "`boot_emulator`, or `start_redroid` first."
            )
        raise DroidPilotError(f"Multiple devices online ({', '.join(online)}); pass `serial` explicitly.")

    def device(self, serial: str | None = None) -> Any:
        return self.client.device(serial=self.resolve_serial(serial))

    @staticmethod
    def _classify(serial: str, props: dict[str, str]) -> DeviceKind:
        fingerprint = " ".join(
            props.get(k, "") for k in ("ro.product.model", "ro.product.name", "ro.build.flavor", "ro.product.device")
        ).lower()
        if "redroid" in fingerprint or props.get("ro.boot.redroid_width"):
            return DeviceKind.REDROID
        if serial.startswith("emulator-") or props.get("ro.kernel.qemu") == "1" or props.get("ro.boot.qemu") == "1":
            return DeviceKind.EMULATOR
        if ":" in serial or "_adb-tls-connect" in serial:
            return DeviceKind.WIFI
        if props or serial:
            return DeviceKind.USB
        return DeviceKind.UNKNOWN

    def device_info(self, serial: str | None = None, refresh: bool = False) -> DeviceInfo:
        serial = self.resolve_serial(serial)
        with self._lock:
            if not refresh and serial in self._info_cache:
                return self._info_cache[serial]
        props = parse_getprop(self.shell("getprop", serial))
        size = parse_wm_size(self.shell("wm size", serial))
        density = parse_wm_density(self.shell("wm density", serial))
        sdk = props.get("ro.build.version.sdk", "")
        info = DeviceInfo(
            serial=serial,
            state="device",
            kind=self._classify(serial, props),
            model=props.get("ro.product.model"),
            manufacturer=props.get("ro.product.manufacturer"),
            android_version=props.get("ro.build.version.release"),
            sdk=int(sdk) if sdk.isdigit() else None,
            abi=props.get("ro.product.cpu.abi"),
            screen_width=size[0] if size else None,
            screen_height=size[1] if size else None,
            density=density,
        )
        with self._lock:
            self._info_cache[serial] = info
        return info

    def connect(self, address: str, timeout: float = 10.0) -> str:
        address = validate_address(address)
        if ":" not in address:
            address = f"{address}:5555"
        out = str(self.client.connect(address, timeout=timeout))
        if "connected" not in out or "unable" in out or "failed" in out:
            raise DroidPilotError(f"adb connect {address}: {out}")
        return out

    def disconnect(self, address: str) -> str:
        return str(self.client.disconnect(validate_address(address)) or "")

    def pair(self, address: str, code: str) -> str:
        """Android 11+ Wireless debugging pairing (needs the adb executable)."""
        address = validate_address(address)
        if not re.fullmatch(r"\d{6}", code.strip()):
            raise DroidPilotError("Pairing code must be the 6 digits shown on the device.")
        adb = adb_binary()
        if not adb:
            raise DroidPilotError("`adb` executable not found; install Android platform-tools.")
        proc = subprocess.run(
            [adb, "-P", str(self.settings.adb_port), "pair", address, code.strip()],
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0 or "Successfully" not in out:
            raise DroidPilotError(f"adb pair failed: {out}")
        return out

    def wait_for_boot(self, serial: str, timeout: float | None = None) -> DeviceInfo:
        deadline = time.monotonic() + (timeout or self.settings.boot_timeout)
        last_error = ""
        while time.monotonic() < deadline:
            try:
                states = {d.serial: d.state for d in self.client.list()}
                if states.get(serial) == "device":
                    booted = self.shell("getprop sys.boot_completed", serial, timeout=10).strip()
                    anim = self.shell("getprop init.svc.bootanim", serial, timeout=10).strip()
                    if booted == "1" and anim in ("", "stopped"):
                        return self.device_info(serial, refresh=True)
            except Exception as exc:
                last_error = str(exc)
            time.sleep(2)
        raise DroidPilotError(f"Device {serial} did not finish booting in time. {last_error}")

    # ------------------------------------------------------------------- shell

    def shell(self, cmd: str, serial: str | None = None, timeout: float | None = None) -> str:
        dev = self.device(serial)
        out = dev.shell(cmd, timeout=timeout or self.settings.command_timeout)
        if isinstance(out, bytes):
            return out.decode("utf-8", errors="replace")
        return str(out)

    # ------------------------------------------------------------- uiautomator2

    def u2_device(self, serial: str | None = None) -> Any | None:
        """Return a connected uiautomator2 device or None (cached, never retried after failure)."""
        if not self.settings.use_uiautomator2:
            return None
        serial = self.resolve_serial(serial)
        with self._lock:
            if serial in self._u2_cache:
                return self._u2_cache[serial]
            if serial in self._u2_failed:
                return None
            try:
                import uiautomator2 as u2

                dev = u2.connect(serial)
                dev.info  # noqa: B018 - forces agent start / health check
                self._u2_cache[serial] = dev
                return dev
            except Exception as exc:
                log.warning("uiautomator2 unavailable on %s, using pure ADB: %s", serial, exc)
                self._u2_failed.add(serial)
                return None

    def _drop_u2(self, serial: str) -> None:
        with self._lock:
            self._u2_cache.pop(serial, None)
            self._u2_failed.add(serial)

    # -------------------------------------------------------------------- apps

    def install_apk(
        self,
        apk_path: str | Path,
        serial: str | None = None,
        replace: bool = True,
        grant_permissions: bool = True,
        allow_downgrade: bool = False,
    ) -> ActionResult:
        start = time.monotonic()
        path = Path(apk_path).expanduser().resolve()
        if not path.is_file():
            raise DroidPilotError(f"APK not found: {path}")
        if path.suffix.lower() != ".apk":
            raise DroidPilotError(f"Expected an .apk file, got: {path.name}")
        serial = self.resolve_serial(serial)
        meta = read_apk_manifest(path)
        remote = f"/data/local/tmp/droidpilot_{uuid.uuid4().hex[:8]}.apk"
        dev = self.device(serial)
        dev.sync.push(str(path), remote)
        flags = ["-t"]
        if replace:
            flags.append("-r")
        if grant_permissions:
            flags.append("-g")
        if allow_downgrade:
            flags.append("-d")
        try:
            out = self.shell(f"pm install {' '.join(flags)} {remote}", serial, timeout=self.settings.install_timeout)
        finally:
            with contextlib.suppress(Exception):  # cleanup is best effort
                self.shell(f"rm -f {remote}", serial)
        ok, code, hint = parse_pm_install(out)
        details: dict[str, Any] = {"apk": str(path), **meta}
        if code:
            details["failure_code"] = code
        if hint:
            details["hint"] = hint
        msg = (
            f"Installed {meta.get('package', path.name)} {meta.get('versionName', '')}".strip()
            if ok
            else f"Install failed: {code or out.strip()}" + (f" — {hint}" if hint else "")
        )
        return ActionResult(
            action="install_apk",
            success=ok,
            message=msg,
            details=details,
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    def uninstall(self, package: str, serial: str | None = None, keep_data: bool = False) -> ActionResult:
        package = validate_package(package)
        out = self.shell(f"pm uninstall {'-k ' if keep_data else ''}{package}", serial)
        ok = "Success" in out
        return ActionResult(action="uninstall", success=ok, message=out.strip() or "no output")

    def list_packages(self, serial: str | None = None, third_party: bool = True, contains: str = "") -> list[str]:
        out = self.shell(f"pm list packages{' -3' if third_party else ''}", serial)
        pkgs = sorted(line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:"))
        return [p for p in pkgs if contains.lower() in p.lower()] if contains else pkgs

    def is_installed(self, package: str, serial: str | None = None) -> bool:
        package = validate_package(package)
        out = self.shell(f"pm path {package}", serial)
        return "package:" in out

    def resolve_launcher_activity(self, package: str, serial: str | None = None) -> str | None:
        package = validate_package(package)
        out = self.shell(
            f"cmd package resolve-activity --brief -a android.intent.action.MAIN "
            f"-c android.intent.category.LAUNCHER {package}",
            serial,
        )
        return parse_resolve_activity(out)

    def launch_app(
        self,
        package: str,
        activity: str | None = None,
        serial: str | None = None,
        clear_data: bool = False,
        stop_first: bool = False,
    ) -> ActionResult:
        start = time.monotonic()
        package = validate_package(package)
        serial = self.resolve_serial(serial)
        if not self.is_installed(package, serial):
            raise DroidPilotError(f"{package} is not installed on {serial}.")
        if clear_data:
            self.clear_data(package, serial)
        elif stop_first:
            self.stop_app(package, serial)
        activity = validate_activity(activity) if activity else self.resolve_launcher_activity(package, serial)
        if activity:
            component = shlex.quote(f"{package}/{activity}")
            out = self.shell(f"am start -W -n {component}", serial, timeout=60)
            parsed = parse_am_start(out)
        else:
            out = self.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1", serial)
            parsed = {"ok": "Events injected: 1" in out, "error": None if "injected" in out else out.strip()}
        ok = bool(parsed.get("ok"))
        msg = (
            f"Launched {package}/{activity or '(launcher)'}"
            + (f" in {parsed['TotalTime']} ms ({parsed.get('LaunchState', '?')})" if "TotalTime" in parsed else "")
            if ok
            else f"Launch failed: {parsed.get('error') or out.strip()}"
        )
        return ActionResult(
            action="launch_app",
            success=ok,
            message=msg,
            details={"package": package, "activity": activity, **parsed},
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    def stop_app(self, package: str, serial: str | None = None) -> None:
        self.shell(f"am force-stop {validate_package(package)}", serial)

    def clear_data(self, package: str, serial: str | None = None) -> bool:
        out = self.shell(f"pm clear {validate_package(package)}", serial)
        return "Success" in out

    def get_pid(self, package: str, serial: str | None = None) -> int | None:
        package = validate_package(package)
        out = self.shell(f"pidof {package}", serial).strip()
        if out:
            first = out.split()[0]
            return int(first) if first.isdigit() else None
        # Older toybox without pidof.
        for line in self.shell("ps -A", serial).splitlines():
            cols = line.split()
            if cols and cols[-1] == package and len(cols) > 1 and cols[1].isdigit():
                return int(cols[1])
        return None

    def current_app(self, serial: str | None = None) -> tuple[str | None, str | None]:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", serial)
        pkg, act = parse_current_focus(out)
        if pkg:
            return pkg, act
        out = self.shell("dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity'", serial)
        return parse_current_focus(out)

    def keyboard_visible(self, serial: str | None = None) -> bool | None:
        out = self.shell("dumpsys input_method | grep mInputShown", serial)
        m = re.search(r"mInputShown=(true|false)", out)
        return (m.group(1) == "true") if m else None

    # ------------------------------------------------------------- permissions

    def set_permission(self, package: str, permission: str, grant: bool, serial: str | None = None) -> ActionResult:
        package, permission = validate_package(package), validate_permission(permission)
        verb = "grant" if grant else "revoke"
        out = self.shell(f"pm {verb} {package} {permission}", serial).strip()
        ok = not re.search(r"Exception|Error|not a changeable|Unknown", out)
        return ActionResult(
            action=f"{verb}_permission",
            success=ok,
            message=f"{verb} {permission} for {package}" + (f": {out}" if out else ""),
        )

    def list_permissions(self, package: str, serial: str | None = None) -> dict[str, bool | None]:
        return parse_package_permissions(self.shell(f"dumpsys package {validate_package(package)}", serial))

    # ----------------------------------------------------------------- network

    def set_network(
        self,
        serial: str | None = None,
        wifi: bool | None = None,
        data: bool | None = None,
        airplane: bool | None = None,
    ) -> ActionResult:
        serial = self.resolve_serial(serial)
        log_lines: list[str] = []
        if airplane is not None:
            state = "enable" if airplane else "disable"
            out = self.shell(f"cmd connectivity airplane-mode {state}", serial).strip()
            if out:  # older Android: settings + broadcast
                self.shell(f"settings put global airplane_mode_on {1 if airplane else 0}", serial)
                out = self.shell(
                    f"am broadcast -a android.intent.action.AIRPLANE_MODE --ez state {'true' if airplane else 'false'}",
                    serial,
                ).strip()
            log_lines.append(f"airplane={'on' if airplane else 'off'}")
        if wifi is not None:
            out = self.shell(f"svc wifi {'enable' if wifi else 'disable'}", serial).strip()
            if out:
                self.shell(f"cmd wifi set-wifi-enabled {'enabled' if wifi else 'disabled'}", serial)
            log_lines.append(f"wifi={'on' if wifi else 'off'}")
        if data is not None:
            self.shell(f"svc data {'enable' if data else 'disable'}", serial)
            log_lines.append(f"data={'on' if data else 'off'}")
        status = self.network_status(serial)
        return ActionResult(
            action="set_network",
            success=True,
            message=", ".join(log_lines) or "no change requested",
            details=status,
        )

    def network_status(self, serial: str | None = None) -> dict[str, Any]:
        def _get(key: str) -> str:
            return self.shell(f"settings get global {key}", serial).strip()

        return {
            "airplane_mode_on": _get("airplane_mode_on"),
            "wifi_on": _get("wifi_on"),
            "mobile_data": _get("mobile_data"),
        }

    # ----------------------------------------------------------------- location

    def set_location(self, latitude: float, longitude: float, serial: str | None = None) -> ActionResult:
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise DroidPilotError("Latitude must be in [-90, 90] and longitude in [-180, 180].")
        serial = self.resolve_serial(serial)
        adb = adb_binary()
        if serial.startswith("emulator-") and adb:
            proc = subprocess.run(
                [
                    adb,
                    "-P",
                    str(self.settings.adb_port),
                    "-s",
                    serial,
                    "emu",
                    "geo",
                    "fix",
                    str(longitude),
                    str(latitude),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0 and "KO" not in proc.stdout:
                return ActionResult(
                    action="set_location", success=True, message=f"emulator geo fix {latitude},{longitude}"
                )
        # Android 12+: framework test providers driven by the shell user.
        self.shell("appops set com.android.shell android:mock_location allow", serial)
        errors: list[str] = []
        for provider in ("gps", "network", "fused"):
            for cmd in (
                f"cmd location providers add-test-provider {provider}",
                f"cmd location providers set-test-provider-enabled {provider} true",
                f"cmd location providers set-test-provider-location {provider} --location {latitude},{longitude}",
            ):
                out = self.shell(cmd, serial).strip()
                if out and ("Exception" in out or "Unknown" in out):
                    errors.append(f"{provider}: {out.splitlines()[0]}")
                    break
        ok = len(errors) < 3
        return ActionResult(
            action="set_location",
            success=ok,
            message=f"mock location {latitude},{longitude}" + (f" (warnings: {'; '.join(errors)})" if errors else ""),
            details={"requires": "Android 12+ for non-emulator targets"},
        )

    # ------------------------------------------------------------------- input

    def tap(self, x: int, y: int, serial: str | None = None) -> None:
        self.shell(f"input tap {int(x)} {int(y)}", serial)

    def long_press(self, x: int, y: int, duration_ms: int = 800, serial: str | None = None) -> None:
        self.shell(f"input swipe {int(x)} {int(y)} {int(x)} {int(y)} {int(duration_ms)}", serial)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300, serial: str | None = None) -> None:
        self.shell(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}", serial)

    def keyevent(self, key: str, serial: str | None = None, long_press: bool = False) -> str:
        code = resolve_keycode(key)
        self.shell(f"input keyevent {'--longpress ' if long_press else ''}{code}", serial)
        return code

    def input_text(self, text: str, serial: str | None = None) -> str:
        """Type text into the focused field. Returns the method used."""
        serial = self.resolve_serial(serial)
        u2 = self.u2_device(serial)
        if u2 is not None:
            try:
                u2.send_keys(text)
                return "uiautomator2"
            except Exception as exc:
                log.warning("u2 send_keys failed, falling back to adb input: %s", exc)
        for chunk_start in range(0, len(text), 200):
            chunk = text[chunk_start : chunk_start + 200]
            self.shell(f"input text {escape_input_text(chunk)}", serial)
        return "adb"

    def clear_focused_text(self, serial: str | None = None, max_chars: int = 80) -> None:
        serial = self.resolve_serial(serial)
        u2 = self.u2_device(serial)
        if u2 is not None:
            try:
                u2.clear_text()
                return
            except Exception:
                pass
        self.shell("input keyevent KEYCODE_MOVE_END", serial)
        self.shell("input keyevent " + " ".join(["KEYCODE_DEL"] * max_chars), serial)

    def rotate(self, orientation: str, serial: str | None = None) -> ActionResult:
        mapping = {"portrait": 0, "landscape": 1, "reverse_portrait": 2, "reverse_landscape": 3}
        key = orientation.lower().replace("-", "_").replace(" ", "_")
        if key == "auto":
            self.shell("settings put system accelerometer_rotation 1", serial)
            return ActionResult(action="rotate", success=True, message="auto-rotate enabled")
        if key not in mapping:
            raise DroidPilotError(f"orientation must be one of {[*sorted(mapping), 'auto']}")
        self.shell("settings put system accelerometer_rotation 0", serial)
        self.shell(f"settings put system user_rotation {mapping[key]}", serial)
        return ActionResult(action="rotate", success=True, message=f"rotation set to {key}")

    def open_deep_link(self, uri: str, package: str | None = None, serial: str | None = None) -> ActionResult:
        if not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", uri):
            raise DroidPilotError(f"Not a valid URI: {uri!r}")
        cmd = f"am start -W -a android.intent.action.VIEW -d {shlex.quote(uri)}"
        if package:
            cmd += f" {validate_package(package)}"
        parsed = parse_am_start(self.shell(cmd, serial, timeout=60))
        return ActionResult(
            action="open_deep_link",
            success=bool(parsed.get("ok")),
            message=f"VIEW {uri}"
            + (f" -> {parsed.get('Activity')}" if parsed.get("Activity") else "")
            + ("" if parsed.get("ok") else f" failed: {parsed.get('error')}"),
            details=parsed,
        )

    # ------------------------------------------------------------- perception

    def screenshot(self, serial: str | None = None) -> Image.Image:
        serial = self.resolve_serial(serial)
        dev = self.device(serial)
        try:
            return cast("Image.Image", dev.screenshot(error_ok=False))
        except Exception as exc:
            u2 = self.u2_device(serial)
            if u2 is not None:
                return cast("Image.Image", u2.screenshot())
            raise DroidPilotError(f"Screenshot failed on {serial}: {exc}") from exc

    def dump_ui_xml(self, serial: str | None = None) -> str:
        serial = self.resolve_serial(serial)
        u2 = self.u2_device(serial)
        if u2 is not None:
            try:
                return str(u2.dump_hierarchy(compressed=False))
            except Exception as exc:
                log.warning("u2 dump_hierarchy failed (%s); switching to pure ADB", exc)
                self._drop_u2(serial)
        remote = "/data/local/tmp/droidpilot_ui.xml"
        last = ""
        for _attempt in range(3):
            out = self.shell(f"uiautomator dump {remote} >/dev/null 2>&1; cat {remote}", serial, timeout=45)
            start = out.find("<?xml")
            if start < 0:
                start = out.find("<hierarchy")
            if start >= 0 and "</hierarchy>" in out:
                return out[start : out.rfind("</hierarchy>") + len("</hierarchy>")]
            last = out.strip()[:300]
            time.sleep(1.0)  # "could not get idle state" during animations
        raise DroidPilotError(f"UI hierarchy dump failed: {last or 'empty output'}")
