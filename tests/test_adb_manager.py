from __future__ import annotations

import struct
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from droidpilot.adb_manager import (
    AdbManager,
    DroidPilotError,
    escape_input_text,
    parse_am_start,
    parse_binary_manifest,
    parse_current_focus,
    parse_package_permissions,
    parse_pm_install,
    parse_resolve_activity,
    read_apk_manifest,
    resolve_keycode,
    validate_package,
    validate_permission,
)
from droidpilot.config import Settings
from droidpilot.models import DeviceKind

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@dataclass
class Entry:
    serial: str
    state: str = "device"


GETPROP = """\
[ro.build.version.release]: [14]
[ro.build.version.sdk]: [34]
[ro.product.cpu.abi]: [x86_64]
[ro.product.manufacturer]: [Google]
[ro.product.model]: [sdk_gphone64_x86_64]
[ro.kernel.qemu]: [1]
"""


class FakeSync:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, str]] = []

    def push(self, src: str, dst: str) -> None:
        self.pushed.append((src, dst))


class FakeDevice:
    def __init__(self, serial: str, responses: dict[str, str | Callable[[str], str]]) -> None:
        self.serial = serial
        self.responses = responses
        self.commands: list[str] = []
        self.sync = FakeSync()

    def shell(self, cmd: str, timeout: float | None = None) -> str:
        self.commands.append(cmd)
        for prefix, resp in self.responses.items():
            if cmd.startswith(prefix):
                return resp(cmd) if callable(resp) else resp
        return ""


class FakeClient:
    def __init__(self, entries: list[Entry], responses: dict[str, str | Callable[[str], str]] | None = None) -> None:
        self.entries = entries
        self.devices = {e.serial: FakeDevice(e.serial, dict(responses or {})) for e in entries}
        self.connected: list[str] = []

    def list(self) -> list[Entry]:
        return self.entries

    def device(self, serial: str | None = None) -> FakeDevice:
        assert serial is not None
        return self.devices[serial]

    def connect(self, addr: str, timeout: float | None = None) -> str:
        self.connected.append(addr)
        return f"connected to {addr}"

    def server_version(self) -> int:
        return 41


BASE_RESPONSES: dict[str, str | Callable[[str], str]] = {
    "getprop": GETPROP,
    "wm size": "Physical size: 1080x2400\n",
    "wm density": "Physical density: 420\n",
}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(artifact_dir=tmp_path, use_uiautomator2=False)


def make(settings: Settings, serials: list[str] | None = None, **responses: str | Callable[[str], str]):
    entries = [Entry(s) for s in (serials or ["emulator-5554"])]
    merged = {**BASE_RESPONSES, **{k.replace("_", " "): v for k, v in responses.items()}}
    client = FakeClient(entries, merged)
    return AdbManager(settings, client=client), client


def build_axml(package: str, version_name: str, version_code: int) -> bytes:
    strings = ["manifest", "package", "versionName", "versionCode", package, version_name]
    blob, offsets = b"", []
    for s in strings:
        offsets.append(len(blob))
        blob += struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\x00\x00"
    while len(blob) % 4:
        blob += b"\x00"
    strings_start = 28 + 4 * len(strings)
    pool = (
        struct.pack("<HHIIIIII", 0x0001, 28, strings_start + len(blob), len(strings), 0, 0, strings_start, 0)
        + struct.pack(f"<{len(strings)}I", *offsets)
        + blob
    )
    attrs = [
        struct.pack("<IIIHBBI", 0xFFFFFFFF, 1, 4, 8, 0, 0x03, 4),
        struct.pack("<IIIHBBI", 0xFFFFFFFF, 2, 5, 8, 0, 0x03, 5),
        struct.pack("<IIIHBBI", 0xFFFFFFFF, 3, 0xFFFFFFFF, 8, 0, 0x10, version_code),
    ]
    ext = struct.pack("<IIHHHHHH", 0xFFFFFFFF, 0, 20, 20, len(attrs), 0, 0, 0) + b"".join(attrs)
    element = struct.pack("<HHIII", 0x0102, 16, 16 + len(ext), 1, 0xFFFFFFFF) + ext
    body = pool + element
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_validation_blocks_shell_injection() -> None:
    assert validate_package("com.example.app") == "com.example.app"
    for bad in ("com.example; rm -rf /", "nodots", "com.ex ample", "$(id).x"):
        with pytest.raises(DroidPilotError):
            validate_package(bad)
    assert validate_permission("camera") == "android.permission.CAMERA"
    with pytest.raises(DroidPilotError):
        validate_permission("android.permission.CAMERA;reboot")


