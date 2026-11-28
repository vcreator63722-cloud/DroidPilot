"""DroidPilot MCP server.

Exposes device control, perception, diagnostics and QA reporting as MCP tools.
Run with ``droidpilot-mcp`` (stdio, default) or
``droidpilot-mcp --transport streamable-http --port 8765``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable
from typing import Any, Literal, TypeVar

try:  # mcp >= 2: FastMCP was renamed to MCPServer
    from mcp.server.mcpserver import Image
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError

    _MCP_V2 = True
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP, Image  # type: ignore[no-redef,attr-defined,unused-ignore]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef,unused-ignore]

    _MCP_V2 = False

from droidpilot import __version__
from droidpilot.adb_manager import DroidPilotError
from droidpilot.config import get_settings
from droidpilot.models import ActionResult, DeviceInfo
from droidpilot.perception import Capture
from droidpilot.qa_runner import DroidPilot, crash_list_text, report_summary

log = logging.getLogger("droidpilot.mcp")

T = TypeVar("T")

INSTRUCTIONS = """\
DroidPilot gives you eyes, hands and ears on a real Android device or emulator.

Recommended loop:
1. list_devices (or boot_emulator / start_redroid / connect_device) to get a target.
2. install_apk with the freshly built APK, then start_qa_session(package=...) which
   clears data, launches the app and starts crash monitoring.
3. get_screen → read the compact UI tree; every interactive element has a [N]
   Set-of-Mark id that matches the numbered boxes on the screenshot.
4. Act with tap(som_id=N), input_text(...), scroll_to(...), press_key("back"), etc.
   Every action re-reads the screen (ids change after each action!) and reports any
   crash/ANR it caused with a stack trace.
5. On a crash: read the "First app frame", fix the code, rebuild, reinstall, retest.
6. end_qa_session → qa_report.md with verdict, crashes, steps, screenshots, perf.

When several devices are connected pass `serial` to every tool.
"""

mcp = FastMCP("droidpilot", instructions=INSTRUCTIONS)

_pilot: DroidPilot | None = None


def tool() -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a tool that returns plain text/image content.

    Structured output is disabled: results are prose for the LLM, and mixed
    text+image lists cannot be serialised as structured JSON.
    """
    return mcp.tool(structured_output=False)


