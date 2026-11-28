"""Runtime diagnostics: logcat crash/ANR detection, memory & frame stats, screen recording.

A background :class:`LogcatWatcher` per device streams ``logcat -v threadtime`` into
a ring buffer and a :class:`CrashDetector` state machine. Actions take a cursor
before running and ask for events after it, so every action result automatically
reports any crash or ANR it triggered.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from droidpilot.config import Settings, get_settings
from droidpilot.models import CrashEvent, CrashType, GfxInfo, MemInfo, PerfSnapshot

if TYPE_CHECKING:  # pragma: no cover
    from droidpilot.adb_manager import AdbManager

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Logcat line parsing
# ---------------------------------------------------------------------------

_THREADTIME_RE = re.compile(
    r"^(?P<date>\d\d-\d\d)\s+(?P<time>\d\d:\d\d:\d\d\.\d+)\s+(?P<pid>\d+)\s+(?P<tid>\d+)\s+"
    r"(?P<level>[VDIWEFA])\s+(?P<tag>.*?)\s*:\s?(?P<msg>.*)$"
)
_LEVELS = "VDIWEFA"


@dataclass(frozen=True)
class LogLine:
    timestamp: str
    pid: int
    tid: int
    level: str
    tag: str
    message: str
    raw: str


def parse_logcat_line(line: str) -> LogLine | None:
    m = _THREADTIME_RE.match(line.rstrip("\r\n"))
    if not m:
        return None
    return LogLine(
        timestamp=f"{m.group('date')} {m.group('time')}",
        pid=int(m.group("pid")),
        tid=int(m.group("tid")),
        level=m.group("level"),
        tag=m.group("tag").strip(),
        message=m.group("msg"),
        raw=line.rstrip("\r\n"),
    )


_STACK_LINE_RE = re.compile(r"^\s*(at |Caused by:|\.\.\. \d+ more|Suppressed:)")
_EXCEPTION_RE = re.compile(r"\b([a-zA-Z_$][\w$]*\.)+[\w$]*(Exception|Error|Throwable)\b")
_PROCESS_RE = re.compile(r"Process:\s*(?P<pkg>[\w.:]+),\s*PID:\s*(?P<pid>\d+)")
_NATIVE_PID_RE = re.compile(r"pid:\s*(?P<pid>\d+),\s*tid:\s*\d+,\s*name:.*?>>>\s*(?P<pkg>[\w.:]+)\s*<<<")
_SIGNAL_RE = re.compile(r"signal\s+\d+\s+\(\w+\).*")
_LIBC_FATAL_RE = re.compile(r"Fatal signal \d+ \((?P<sig>\w+)\).*?pid (?P<pid>\d+) \((?P<pkg>[^)]+)\)")
_ANR_RE = re.compile(r"ANR in (?P<pkg>[\w.:]+)")


@dataclass
class _Block:
    kind: CrashType
    key: int  # pid that "owns" the block's log lines (crash_dump/system_server for native/ANR)
    tag: str
    lines: list[LogLine]
    last_feed: float
    foreign_since: int = 0


class CrashDetector:
    """Incremental state machine turning logcat lines into :class:`CrashEvent` objects."""

    def __init__(self, idle_flush_seconds: float = 1.5, foreign_line_limit: int = 200) -> None:
        self.idle_flush_seconds = idle_flush_seconds
        self.foreign_line_limit = foreign_line_limit
        self._blocks: list[_Block] = []
        self._pending_native: dict[int, tuple[LogLine, float]] = {}
        self.app_pids: dict[int, str] = {}

    # Public API -------------------------------------------------------------------

    def feed(self, line: str | LogLine, now: float | None = None) -> list[CrashEvent]:
        now = time.monotonic() if now is None else now
        parsed = line if isinstance(line, LogLine) else parse_logcat_line(line)
        if parsed is None:
            return []
        out: list[CrashEvent] = []
        consumed = False
        for block in list(self._blocks):
            if parsed.pid == block.key and parsed.tag == block.tag:
                if block.kind is CrashType.ERROR_LOG:
                    # Log.e(tag, msg, throwable): message line, exception line, then frames.
                    continues = bool(_STACK_LINE_RE.match(parsed.message)) or (
                        len(block.lines) == 1 and _EXCEPTION_RE.search(parsed.message) is not None
                    )
                else:
                    continues = self._starts_block(parsed) is None
                if not continues:
                    out.extend(self._finish(block))
                    continue
                block.lines.append(parsed)
                block.last_feed = now
                block.foreign_since = 0
                consumed = True
            elif parsed.pid == block.key:
                out.extend(self._finish(block))  # same process moved on to other tags
            else:
                block.foreign_since += 1
                if block.foreign_since > self.foreign_line_limit:
                    out.extend(self._finish(block))
        if not consumed:
            kind = self._starts_block(parsed)
            if kind is not None:
                self._blocks.append(_Block(kind=kind, key=parsed.pid, tag=parsed.tag, lines=[parsed], last_feed=now))
            elif parsed.tag == "libc":
                m = _LIBC_FATAL_RE.search(parsed.message)
                if m:
                    self._pending_native[int(m.group("pid"))] = (parsed, now)
        out.extend(self.poll(now))
        return out

    def poll(self, now: float | None = None) -> list[CrashEvent]:
        """Finish blocks that have been idle; call periodically from the reader loop."""
        now = time.monotonic() if now is None else now
        out: list[CrashEvent] = []
        for block in list(self._blocks):
            if now - block.last_feed >= self.idle_flush_seconds:
                out.extend(self._finish(block))
        for pid, (line, ts) in list(self._pending_native.items()):
            if now - ts >= max(3.0, self.idle_flush_seconds * 2):
                self._pending_native.pop(pid, None)
                out.append(self._libc_event(line))
        return out

    def has_pending(self) -> bool:
        """True while a crash/ANR block is still being assembled."""
        return any(b.kind.is_fatal for b in self._blocks) or bool(self._pending_native)

    def flush(self) -> list[CrashEvent]:
        out: list[CrashEvent] = []
        for block in list(self._blocks):
            out.extend(self._finish(block))
        for line, _ in list(self._pending_native.values()):
            out.append(self._libc_event(line))
        self._pending_native.clear()
        return out

    # Internals ------------------------------------------------------------------

    def _starts_block(self, line: LogLine) -> CrashType | None:
        msg = line.message
        if line.tag == "AndroidRuntime" and msg.startswith("FATAL EXCEPTION"):
            return CrashType.JAVA_CRASH
        if line.tag in ("DEBUG", "crash_dump64", "crash_dump32", "tombstoned") and msg.startswith("*** ***"):
            return CrashType.NATIVE_CRASH
        if line.tag == "ActivityManager" and _ANR_RE.match(msg.strip()):
            return CrashType.ANR
        if (
            line.pid in self.app_pids
            and (line.level in ("E", "F") or line.tag == "System.err")
            and line.tag != "AndroidRuntime"
            and _EXCEPTION_RE.search(msg)
        ):
            return CrashType.ERROR_LOG
        return None

    def _finish(self, block: _Block) -> list[CrashEvent]:
        if block in self._blocks:
            self._blocks.remove(block)
        builders: dict[CrashType, Callable[[_Block], CrashEvent | None]] = {
            CrashType.JAVA_CRASH: self._java_event,
            CrashType.NATIVE_CRASH: self._native_event,
            CrashType.ANR: self._anr_event,
            CrashType.ERROR_LOG: self._error_event,
        }
        event = builders[block.kind](block)
        if event is None:
            return []
        if event.type is CrashType.NATIVE_CRASH and event.pid is not None:
            self._pending_native.pop(event.pid, None)
        return [event]

    @staticmethod
    def _raw(block: _Block) -> str:
        return "\n".join(line.raw for line in block.lines)

    def _java_event(self, block: _Block) -> CrashEvent:
        msgs = [line.message for line in block.lines]
        package, pid = None, block.key
        exception_line = None
        stack: list[str] = []
        for msg in msgs[1:]:
            m = _PROCESS_RE.search(msg)
            if m:
                package, pid = m.group("pkg"), int(m.group("pid"))
                continue
            stripped = msg.strip()
            if _STACK_LINE_RE.match(msg):
                stack.append(stripped)
            elif exception_line is None and stripped:
                exception_line = stripped
            elif exception_line is not None and not stack and stripped:
                exception_line += " " + stripped  # multi-line exception message
        exc_class, message = _split_exception(exception_line or "")
        return CrashEvent(
            type=CrashType.JAVA_CRASH,
            package=package or self.app_pids.get(pid),
            pid=pid,
            timestamp=block.lines[0].timestamp,
            headline=exception_line or msgs[0],
            exception_class=exc_class,
            message=message,
            stack_trace=stack,
            raw=self._raw(block),
        )

    def _native_event(self, block: _Block) -> CrashEvent:
        package, pid, signal, abort = None, None, None, None
        stack: list[str] = []
        for line in block.lines:
            msg = line.message.strip()
            m = _NATIVE_PID_RE.search(msg)
            if m:
                pid, package = int(m.group("pid")), m.group("pkg")
            elif msg.startswith("signal ") and signal is None:
                sm = _SIGNAL_RE.search(msg)
                signal = sm.group(0) if sm else msg
            elif msg.startswith("Abort message:"):
                abort = msg.split(":", 1)[1].strip().strip("'")
            elif msg.startswith("#") and " pc " in msg:
                stack.append(msg)
        headline = signal or "native crash"
        if abort:
            headline += f" — {abort}"
        return CrashEvent(
            type=CrashType.NATIVE_CRASH,
            package=package,
            pid=pid,
            timestamp=block.lines[0].timestamp,
            headline=headline,
            exception_class=signal.split("(")[1].split(")")[0] if signal and "(" in signal else None,
            message=abort,
            stack_trace=stack,
            raw=self._raw(block),
        )

    @staticmethod
    def _libc_event(line: LogLine) -> CrashEvent:
        m = _LIBC_FATAL_RE.search(line.message)
        return CrashEvent(
            type=CrashType.NATIVE_CRASH,
            package=m.group("pkg") if m else None,
            pid=int(m.group("pid")) if m else line.pid,
            timestamp=line.timestamp,
            headline=line.message.strip(),
            exception_class=m.group("sig") if m else None,
            raw=line.raw,
        )

    def _anr_event(self, block: _Block) -> CrashEvent:
        first = block.lines[0].message.strip()
        m = _ANR_RE.match(first)
        package = m.group("pkg") if m else None
        pid, reason = None, None
        for line in block.lines[1:]:
            msg = line.message.strip()
            if msg.startswith("PID:") and msg[4:].strip().isdigit():
                pid = int(msg[4:].strip())
            elif msg.startswith("Reason:"):
                reason = msg.split(":", 1)[1].strip()
        return CrashEvent(
            type=CrashType.ANR,
            package=package,
            pid=pid,
            timestamp=block.lines[0].timestamp,
            headline=reason or first,
            message=first,
            stack_trace=[line.message.strip() for line in block.lines[1:40]],
            raw=self._raw(block),
        )

    def _error_event(self, block: _Block) -> CrashEvent:
        first = block.lines[0].message.strip()
        m = _EXCEPTION_RE.search(first)
        exc_class = m.group(0) if m else None
        return CrashEvent(
            type=CrashType.ERROR_LOG,
            package=self.app_pids.get(block.key),
            pid=block.key,
            timestamp=block.lines[0].timestamp,
            headline=f"{block.tag}: {first}",
            exception_class=exc_class,
            message=first,
            stack_trace=[line.message.strip() for line in block.lines[1:]],
            raw=self._raw(block),
        )


def _split_exception(line: str) -> tuple[str | None, str | None]:
    if not line:
        return None, None
    head, sep, rest = line.partition(": ")
    if re.fullmatch(r"([\w$]+\.)*[\w$]+", head):
        return head, rest if sep else None
    m = _EXCEPTION_RE.search(line)
    return (m.group(0) if m else None), line


# ---------------------------------------------------------------------------
# Ring buffer watcher
# ---------------------------------------------------------------------------

LineSource = Callable[[threading.Event], Iterable[str | None]]


class LogcatWatcher:
    """Consumes a line source on a daemon thread, keeping lines and crash events."""

    def __init__(
        self,
        source: LineSource,
        buffer_lines: int = 5000,
        detector: CrashDetector | None = None,
        name: str = "logcat",
        reconnect_delay: float = 2.0,
    ) -> None:
        self._source = source
        self.detector = detector or CrashDetector()
        self.lines: deque[LogLine] = deque(maxlen=buffer_lines)
        self._events: list[CrashEvent] = []
        self._seq = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._name = name
        self._reconnect_delay = reconnect_delay
        self.last_error: str | None = None

    # lifecycle ------------------------------------------------------------------
    def start(self) -> LogcatWatcher:
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        self._record(self.detector.flush())

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                for item in self._source(self._stop):
                    if self._stop.is_set():
                        break
                    if item is None:
                        self._record(self.detector.poll())
                    else:
                        self.ingest(item)
            except Exception as exc:  # device disconnect, adb restart...
                self.last_error = str(exc)
                log.debug("%s source error: %s", self._name, exc)
            if not self._stop.is_set():
                self._record(self.detector.poll())
                self._stop.wait(self._reconnect_delay)

    # data -----------------------------------------------------------------------
    def ingest(self, raw: str) -> list[CrashEvent]:
        parsed = parse_logcat_line(raw)
        if parsed is not None:
            with self._lock:
                self.lines.append(parsed)
        events = self.detector.feed(parsed) if parsed is not None else self.detector.poll()
        return self._record(events)

    def _record(self, events: list[CrashEvent]) -> list[CrashEvent]:
        if not events:
            return []
        recorded: list[CrashEvent] = []
        with self._lock:
            for ev in events:
                if self._is_duplicate(ev):
                    continue
                self._seq += 1
                ev.seq = self._seq
                self._events.append(ev)
                recorded.append(ev)
        for ev in recorded:
            log.info("Detected %s in %s: %s", ev.type.value, ev.package, ev.headline)
        return recorded

    def _is_duplicate(self, ev: CrashEvent) -> bool:
        for prev in self._events[-20:]:
            if prev.type == ev.type and prev.pid == ev.pid and prev.headline == ev.headline:
                return True
        return False

    def cursor(self) -> int:
        with self._lock:
            return self._seq

    def flush_pending(self) -> None:
        """Force-finish in-flight blocks (used right before reporting)."""
        self._record(self.detector.poll(time.monotonic() + 3600))

    def events_since(
        self, cursor: int = 0, package: str | None = None, include_errors: bool = False
    ) -> list[CrashEvent]:
        with self._lock:
            events = [e for e in self._events if e.seq > cursor]
        if not include_errors:
            events = [e for e in events if e.type.is_fatal]
        if package:
            events = [e for e in events if e.package is None or e.package.split(":")[0] == package]
        return events

    def recent_lines(
        self,
        limit: int = 200,
        pids: set[int] | None = None,
        min_level: str = "V",
        contains: str | None = None,
    ) -> list[LogLine]:
        threshold = _LEVELS.index(min_level.upper()) if min_level.upper() in _LEVELS else 0
        with self._lock:
            snapshot = list(self.lines)
        out = [
            ln
            for ln in snapshot
            if (pids is None or ln.pid in pids)
            and _LEVELS.index(ln.level) >= threshold
            and (contains is None or contains.lower() in ln.raw.lower())
        ]
        return out[-limit:]


def adb_logcat_source(adb: AdbManager, serial: str, buffers: str) -> LineSource:
    """Stream ``logcat`` from the device via the adb server socket (no adb binary needed)."""
    if not re.fullmatch(r"[a-z]+(,[a-z]+)*", buffers):
        raise ValueError(f"Invalid logcat buffers: {buffers!r}")

    def source(stop: threading.Event) -> Iterator[str | None]:
        conn = adb.device(serial).shell(f"logcat -v threadtime -b {buffers} -T 1", stream=True)
        sock = conn.conn
        sock.settimeout(0.5)
        pending = b""
        try:
            while not stop.is_set():
                try:
                    data = sock.recv(65536)
                except TimeoutError:
                    yield None
                    continue
                if not data:
                    return
                pending += data
                *lines, pending = pending.split(b"\n")
                for raw in lines:
                    yield raw.decode("utf-8", errors="replace").rstrip("\r")
        finally:
            conn.close()

    return source


# ---------------------------------------------------------------------------
# dumpsys parsers
# ---------------------------------------------------------------------------


def _int(pattern: str, text: str) -> int | None:
    m = re.search(pattern, text, re.MULTILINE)
    return int(m.group(1)) if m else None


def parse_meminfo(output: str, package: str) -> MemInfo:
    info = MemInfo(package=package)
    if "No process found" in output or not output.strip():
        return info
    info.java_heap_kb = _int(r"^\s*Java Heap:\s+(\d+)", output)
    info.native_heap_kb = _int(r"^\s*Native Heap:\s+(\d+)", output)
    info.graphics_kb = _int(r"^\s*Graphics:\s+(\d+)", output)
    info.code_kb = _int(r"^\s*Code:\s+(\d+)", output)
    info.stack_kb = _int(r"^\s*Stack:\s+(\d+)", output)
    info.total_pss_kb = _int(r"TOTAL PSS:\s+(\d+)", output) or _int(r"^\s*TOTAL:\s+(\d+)", output)
    if info.total_pss_kb is None:
        info.total_pss_kb = _int(r"^\s*TOTAL\s+(\d+)", output)
    info.total_rss_kb = _int(r"TOTAL RSS:\s+(\d+)", output)
    return info


def parse_gfxinfo(output: str, package: str) -> GfxInfo:
    info = GfxInfo(package=package)
    info.total_frames = _int(r"Total frames rendered:\s*(\d+)", output)
    m = re.search(r"^\s*Janky frames:\s*(\d+)\s*\(([\d.]+)%\)", output, re.MULTILINE)
    if m:
        info.janky_frames, info.janky_percent = int(m.group(1)), float(m.group(2))
    for pct in (50, 90, 95, 99):
        pm = re.search(rf"^\s*{pct}th percentile:\s*([\d.]+)ms", output, re.MULTILINE)
        if pm:
            setattr(info, f"p{pct}_ms", float(pm.group(1)))
    info.slow_ui_thread = _int(r"Number Slow UI thread:\s*(\d+)", output)
    info.frame_deadline_missed = _int(r"Number Frame deadline missed:\s*(\d+)", output)
    stats = parse_framestats(output)
    if stats:
        info.avg_frame_ms, info.fps = stats
    return info


def parse_framestats(output: str, gap_ms: float = 100.0) -> tuple[float, float | None] | None:
    """Return (avg frame time ms, active fps) from ``dumpsys gfxinfo <pkg> framestats``.

    FPS is measured only across continuous rendering segments (frames closer than
    ``gap_ms``), so idle periods don't drag the number down.
    """
    sections = output.split("---PROFILEDATA---")
    rows: list[tuple[int, int]] = []
    for section in sections[1::2]:
        lines = [ln.strip() for ln in section.strip().splitlines() if ln.strip()]
        if not lines or not lines[0].startswith("Flags"):
            continue
        header = lines[0].rstrip(",").split(",")
        try:
            i_flags, i_start, i_end = (
                header.index("Flags"),
                header.index("IntendedVsync"),
                header.index("FrameCompleted"),
            )
        except ValueError:
            continue
        for ln in lines[1:]:
            cols = ln.rstrip(",").split(",")
            if len(cols) <= max(i_start, i_end):
                continue
            try:
                if int(cols[i_flags]) != 0:
                    continue
                start, end = int(cols[i_start]), int(cols[i_end])
            except ValueError:
                continue
            if end > start > 0:
                rows.append((start, end))
    if not rows:
        return None
    rows.sort()
    avg = sum(e - s for s, e in rows) / len(rows) / 1e6
    active_frames, active_ns = 0, 0
    seg_start, seg_count, prev = rows[0][0], 1, rows[0][0]
    for start, _ in rows[1:]:
        if (start - prev) / 1e6 > gap_ms:
            if seg_count > 1:
                active_frames += seg_count - 1
                active_ns += prev - seg_start
            seg_start, seg_count = start, 1
        else:
            seg_count += 1
        prev = start
    if seg_count > 1:
        active_frames += seg_count - 1
        active_ns += prev - seg_start
    fps = active_frames / (active_ns / 1e9) if active_ns > 0 else None
    return round(avg, 2), (round(fps, 1) if fps else None)


# ---------------------------------------------------------------------------
# Diagnostics manager
# ---------------------------------------------------------------------------


class _Recording:
    def __init__(self, remote: str, local: Path, thread: threading.Thread) -> None:
        self.remote, self.local, self.thread = remote, local, thread
        self.started = time.monotonic()
        self.error: str | None = None


class Diagnostics:
    def __init__(self, adb: AdbManager, settings: Settings | None = None) -> None:
        self.adb = adb
        self.settings = settings or get_settings()
        self._watchers: dict[str, LogcatWatcher] = {}
        self._recordings: dict[str, _Recording] = {}
        self._lock = threading.Lock()

    # logcat -----------------------------------------------------------------------
    def watcher(self, serial: str | None = None) -> LogcatWatcher:
        serial = self.adb.resolve_serial(serial)
        with self._lock:
            w = self._watchers.get(serial)
            if w is None:
                w = LogcatWatcher(
                    adb_logcat_source(self.adb, serial, self.settings.logcat_buffers),
                    buffer_lines=self.settings.logcat_buffer_lines,
                    name=f"logcat-{serial}",
                )
                self._watchers[serial] = w
            if not w.running:
                w.start()
                time.sleep(0.3)  # let the stream attach before the first action
            return w

    def track_package(self, package: str, serial: str | None = None) -> int | None:
        """Register the app's current PID so non-fatal exceptions get attributed."""
        serial = self.adb.resolve_serial(serial)
        pid = self.adb.get_pid(package, serial)
        if pid:
            self.watcher(serial).detector.app_pids[pid] = package
        return pid

    def cursor(self, serial: str | None = None) -> int:
        return self.watcher(serial).cursor()

    def events_since(
        self,
        cursor: int,
        serial: str | None = None,
        package: str | None = None,
        include_errors: bool = False,
        settle: float = 0.0,
    ) -> list[CrashEvent]:
        w = self.watcher(serial)
        if settle:
            time.sleep(settle)
        return w.events_since(cursor, package=package, include_errors=include_errors)

    def recent_logs(
        self,
        serial: str | None = None,
        package: str | None = None,
        limit: int = 200,
        min_level: str = "W",
        contains: str | None = None,
    ) -> list[str]:
        serial = self.adb.resolve_serial(serial)
        w = self.watcher(serial)
        pids: set[int] | None = None
        if package:
            pid = self.adb.get_pid(package, serial)
            known = {p for p, pkg in w.detector.app_pids.items() if pkg == package}
            pids = known | ({pid} if pid else set())
            if not pids:
                pids = None  # app not running: fall back to a text filter
                contains = contains or package
        return [ln.raw for ln in w.recent_lines(limit, pids=pids, min_level=min_level, contains=contains)]

    def stop_all(self) -> None:
        with self._lock:
            watchers = list(self._watchers.values())
        for w in watchers:
            w.stop()

    # performance --------------------------------------------------------------------
    def meminfo(self, package: str, serial: str | None = None) -> MemInfo:
        from droidpilot.adb_manager import validate_package

        package = validate_package(package)
        return parse_meminfo(self.adb.shell(f"dumpsys meminfo {package}", serial, timeout=30), package)

    def gfxinfo(self, package: str, serial: str | None = None, reset: bool = False) -> GfxInfo:
        from droidpilot.adb_manager import validate_package

        package = validate_package(package)
        out = self.adb.shell(f"dumpsys gfxinfo {package} framestats", serial, timeout=30)
        info = parse_gfxinfo(out, package)
        if reset:
            self.adb.shell(f"dumpsys gfxinfo {package} reset", serial)
        return info

    def perf_snapshot(self, package: str, serial: str | None = None, reset_frames: bool = False) -> PerfSnapshot:
        snap = PerfSnapshot(package=package)
        try:
            snap.meminfo = self.meminfo(package, serial)
        except Exception as exc:
            log.debug("meminfo failed: %s", exc)
        try:
            snap.gfxinfo = self.gfxinfo(package, serial, reset=reset_frames)
        except Exception as exc:
            log.debug("gfxinfo failed: %s", exc)
        return snap

    # screen recording -----------------------------------------------------------------
    def start_recording(
        self, serial: str | None = None, out_dir: Path | None = None, max_seconds: int | None = None, name: str = ""
    ) -> str:
        serial = self.adb.resolve_serial(serial)
        if serial in self._recordings:
            raise RuntimeError(f"A recording is already running on {serial}.")
        limit = min(int(max_seconds or self.settings.max_recording_seconds), 180)
        stem = re.sub(r"[^\w\-]", "_", name) if name else time.strftime("rec-%Y%m%d-%H%M%S")
        remote = f"/sdcard/droidpilot_{stem}.mp4"
        local_dir = out_dir or (self.settings.ensure_artifact_dir() / "recordings")
        local_dir.mkdir(parents=True, exist_ok=True)
        rec: _Recording

        def run() -> None:
            try:
                self.adb.shell(
                    f"screenrecord --time-limit {limit} --bit-rate 6000000 {remote}", serial, timeout=limit + 15
                )
            except Exception as exc:
                rec.error = str(exc)

        thread = threading.Thread(target=run, name=f"screenrecord-{serial}", daemon=True)
        rec = _Recording(remote, local_dir / f"{stem}.mp4", thread)
        self._recordings[serial] = rec
        thread.start()
        return str(rec.local)

    def stop_recording(self, serial: str | None = None) -> str | None:
        serial = self.adb.resolve_serial(serial)
        rec = self._recordings.pop(serial, None)
        if rec is None:
            return None
        with contextlib.suppress(Exception):
            self.adb.shell("pkill -INT screenrecord", serial)
        rec.thread.join(timeout=10)
        time.sleep(1.0)  # let the encoder finalise the moov atom
        try:
            self.adb.device(serial).sync.pull(rec.remote, str(rec.local))
            self.adb.shell(f"rm -f {rec.remote}", serial)
        except Exception as exc:
            log.warning("Could not pull recording: %s (%s)", exc, rec.error)
            return None
        return str(rec.local)

    def recording_active(self, serial: str) -> bool:
        return serial in self._recordings