def test_escape_input_text() -> None:
    assert escape_input_text("hello world") == "hello%sworld"
    assert escape_input_text("a'b") == "'a'\"'\"'b'"
    assert escape_input_text("50%") == "'50\\%'"
    with pytest.raises(DroidPilotError):
        escape_input_text("héllo")


def test_resolve_keycode() -> None:
    assert resolve_keycode("back") == "KEYCODE_BACK"
    assert resolve_keycode("enter") == "KEYCODE_ENTER"
    assert resolve_keycode("KEYCODE_CAMERA") == "KEYCODE_CAMERA"
    assert resolve_keycode("a") == "KEYCODE_A"
    assert resolve_keycode("66") == "66"
    with pytest.raises(DroidPilotError):
        resolve_keycode("back; reboot")


def test_parsers() -> None:
    focus = "  mCurrentFocus=Window{1a2b u0 com.example.app/com.example.app.MainActivity}\n"
    assert parse_current_focus(focus) == ("com.example.app", "com.example.app.MainActivity")
    assert parse_current_focus("mFocusedApp=ActivityRecord{x u0 com.ex.app/.Main t5}") == (
        "com.ex.app",
        "com.ex.app.Main",
    )
    assert parse_current_focus("mCurrentFocus=Window{abc u0 StatusBar}") == (None, None)

    started = parse_am_start(
        "Starting: Intent { cmp=com.ex/.Main }\nStatus: ok\nLaunchState: COLD\nTotalTime: 523\nComplete\n"
    )
    assert started["ok"] and started["TotalTime"] == 523 and started["LaunchState"] == "COLD"
    failed = parse_am_start("Error: Activity class {com.ex/com.ex.Nope} does not exist.")
    assert not failed["ok"] and "does not exist" in failed["error"]

    assert parse_resolve_activity("priority=0 preferredOrder=0\ncom.ex.app/.MainActivity\n") == ".MainActivity"
    assert parse_resolve_activity("No activity found") is None

    assert parse_pm_install("Performing Streamed Install\nSuccess\n") == (True, None, None)
    ok, code, hint = parse_pm_install("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]")
    assert not ok and code == "INSTALL_FAILED_UPDATE_INCOMPATIBLE" and hint and "uninstall" in hint

    perms = parse_package_permissions(
        """
    requested permissions:
      android.permission.INTERNET
      android.permission.CAMERA
      android.permission.READ_EXTERNAL_STORAGE: restricted=true
    install permissions:
      android.permission.INTERNET: granted=true
    User 0: ceDataInode=123
      runtime permissions:
        android.permission.CAMERA: granted=false, flags=[ USER_SENSITIVE_WHEN_GRANTED ]
"""
    )
    assert perms == {
        "android.permission.INTERNET": True,
        "android.permission.CAMERA": False,
        "android.permission.READ_EXTERNAL_STORAGE": None,
    }


def test_binary_manifest_parsing(tmp_path: Path) -> None:
    axml = build_axml("com.example.app", "1.2.3", 42)
    assert parse_binary_manifest(axml) == {"package": "com.example.app", "versionName": "1.2.3", "versionCode": "42"}
    apk = tmp_path / "app.apk"
    with zipfile.ZipFile(apk, "w") as zf:
        zf.writestr("AndroidManifest.xml", axml)
    assert read_apk_manifest(apk)["package"] == "com.example.app"
    assert read_apk_manifest(tmp_path / "missing.apk") == {}


