"""High-level, crash-aware device actions.

Every action runs through :meth:`ActionEngine._execute`, which

1. takes a logcat cursor,
2. performs the gesture/command,
3. waits for the UI to settle and re-captures the screen (fresh SoM ids),
4. reports whether the UI changed and any crash/ANR that happened meanwhile.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Literal

from droidpilot.adb_manager import AdbManager, DroidPilotError
from droidpilot.config import Settings, get_settings
from droidpilot.diagnostics import Diagnostics
from droidpilot.models import ActionResult, ScreenState, UIElement
from droidpilot.perception import Perception, find_elements

log = logging.getLogger(__name__)

Direction = Literal["up", "down", "left", "right"]


class ActionEngine:
    def __init__(
        self,
        adb: AdbManager,
        perception: Perception,
        diagnostics: Diagnostics,
        settings: Settings | None = None,
    ) -> None:
        self.adb = adb
        self.perception = perception
        self.diagnostics = diagnostics
        self.settings = settings or get_settings()
        self.observers: list[Callable[[str, ActionResult], None]] = []

    # ------------------------------------------------------------------ core

    def _execute(
        self,
        name: str,
        serial: str | None,
        fn: Callable[[], tuple[bool, str, dict[str, Any]]],
        observe: bool = True,
        screenshot: bool = True,
        settle: float | None = None,
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)
        cursor: int | None
        try:
            cursor = self.diagnostics.cursor(serial)
        except Exception as exc:  # logcat unavailable shouldn't block actions
            log.debug("logcat cursor unavailable: %s", exc)
            cursor = None
        prev = self.perception.last(serial)
        before_hash = prev.state.ui_hash if prev else None
        started = time.monotonic()
        try:
            ok, message, details = fn()
        except DroidPilotError as exc:
            ok, message, details = False, str(exc), {}
        time.sleep(self.settings.ui_settle_seconds if settle is None else settle)
        result = ActionResult(action=name, success=ok, message=message, details=details)
        if observe:
            try:
                cap = self.perception.capture(serial, screenshot=screenshot, annotate=screenshot)
                if before_hash is not None:
                    result.screen_changed = cap.state.ui_hash != before_hash
                if cap.state.annotated_path:
                    result.artifacts.append(cap.state.annotated_path)
                result.details.setdefault("foreground", cap.state.package)
            except Exception as exc:
                result.details["observe_error"] = str(exc)
        if cursor is not None:
            result.new_crashes = self._collect_crashes(serial, cursor)
            if result.new_crashes:
                result.success = False
                result.message += f" — app crashed/ANR'd ({len(result.new_crashes)} event(s))"
        result.duration_ms = int((time.monotonic() - started) * 1000)
        for observer in self.observers:
            try:
                observer(serial, result)
            except Exception as exc:  # pragma: no cover - observers must not break actions
                log.debug("observer failed: %s", exc)
        return result

    def _collect_crashes(self, serial: str, cursor: int) -> list[Any]:
        watcher = self.diagnostics.watcher(serial)
        deadline = time.monotonic() + 3.0
        # Crash blocks finish when logcat goes idle; wait briefly for in-flight ones.
        while time.monotonic() < deadline and watcher.detector.has_pending():
            time.sleep(0.25)
        return watcher.events_since(cursor)

    # --------------------------------------------------------------- targets

    def resolve_target(
        self,
        serial: str,
        som_id: int | None = None,
        text: str | None = None,
        resource_id: str | None = None,
        content_desc: str | None = None,
        x: int | None = None,
        y: int | None = None,
        exact: bool = False,
    ) -> tuple[int, int, UIElement | None]:
        if x is not None and y is not None:
            return int(x), int(y), None
        if som_id is not None:
            cap = self.perception.last(serial)
            if cap is None:
                raise DroidPilotError("No screen captured yet: call get_screen first to get SoM ids.")
            el = cap.state.element(int(som_id))
            if el is None:
                raise DroidPilotError(
                    f"SoM id {som_id} not on the current screen (valid: 1..{len(cap.state.elements)}). "
                    "Call get_screen to refresh."
                )
            cx, cy = el.bounds.center
            return cx, cy, el
        if text is None and resource_id is None and content_desc is None:
            raise DroidPilotError("Provide som_id, text, resource_id, content_desc, or x and y.")
        state = self.perception.capture(serial, screenshot=False, annotate=False, save=False).state
        el = self._find(state, text, resource_id, content_desc, exact)
        if el is None:
            sample = ", ".join(f'"{e.label}"' for e in state.elements[:15] if e.label)
            raise DroidPilotError(
                f"No element matching text={text!r} resource_id={resource_id!r} content_desc={content_desc!r}. "
                f"Visible: {sample or 'none'}"
            )
        cx, cy = el.bounds.center
        return cx, cy, el

    @staticmethod
    def _find(
        state: ScreenState,
        text: str | None,
        resource_id: str | None,
        content_desc: str | None,
        exact: bool = False,
    ) -> UIElement | None:
        for pool in (state.elements, state.static_texts):
            hits = find_elements(pool, text=text, resource_id=resource_id, content_desc=content_desc, exact=exact)
            if hits:
                return hits[0]
        return None

    @staticmethod
    def _describe(el: UIElement | None, x: int, y: int) -> str:
        return el.to_compact() if el is not None else f"({x},{y})"

    # --------------------------------------------------------------- actions

    def tap(
        self,
        serial: str | None = None,
        som_id: int | None = None,
        text: str | None = None,
        resource_id: str | None = None,
        content_desc: str | None = None,
        x: int | None = None,
        y: int | None = None,
        observe: bool = True,
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            cx, cy, el = self.resolve_target(serial, som_id, text, resource_id, content_desc, x, y)
            if el is not None and not el.enabled:
                log.info("Tapping a disabled element: %s", el.to_compact())
            self.adb.tap(cx, cy, serial)
            return True, f"tapped {self._describe(el, cx, cy)}", {"x": cx, "y": cy}

        return self._execute("tap", serial, run, observe=observe)

    def long_press(
        self,
        serial: str | None = None,
        som_id: int | None = None,
        text: str | None = None,
        resource_id: str | None = None,
        x: int | None = None,
        y: int | None = None,
        duration_ms: int = 800,
        observe: bool = True,
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            cx, cy, el = self.resolve_target(serial, som_id, text, resource_id, None, x, y)
            self.adb.long_press(cx, cy, duration_ms, serial)
            return True, f"long-pressed {self._describe(el, cx, cy)} for {duration_ms}ms", {"x": cx, "y": cy}

        return self._execute("long_press", serial, run, observe=observe)

    def input_text(
        self,
        text: str,
        serial: str | None = None,
        som_id: int | None = None,
        resource_id: str | None = None,
        clear: bool = False,
        submit: bool = False,
        observe: bool = True,
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            target = ""
            if som_id is not None or resource_id is not None:
                cx, cy, el = self.resolve_target(serial, som_id=som_id, resource_id=resource_id)
                self.adb.tap(cx, cy, serial)
                time.sleep(0.4)
                target = f" into {self._describe(el, cx, cy)}"
            if clear:
                self.adb.clear_focused_text(serial)
            method = self.adb.input_text(text, serial)
            if submit:
                self.adb.keyevent("enter", serial)
            shown = text if len(text) <= 40 else text[:37] + "..."
            return True, f'typed "{shown}"{target}' + (" + ENTER" if submit else ""), {"method": method}

        return self._execute("input_text", serial, run, observe=observe)

    def swipe(
        self,
        serial: str | None = None,
        direction: Direction | None = None,
        som_id: int | None = None,
        distance: float = 0.6,
        x1: int | None = None,
        y1: int | None = None,
        x2: int | None = None,
        y2: int | None = None,
        duration_ms: int = 300,
        observe: bool = True,
    ) -> ActionResult:
        """Swipe the finger in ``direction`` (finger motion, like a human swipe)."""
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            if None not in (x1, y1, x2, y2):
                coords = (int(x1), int(y1), int(x2), int(y2))  # type: ignore[arg-type]
            elif direction:
                coords = self._swipe_coords(serial, direction, som_id, distance)
            else:
                raise DroidPilotError("Provide direction or x1,y1,x2,y2.")
            self.adb.swipe(*coords, duration_ms=duration_ms, serial=serial)
            return True, f"swiped {direction or ''} {coords}".strip(), {"coords": coords}

        return self._execute("swipe", serial, run, observe=observe)

    def _swipe_coords(
        self, serial: str, direction: str, som_id: int | None, distance: float
    ) -> tuple[int, int, int, int]:
        distance = min(max(distance, 0.1), 0.9)
        if som_id is not None:
            cap = self.perception.last(serial)
            el = cap.state.element(int(som_id)) if cap else None
            if el is None:
                raise DroidPilotError(f"SoM id {som_id} not found; call get_screen first.")
            box = el.bounds
            left, top, right, bottom = box.left, box.top, box.right, box.bottom
        else:
            info = self.adb.device_info(serial)
            cap = self.perception.last(serial)
            w = cap.state.width if cap else (info.screen_width or 1080)
            h = cap.state.height if cap else (info.screen_height or 1920)
            # Avoid status bar / gesture-nav areas, which trigger system UI.
            left, top, right, bottom = int(w * 0.1), int(h * 0.2), int(w * 0.9), int(h * 0.8)
        cx, cy = (left + right) // 2, (top + bottom) // 2
        half_w, half_h = int((right - left) * distance / 2), int((bottom - top) * distance / 2)
        match direction:
            case "up":
                return cx, cy + half_h, cx, cy - half_h
            case "down":
                return cx, cy - half_h, cx, cy + half_h
            case "left":
                return cx + half_w, cy, cx - half_w, cy
            case "right":
                return cx - half_w, cy, cx + half_w, cy
        raise DroidPilotError("direction must be up, down, left or right")

    def scroll_to(
        self,
        serial: str | None = None,
        text: str | None = None,
        resource_id: str | None = None,
        content_desc: str | None = None,
        direction: Direction = "down",
        max_swipes: int = 10,
        observe: bool = True,
    ) -> ActionResult:
        """Scroll the content ``direction`` (down = reveal content below) until the element appears."""
        serial = self.adb.resolve_serial(serial)
        if text is None and resource_id is None and content_desc is None:
            raise DroidPilotError("scroll_to needs text, resource_id or content_desc.")
        finger = {"down": "up", "up": "down", "right": "left", "left": "right"}[direction]

        def run() -> tuple[bool, str, dict[str, Any]]:
            last_hash = None
            for attempt in range(max_swipes + 1):
                state = self.perception.capture(serial, screenshot=False, annotate=False, save=False).state
                el = self._find(state, text, resource_id, content_desc)
                if el is not None:
                    return True, f"found after {attempt} swipe(s): {el.to_compact()}", {"swipes": attempt}
                if state.ui_hash == last_hash:
                    return False, f"reached end of scrollable content after {attempt} swipe(s); not found", {}
                last_hash = state.ui_hash
                scrollables = [e for e in state.elements if e.scrollable]
                container = max(scrollables, key=lambda e: e.bounds.area) if scrollables else None
                coords = self._swipe_coords(serial, finger, container.som_id if container else None, 0.6)
                self.adb.swipe(*coords, duration_ms=400, serial=serial)
                time.sleep(0.6)
            return False, f"not found after {max_swipes} swipes", {"swipes": max_swipes}

        return self._execute("scroll_to", serial, run, observe=observe)

    def press_key(
        self, key: str, serial: str | None = None, long_press: bool = False, observe: bool = True
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            code = self.adb.keyevent(key, serial, long_press=long_press)
            return True, f"pressed {code}", {"keycode": code}

        return self._execute("press_key", serial, run, observe=observe)

    def rotate(self, orientation: str, serial: str | None = None, observe: bool = True) -> ActionResult:
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            r = self.adb.rotate(orientation, serial)
            return r.success, r.message, r.details

        return self._execute("rotate", serial, run, observe=observe, settle=1.5)

    def open_deep_link(
        self, uri: str, package: str | None = None, serial: str | None = None, observe: bool = True
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)

        def run() -> tuple[bool, str, dict[str, Any]]:
            r = self.adb.open_deep_link(uri, package, serial)
            return r.success, r.message, r.details

        return self._execute("open_deep_link", serial, run, observe=observe, settle=1.5)

    def launch_app(
        self,
        package: str,
        activity: str | None = None,
        serial: str | None = None,
        clear_data: bool = False,
        stop_first: bool = True,
        observe: bool = True,
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)
        self.diagnostics.watcher(serial)  # start listening before the process starts

        def run() -> tuple[bool, str, dict[str, Any]]:
            r = self.adb.launch_app(package, activity, serial, clear_data=clear_data, stop_first=stop_first)
            return r.success, r.message, r.details

        result = self._execute("launch_app", serial, run, observe=observe, settle=2.0)
        try:
            pid = self.diagnostics.track_package(package, serial)
            result.details["pid"] = pid
            if pid is None and result.success:
                result.success = False
                result.message += " — but the process is not running (crashed on start?)"
        except Exception as exc:
            log.debug("track_package failed: %s", exc)
        return result

    def wait_for(
        self,
        serial: str | None = None,
        text: str | None = None,
        resource_id: str | None = None,
        content_desc: str | None = None,
        timeout: float = 10.0,
        gone: bool = False,
        observe: bool = True,
    ) -> ActionResult:
        serial = self.adb.resolve_serial(serial)
        if text is None and resource_id is None and content_desc is None:
            raise DroidPilotError("wait_for needs text, resource_id or content_desc.")

        def run() -> tuple[bool, str, dict[str, Any]]:
            deadline = time.monotonic() + max(0.5, timeout)
            polls = 0
            while True:
                polls += 1
                state = self.perception.capture(serial, screenshot=False, annotate=False, save=False).state
                present = self._find(state, text, resource_id, content_desc) is not None
                if present != gone:
                    verb = "disappeared" if gone else "appeared"
                    return True, f"element {verb} after {polls} poll(s)", {"polls": polls}
                if time.monotonic() >= deadline:
                    verb = "still present" if gone else "did not appear"
                    return False, f"element {verb} within {timeout}s", {"polls": polls}
                time.sleep(0.5)

        return self._execute("wait_for", serial, run, observe=observe, settle=0)