def get_pilot() -> DroidPilot:
    global _pilot
    if _pilot is None:
        _pilot = DroidPilot(get_settings())
    return _pilot


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run blocking ADB work off the event loop so the server stays responsive.

    Failures are re-raised as ToolError so the agent sees the actual message
    (mcp 2.x otherwise replaces unexpected exceptions with a generic error).
    """
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except ToolError:
        raise
    except DroidPilotError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        log.exception("tool failure")
        message = f"{type(exc).__name__}: {exc}"
        if "connect to adb server" in str(exc):
            message += " — start it with `adb start-server` (or run the `doctor` tool)."
        raise ToolError(message) from exc


def _image(cap: Capture) -> Image | None:
    settings = get_pilot().settings
    data = cap.agent_image(settings)
    if data is None:
        return None
    return Image(data=data, format=settings.screenshot_format)


def _screen_text(cap: Capture, include_static_text: bool = True) -> str:
    st = cap.state
    lines = [st.compact_tree(include_static_text)]
    if st.keyboard_visible:
        lines.append("(soft keyboard is visible — press_key('back') hides it)")
    if st.annotated_path:
        lines.append(f"annotated screenshot: {st.annotated_path}")
    return "\n".join(lines)


def _action_payload(
    result: ActionResult, serial: str | None, return_screen: bool, return_image: bool
) -> str | list[Any]:
    text = result.to_text()
    if not (return_screen or return_image):
        return text
    pilot = get_pilot()
    try:
        cap = pilot.perception.last(pilot.adb.resolve_serial(serial))
    except Exception:
        cap = None
    if cap is None:
        return text
    text += "\n\n--- current screen ---\n" + _screen_text(cap)
    img = _image(cap) if return_image else None
    return [text, img] if img is not None else text


def _devices_text(devices: list[DeviceInfo]) -> str:
    if not devices:
        return "No devices. Connect via USB, `connect_device`, `boot_emulator` or `start_redroid`."
    return "\n".join(d.describe() for d in devices)


# ---------------------------------------------------------------------------
# Environment & devices
# ---------------------------------------------------------------------------


@tool()
async def doctor() -> str:
    """Check the DroidPilot environment: adb server, devices, uiautomator2, Android SDK, Docker."""
    checks = await _run(get_pilot().doctor)
    return "\n".join(
        f"{'✅' if c['ok'] else ('❌' if c['required'] else '⚪')} {c['check']}: {c['detail']}" for c in checks
    )


@tool()
async def list_devices() -> str:
    """List connected Android targets (USB, Wi-Fi, emulator, Redroid) with model, API level and screen size."""
    return _devices_text(await _run(get_pilot().adb.list_devices))


@tool()
async def connect_device(address: str) -> str:
    """Connect to a device over TCP/IP (Wireless ADB or Redroid), e.g. "192.168.1.20:5555"."""
    pilot = get_pilot()
    out = await _run(pilot.adb.connect, address)
    serial = address if ":" in address else f"{address}:5555"
    info = await _run(pilot.adb.wait_for_boot, serial, 60)
    return f"{out}\n{info.describe()}"


@tool()
async def pair_device(address: str, code: str) -> str:
    """Pair an Android 11+ device for Wireless debugging (address and 6-digit code from the pairing dialog)."""
    return await _run(get_pilot().adb.pair, address, code)


@tool()
async def disconnect_device(address: str) -> str:
    """Disconnect a TCP/IP device."""
    return await _run(get_pilot().adb.disconnect, address)


@tool()
async def list_avds() -> str:
    """List Android Virtual Devices available to the local Android SDK emulator."""
    avds = await _run(get_pilot().emulators.list_avds)
    return "\n".join(avds) if avds else "No AVDs found (or emulator not installed). Use create_avd or start_redroid."


@tool()
async def create_avd(
    name: str,
    system_image: str = "system-images;android-34;google_apis;x86_64",
    device: str = "pixel_6",
) -> str:
    """Create an AVD (downloads the system image with sdkmanager if needed; can take minutes)."""
    return f"Created AVD {await _run(get_pilot().emulators.create_avd, name, system_image, device)}"


@tool()
async def boot_emulator(avd_name: str, headless: bool = True, wipe_data: bool = False, cold_boot: bool = False) -> str:
    """Boot a local AVD (headless by default) and wait until Android has fully booted."""
    info = await _run(
        get_pilot().emulators.boot_avd, avd_name, headless=headless, wipe_data=wipe_data, cold_boot=cold_boot
    )
    return f"Booted: {info.describe() if isinstance(info, DeviceInfo) else info}"


@tool()
async def stop_emulator(serial: str) -> str:
    """Shut down an emulator by serial (e.g. emulator-5554)."""
    return await _run(get_pilot().emulators.stop_emulator, serial)


@tool()
async def start_redroid(android_version: str = "14", port: int = 5555) -> str:
    """Start a headless Android container (Redroid via Docker, Linux hosts) and connect ADB to it."""
    info = await _run(get_pilot().emulators.start_redroid, android_version, port)
    return f"Redroid ready: {info.describe() if isinstance(info, DeviceInfo) else info}"


@tool()
async def stop_redroid(port: int = 5555) -> str:
    """Stop the Redroid container started by start_redroid."""
    return await _run(get_pilot().emulators.stop_redroid, port)


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------


@tool()
async def install_apk(
    apk_path: str, serial: str | None = None, grant_permissions: bool = True, allow_downgrade: bool = False
) -> str:
    """Install (or reinstall, keeping data) an APK from the host, e.g. app/build/outputs/apk/debug/app-debug.apk.

    Runtime permissions are granted by default (grant_permissions=false to test permission flows).
    """
    res = await _run(
        get_pilot().adb.install_apk,
        apk_path,
        serial,
        grant_permissions=grant_permissions,
        allow_downgrade=allow_downgrade,
    )
    return res.to_text() + (f"\npackage={res.details['package']}" if res.details.get("package") else "")


@tool()
async def uninstall_app(package: str, serial: str | None = None, keep_data: bool = False) -> str:
    """Uninstall an app by package name."""
    return (await _run(get_pilot().adb.uninstall, package, serial, keep_data)).to_text()


@tool()
async def launch_app(
    package: str,
    activity: str | None = None,
    clear_data: bool = False,
    serial: str | None = None,
    return_image: bool = False,
) -> str | list[Any]:
    """Force-stop then launch an app (launcher activity unless `activity` is given), with crash monitoring.

    Reports cold-start time and any crash on startup. clear_data=true starts from a fresh install state.
    """
    res = await _run(get_pilot().actions.launch_app, package, activity, serial, clear_data)
    return _action_payload(res, serial, True, return_image)


@tool()
async def stop_app(package: str, serial: str | None = None) -> str:
    """Force-stop an app."""
    await _run(get_pilot().adb.stop_app, package, serial)
    return f"force-stopped {package}"


@tool()
async def clear_app_data(package: str, serial: str | None = None) -> str:
    """Wipe an app's data and cache (pm clear) to reset it to first-launch state."""
    ok = await _run(get_pilot().adb.clear_data, package, serial)
    return f"cleared data for {package}" if ok else f"pm clear failed for {package}"