# ---------------------------------------------------------------------------
# Manager with fake ADB
# ---------------------------------------------------------------------------


def test_device_discovery_and_classification(settings: Settings) -> None:
    redroid_props = GETPROP.replace("sdk_gphone64_x86_64", "redroid14_x86_64").replace("[ro.kernel.qemu]: [1]", "")
    usb_props = GETPROP.replace("[ro.kernel.qemu]: [1]", "").replace("sdk_gphone64_x86_64", "Pixel 8")

    def getprop_for(serial: str) -> str:
        return {
            "emulator-5554": GETPROP,
            "127.0.0.1:5555": redroid_props,
            "R58M123": usb_props,
            "192.168.1.5:5555": usb_props,
        }[serial]

    adb, client = make(settings, ["emulator-5554", "127.0.0.1:5555", "R58M123", "192.168.1.5:5555"])
    for serial, dev in client.devices.items():
        dev.responses["getprop"] = getprop_for(serial)
    client.entries.append(Entry("ZX1", "unauthorized"))
    kinds = {d.serial: d.kind for d in adb.list_devices()}
    assert kinds == {
        "emulator-5554": DeviceKind.EMULATOR,
        "127.0.0.1:5555": DeviceKind.REDROID,
        "R58M123": DeviceKind.USB,
        "192.168.1.5:5555": DeviceKind.WIFI,
        "ZX1": DeviceKind.USB,
    }
    info = adb.device_info("emulator-5554")
    assert (info.sdk, info.android_version, info.screen_width, info.screen_height, info.density) == (
        34,
        "14",
        1080,
        2400,
        420,
    )


def test_resolve_serial_rules(settings: Settings) -> None:
    adb, client = make(settings, ["a", "b"])
    with pytest.raises(DroidPilotError, match="Multiple devices"):
        adb.resolve_serial()
    assert adb.resolve_serial("b") == "b"
    client.entries[:] = [Entry("a"), Entry("b", "offline")]
    assert adb.resolve_serial() == "a"
    client.entries[:] = []
    with pytest.raises(DroidPilotError, match="No Android device"):
        adb.resolve_serial()
    pinned = AdbManager(settings.model_copy(update={"default_serial": "pinned"}), client=client)
    assert pinned.resolve_serial() == "pinned"


def test_install_apk_flow(settings: Settings, tmp_path: Path) -> None:
    apk = tmp_path / "app-debug.apk"
    with zipfile.ZipFile(apk, "w") as zf:
        zf.writestr("AndroidManifest.xml", build_axml("com.example.app", "1.0", 1))
    adb, client = make(settings, pm_install="Success\n")
    res = adb.install_apk(apk)
    dev = client.devices["emulator-5554"]
    assert res.success and res.details["package"] == "com.example.app"
    src, remote = dev.sync.pushed[0]
    assert src == str(apk.resolve()) and remote.startswith("/data/local/tmp/droidpilot_")
    install_cmd = next(c for c in dev.commands if c.startswith("pm install"))
    assert install_cmd == f"pm install -t -r -g {remote}"
    assert f"rm -f {remote}" in dev.commands


def test_install_apk_failure_hint(settings: Settings, tmp_path: Path) -> None:
    apk = tmp_path / "app.apk"
    with zipfile.ZipFile(apk, "w") as zf:
        zf.writestr("x", "y")
    adb, _ = make(settings, pm_install="Failure [INSTALL_FAILED_NO_MATCHING_ABIS: ...]")
    res = adb.install_apk(apk)
    assert not res.success and res.details["failure_code"] == "INSTALL_FAILED_NO_MATCHING_ABIS"
    assert "ABI" in res.message
    with pytest.raises(DroidPilotError):
        adb.install_apk(tmp_path / "nope.apk")


def test_launch_app_resolves_launcher_and_reports_time(settings: Settings) -> None:
    adb, client = make(
        settings,
        pm_path="package:/data/app/base.apk",
        cmd_package_resolve="priority=0\ncom.example.app/.MainActivity\n",
        am_start="Status: ok\nLaunchState: COLD\nActivity: com.example.app/.MainActivity\nTotalTime: 640\nComplete\n",
    )
    res = adb.launch_app("com.example.app", clear_data=True)
    cmds = client.devices["emulator-5554"].commands
    assert res.success and "640 ms" in res.message
    assert "pm clear com.example.app" in cmds
    assert "am start -W -n com.example.app/.MainActivity" in cmds


def test_launch_app_not_installed(settings: Settings) -> None:
    adb, _ = make(settings, pm_path="")
    with pytest.raises(DroidPilotError, match="not installed"):
        adb.launch_app("com.example.app")


def test_input_permissions_network_and_rotation_commands(settings: Settings) -> None:
    adb, client = make(settings, settings_get="1")
    cmds = client.devices["emulator-5554"].commands
    adb.tap(10, 20)
    adb.swipe(1, 2, 3, 4, 250)
    adb.long_press(5, 6, 900)
    assert adb.input_text("hi there") == "adb"
    adb.keyevent("back")
    assert cmds[-5:] == [
        "input tap 10 20",
        "input swipe 1 2 3 4 250",
        "input swipe 5 6 5 6 900",
        "input text hi%sthere",
        "input keyevent KEYCODE_BACK",
    ]
    assert adb.set_permission("com.example.app", "CAMERA", grant=False).success
    assert cmds[-1] == "pm revoke com.example.app android.permission.CAMERA"
    res = adb.set_network(wifi=False, data=True, airplane=True)
    assert "cmd connectivity airplane-mode enable" in cmds
    assert "svc wifi disable" in cmds and "svc data enable" in cmds
    assert res.details["airplane_mode_on"] == "1"
    adb.rotate("landscape")
    assert cmds[-2:] == ["settings put system accelerometer_rotation 0", "settings put system user_rotation 1"]
    with pytest.raises(DroidPilotError):
        adb.rotate("sideways")


def test_deep_link_quoting(settings: Settings) -> None:
    adb, client = make(settings, am_start="Status: ok\nActivity: com.ex/.Deep\nComplete\n")
    res = adb.open_deep_link("myapp://item/42?q=a b&x=$(id)", package="com.ex.app")
    cmd = client.devices["emulator-5554"].commands[-1]
    assert res.success
    assert cmd == "am start -W -a android.intent.action.VIEW -d 'myapp://item/42?q=a b&x=$(id)' com.ex.app"
    with pytest.raises(DroidPilotError):
        adb.open_deep_link("not a uri")


def test_dump_ui_xml_pure_adb_strips_noise(settings: Settings) -> None:
    xml = '<?xml version=\'1.0\' ?><hierarchy rotation="0"><node bounds="[0,0][1,1]"/></hierarchy>'
    adb, _ = make(settings, uiautomator_dump="UI hierchary dumped to: /x\n" + xml + "\n")
    assert adb.dump_ui_xml() == xml


def test_get_pid_and_current_app(settings: Settings) -> None:
    adb, _ = make(
        settings,
        pidof="4321 4400\n",
        dumpsys_window="  mCurrentFocus=Window{1 u0 com.example.app/com.example.app.Main}\n",
    )
    assert adb.get_pid("com.example.app") == 4321
    assert adb.current_app() == ("com.example.app", "com.example.app.Main")


def test_connect_validates_and_defaults_port(settings: Settings) -> None:
    adb, client = make(settings)
    adb.connect("192.168.1.5")
    assert client.connected == ["192.168.1.5:5555"]
    with pytest.raises(DroidPilotError):
        adb.connect("1.2.3.4;reboot")