@tool()
async def list_packages(contains: str = "", third_party_only: bool = True, serial: str | None = None) -> str:
    """List installed package names, optionally filtered by substring."""
    pkgs = await _run(get_pilot().adb.list_packages, serial, third_party_only, contains)
    return "\n".join(pkgs) or "no matching packages"


@tool()
async def get_current_app(serial: str | None = None) -> str:
    """Return the foreground package and activity."""
    pkg, act = await _run(get_pilot().adb.current_app, serial)
    return f"package={pkg} activity={act}"


# ---------------------------------------------------------------------------
# Perception
# ---------------------------------------------------------------------------


@tool()
async def get_screen(
    serial: str | None = None, include_image: bool = True, annotated: bool = True, include_static_text: bool = True
) -> str | list[Any]:
    """See the screen: compact UI tree with [N] Set-of-Mark ids plus an annotated screenshot.

    Use the [N] ids with tap/long_press/input_text/swipe. Ids are only valid for the latest
    capture; every action refreshes them. Lines starting with "·" are static text (not tappable ids,
    but tap(text=...) still works).
    """
    cap = await _run(get_pilot().perception.capture, serial, screenshot=True, annotate=annotated)
    text = _screen_text(cap, include_static_text)
    img = _image(cap) if include_image else None
    return [text, img] if img is not None else text


# ---------------------------------------------------------------------------
# Interaction
# ---------------------------------------------------------------------------


@tool()
async def tap(
    som_id: int | None = None,
    text: str | None = None,
    resource_id: str | None = None,
    content_desc: str | None = None,
    x: int | None = None,
    y: int | None = None,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Tap an element by SoM id (preferred), visible text, resource-id, content-description, or raw x/y pixels."""
    res = await _run(
        get_pilot().actions.tap,
        serial,
        som_id=som_id,
        text=text,
        resource_id=resource_id,
        content_desc=content_desc,
        x=x,
        y=y,
    )
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def long_press(
    som_id: int | None = None,
    text: str | None = None,
    resource_id: str | None = None,
    x: int | None = None,
    y: int | None = None,
    duration_ms: int = 800,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Long-press an element (context menus, drag handles, selection mode)."""
    res = await _run(
        get_pilot().actions.long_press,
        serial,
        som_id=som_id,
        text=text,
        resource_id=resource_id,
        x=x,
        y=y,
        duration_ms=duration_ms,
    )
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def input_text(
    text: str,
    som_id: int | None = None,
    resource_id: str | None = None,
    clear: bool = False,
    submit: bool = False,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Type text. Targets the field given by som_id/resource_id (tapping it first) or the focused field.

    clear=true empties the field first; submit=true presses ENTER afterwards.
    """
    res = await _run(
        get_pilot().actions.input_text, text, serial, som_id=som_id, resource_id=resource_id, clear=clear, submit=submit
    )
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def swipe(
    direction: Literal["up", "down", "left", "right"] | None = None,
    som_id: int | None = None,
    distance: float = 0.6,
    x1: int | None = None,
    y1: int | None = None,
    x2: int | None = None,
    y2: int | None = None,
    duration_ms: int = 300,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Swipe the finger in a direction (finger "up" scrolls content down), within som_id's bounds or the screen.

    Or give explicit x1,y1 → x2,y2. distance is the fraction of the area to travel (0.1-0.9).
    """
    res = await _run(
        get_pilot().actions.swipe,
        serial,
        direction=direction,
        som_id=som_id,
        distance=distance,
        x1=x1,
        y1=y1,
        x2=x2,
        y2=y2,
        duration_ms=duration_ms,
    )
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def scroll_to(
    text: str | None = None,
    resource_id: str | None = None,
    content_desc: str | None = None,
    direction: Literal["up", "down", "left", "right"] = "down",
    max_swipes: int = 10,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Scroll content in `direction` (down = reveal content below) until an element is visible; stops at the end."""
    res = await _run(
        get_pilot().actions.scroll_to,
        serial,
        text=text,
        resource_id=resource_id,
        content_desc=content_desc,
        direction=direction,
        max_swipes=max_swipes,
    )
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def press_key(
    key: str,
    long_press: bool = False,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Press a key: back, home, enter, recent, delete, tab, menu, power, volume_up/down,
    up/down/left/right (D-pad), or any KEYCODE_* name."""
    res = await _run(get_pilot().actions.press_key, key, serial, long_press)
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def rotate_screen(
    orientation: Literal["portrait", "landscape", "reverse_portrait", "reverse_landscape", "auto"],
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Rotate the device (tests configuration changes / state restoration — a classic crash source)."""
    res = await _run(get_pilot().actions.rotate, orientation, serial)
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def open_deep_link(
    uri: str,
    package: str | None = None,
    serial: str | None = None,
    return_screen: bool = True,
    return_image: bool = False,
) -> str | list[Any]:
    """Open a deep link / app link (ACTION_VIEW), optionally restricted to a package, e.g. "myapp://product/42"."""
    res = await _run(get_pilot().actions.open_deep_link, uri, package, serial)
    return _action_payload(res, serial, return_screen, return_image)


@tool()
async def wait_for_element(
    text: str | None = None,
    resource_id: str | None = None,
    content_desc: str | None = None,
    timeout_seconds: float = 10.0,
    gone: bool = False,
    serial: str | None = None,
    return_screen: bool = True,
) -> str | list[Any]:
    """Wait until an element appears (or disappears with gone=true), e.g. after a network request or spinner."""
    res = await _run(
        get_pilot().actions.wait_for,
        serial,
        text=text,
        resource_id=resource_id,
        content_desc=content_desc,
        timeout=timeout_seconds,
        gone=gone,
    )
    return _action_payload(res, serial, return_screen, False)


# ---------------------------------------------------------------------------
# Device conditions
# ---------------------------------------------------------------------------


@tool()
async def set_network(
    wifi: bool | None = None,
    mobile_data: bool | None = None,
    airplane_mode: bool | None = None,
    serial: str | None = None,
) -> str:
    """Toggle Wi-Fi, mobile data and/or airplane mode to test offline and flaky-network behaviour."""
    res = await _run(get_pilot().adb.set_network, serial, wifi, mobile_data, airplane_mode)
    return f"{res.message}\nstatus: {res.details}"


@tool()
async def set_permission(package: str, permission: str, grant: bool = True, serial: str | None = None) -> str:
    """Grant or revoke a runtime permission (e.g. CAMERA, ACCESS_FINE_LOCATION, POST_NOTIFICATIONS)."""
    return (await _run(get_pilot().adb.set_permission, package, permission, grant, serial)).to_text()


@tool()
async def list_permissions(package: str, serial: str | None = None) -> str:
    """List an app's requested permissions and whether each is granted."""
    perms = await _run(get_pilot().adb.list_permissions, package, serial)
    if not perms:
        return "no permissions found"
    return "\n".join(
        f"{p}: {'granted' if g else ('denied' if g is False else 'requested')}" for p, g in sorted(perms.items())
    )


@tool()
async def set_location(latitude: float, longitude: float, serial: str | None = None) -> str:
    """Inject a mock GPS location (emulator console on AVDs, test providers on Android 12+ devices)."""
    return (await _run(get_pilot().adb.set_location, latitude, longitude, serial)).to_text()


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


@tool()
async def get_crashes(
    package: str | None = None,
    include_non_fatal: bool = False,
    since_session_start: bool = True,
    serial: str | None = None,
) -> str:
    """Return crashes/ANRs captured by the background logcat watcher, with stack traces.

    By default only events since the active QA session began; include_non_fatal adds logged exceptions.
    """
    pilot = get_pilot()

    def work() -> str:
        sid = pilot.adb.resolve_serial(serial)
        watcher = pilot.diagnostics.watcher(sid)
        watcher.flush_pending()
        session = pilot.qa.active_session(sid)
        cursor = session.crash_cursor if (session and since_session_start) else 0
        return crash_list_text(
            watcher.events_since(
                cursor, package=package or (session.package if session else None), include_errors=include_non_fatal
            )
        )

    return await _run(work)


@tool()
async def get_logs(
    package: str | None = None,
    min_level: Literal["V", "D", "I", "W", "E", "F"] = "W",
    contains: str | None = None,
    limit: int = 150,
    serial: str | None = None,
) -> str:
    """Recent logcat lines from the ring buffer, filtered by app process, level and substring."""
    lines = await _run(
        get_pilot().diagnostics.recent_logs, serial, package, max(1, min(limit, 1000)), min_level, contains
    )
    return "\n".join(lines) or "no matching log lines (the watcher starts on first use; retry after an action)"


@tool()
async def get_performance(package: str, reset_frame_stats: bool = True, serial: str | None = None) -> str:
    """Memory (PSS, Java/native heap) and rendering stats (frames, jank %, percentiles, FPS) for an app.

    reset_frame_stats=true starts a fresh frame window, so the next call measures only what happened in between.
    """
    pilot = get_pilot()
    snap = await _run(pilot.diagnostics.perf_snapshot, package, serial, reset_frame_stats)
    session = pilot.qa.active_session(serial)
    if session and session.package == package:
        with session.lock:
            session.perf_samples.append(snap)
    return snap.summary() + "\n" + snap.model_dump_json(indent=2, exclude_none=True)


@tool()
async def start_screen_recording(max_seconds: int = 180, serial: str | None = None) -> str:
    """Start recording the screen to MP4 (max 180 s, Android limit). Stop with stop_screen_recording."""
    pilot = get_pilot()
    session = pilot.qa.active_session(serial)
    out_dir = session.dir / "recordings" if session else None
    path = await _run(pilot.diagnostics.start_recording, serial, out_dir, max_seconds)
    if session:
        session.recordings.append(path)
    return f"recording… will be saved to {path}"


@tool()
async def stop_screen_recording(serial: str | None = None) -> str:
    """Stop the screen recording and pull the MP4 to the artifact directory."""
    path = await _run(get_pilot().diagnostics.stop_recording, serial)
    return f"saved {path}" if path else "no recording was running (or pull failed)"


# ---------------------------------------------------------------------------
# QA sessions
# ---------------------------------------------------------------------------


@tool()
async def start_qa_session(
    package: str,
    apk_path: str | None = None,
    clear_data: bool = True,
    launch: bool = True,
    record_video: bool = False,
    name: str = "",
    serial: str | None = None,
) -> str | list[Any]:
    """Begin a recorded QA session: optional install, clear data, launch, crash watch and step logging.

    Every subsequent action on this device is recorded as a report step until end_qa_session.
    """
    pilot = get_pilot()
    session, setup = await _run(
        pilot.qa.start_session, package, serial, apk_path, clear_data, launch, record_video, name
    )
    text = [f"QA session {session.id} started for {package} on {session.serial}", f"artifacts: {session.dir}"]
    text += [r.to_text() for r in setup]
    cap = pilot.perception.last(session.serial)
    if cap is not None and launch:
        text.append("\n--- current screen ---\n" + _screen_text(cap))
        img = _image(cap)
        if img is not None:
            return ["\n".join(text), img]
    return "\n".join(text)


@tool()
async def add_qa_finding(
    title: str,
    severity: Literal["critical", "high", "medium", "low", "info"] = "medium",
    details: str = "",
    attach_screenshot: bool = True,
    serial: str | None = None,
) -> str:
    """Record a visual/UX/functional bug you noticed (layout overlap, wrong text, broken flow...) in the report.

    critical/high findings make the session verdict FAIL.
    """
    finding = await _run(get_pilot().qa.add_finding, title, severity, details, None, serial, attach_screenshot)
    return f"finding recorded: [{finding.severity.value}] {finding.title}"


@tool()
async def end_qa_session(serial: str | None = None) -> str:
    """Finish the active QA session and write qa_report.md + report.json (verdict, crashes, steps, perf)."""
    report = await _run(get_pilot().qa.end_session, None, serial)
    return report_summary(report)


@tool()
async def run_monkey_test(
    package: str, events: int = 500, throttle_ms: int = 100, seed: int | None = None, serial: str | None = None
) -> str:
    """Stress-test with Android's monkey (random taps/swipes/keys confined to the app). Reports crashes/ANRs + seed."""
    res = await _run(get_pilot().qa.run_monkey, package, events, throttle_ms, seed, serial)
    return res.to_text()


@tool()
async def explore_app(
    package: str,
    max_steps: int = 30,
    apk_path: str | None = None,
    clear_data: bool = True,
    allow_destructive: bool = False,
    record_video: bool = False,
    seed: int | None = None,
    serial: str | None = None,
) -> str:
    """Autonomously crawl the app: fill inputs, tap each untried element, back out, relaunch after crashes.

    Skips destructive-looking buttons (logout, delete, buy...) unless allow_destructive=true.
    Produces a full QA report when it runs its own session.
    """
    report = await _run(
        get_pilot().qa.explore,
        package,
        serial,
        max_steps,
        seed,
        clear_data,
        allow_destructive,
        "DroidPilot test",
        record_video,
        apk_path,
    )
    return report_summary(report)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8765) -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("DroidPilot-MCP %s starting (%s)", __version__, transport)
    if transport == "stdio":
        mcp.run("stdio")
        return
    if host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("Serving on %s: anyone who can reach this port can control your devices.", host)
    if _MCP_V2:
        mcp.run("streamable-http", host=host, port=port)
    else:
        mcp.settings.host = host  # type: ignore[attr-defined]
        mcp.settings.port = port  # type: ignore[attr-defined]
        mcp.run("streamable-http")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="droidpilot-mcp", description="DroidPilot MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--version", action="version", version=f"droidpilot-mcp {__version__}")
    args = parser.parse_args(argv)
    try:
        run(args.transport, args.host, args.port)
    finally:
        if _pilot is not None:
            _pilot.close()


if __name__ == "__main__":
    main()
