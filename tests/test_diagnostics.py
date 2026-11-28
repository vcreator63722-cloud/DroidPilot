from __future__ import annotations

import threading
import time
from collections.abc import Iterator

from droidpilot.diagnostics import (
    CrashDetector,
    LogcatWatcher,
    parse_framestats,
    parse_gfxinfo,
    parse_logcat_line,
    parse_meminfo,
)
from droidpilot.models import CrashType

JAVA_CRASH = """\
11-28 18:22:01.120  4321  4321 D MainActivity: onClick
11-28 18:22:01.123  4321  4321 E AndroidRuntime: FATAL EXCEPTION: main
11-28 18:22:01.123  4321  4321 E AndroidRuntime: Process: com.example.app, PID: 4321
11-28 18:22:01.123  4321  4321 E AndroidRuntime: java.lang.NullPointerException: Attempt to invoke virtual method 'int java.lang.String.length()' on a null object reference
11-28 18:22:01.123   900   950 I ActivityManager: unrelated interleaved line
11-28 18:22:01.123  4321  4321 E AndroidRuntime: \tat com.example.app.LoginViewModel.validate(LoginViewModel.kt:42)
11-28 18:22:01.123  4321  4321 E AndroidRuntime: \tat com.example.app.LoginActivity.onClick(LoginActivity.kt:88)
11-28 18:22:01.123  4321  4321 E AndroidRuntime: \tat android.view.View.performClick(View.java:7448)
11-28 18:22:01.123  4321  4321 E AndroidRuntime: Caused by: java.lang.IllegalStateException: boom
11-28 18:22:01.123  4321  4321 E AndroidRuntime: \t... 12 more
11-28 18:22:01.130  4321  4321 I Process: Sending signal. PID: 4321 SIG: 9
"""

NATIVE_CRASH = """\
11-28 18:23:00.001  4400  4410 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 4410 (RenderThread), pid 4400 (com.example.app)
11-28 18:23:00.100  4450  4450 F DEBUG   : *** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***
11-28 18:23:00.100  4450  4450 F DEBUG   : Build fingerprint: 'google/sdk_gphone64_x86_64/emu64xa:14/UE1A/1:userdebug/dev-keys'
11-28 18:23:00.100  4450  4450 F DEBUG   : pid: 4400, tid: 4410, name: RenderThread  >>> com.example.app <<<
11-28 18:23:00.100  4450  4450 F DEBUG   : signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0000000000000000
11-28 18:23:00.100  4450  4450 F DEBUG   : Abort message: 'null pointer in native-lib'
11-28 18:23:00.100  4450  4450 F DEBUG   : backtrace:
11-28 18:23:00.100  4450  4450 F DEBUG   :       #00 pc 000000000001a2b4  /data/app/com.example.app/lib/x86_64/libnative-lib.so (crash()+20)
11-28 18:23:00.100  4450  4450 F DEBUG   :       #01 pc 000000000001a300  /data/app/com.example.app/lib/x86_64/libnative-lib.so (Java_com_example_app_Native_run+48)
11-28 18:23:00.200  4450  4450 I crash_dump64: done
"""

ANR = """\
11-28 18:24:10.000   900   920 E ActivityManager: ANR in com.example.app (com.example.app/.MainActivity)
11-28 18:24:10.000   900   920 E ActivityManager: PID: 4500
11-28 18:24:10.000   900   920 E ActivityManager: Reason: Input dispatching timed out (Waiting to send non-key event)
11-28 18:24:10.000   900   920 E ActivityManager: Load: 2.1 / 1.9 / 1.5
11-28 18:24:10.010   900   930 I WindowManager: something else from system_server
"""

NON_FATAL = """\
11-28 18:25:00.000  4600  4600 E ImageLoader: Failed to load avatar
11-28 18:25:00.000  4600  4600 E ImageLoader: java.io.IOException: unexpected end of stream
11-28 18:25:00.000  4600  4600 E ImageLoader: \tat com.example.app.net.Http.read(Http.kt:10)
11-28 18:25:00.001  4600  4600 I Choreographer: Skipped 3 frames
"""


def _feed(detector: CrashDetector, text: str) -> list:
    events = []
    for line in text.splitlines():
        events.extend(detector.feed(line, now=0.0))
    events.extend(detector.flush())
    return events


def test_parse_logcat_line() -> None:
    line = parse_logcat_line("11-28 18:22:01.123  4321  4322 E AndroidRuntime: FATAL EXCEPTION: main")
    assert line is not None
    assert (line.pid, line.tid, line.level, line.tag) == (4321, 4322, "E", "AndroidRuntime")
    assert line.message == "FATAL EXCEPTION: main"
    assert parse_logcat_line("--------- beginning of crash") is None


def test_java_crash_detected_with_stack_and_culprit() -> None:
    events = _feed(CrashDetector(), JAVA_CRASH)
    assert len(events) == 1
    ev = events[0]
    assert ev.type is CrashType.JAVA_CRASH
    assert ev.package == "com.example.app" and ev.pid == 4321
    assert ev.exception_class == "java.lang.NullPointerException"
    assert ev.message and ev.message.startswith("Attempt to invoke")
    assert ev.stack_trace[0] == "at com.example.app.LoginViewModel.validate(LoginViewModel.kt:42)"
    assert any(s.startswith("Caused by: java.lang.IllegalStateException") for s in ev.stack_trace)
    assert ev.app_frames()[0].endswith("(LoginViewModel.kt:42)")
    assert "unrelated" not in ev.raw
    assert "First app frame" in ev.summary()


def test_native_crash_detected_and_libc_hint_merged() -> None:
    events = _feed(CrashDetector(), NATIVE_CRASH)
    assert len(events) == 1  # libc "Fatal signal" merged into the tombstone block
    ev = events[0]
    assert ev.type is CrashType.NATIVE_CRASH
    assert ev.package == "com.example.app" and ev.pid == 4400
    assert ev.exception_class == "SIGSEGV"
    assert "null pointer in native-lib" in ev.headline
    assert len(ev.stack_trace) == 2 and ev.stack_trace[0].startswith("#00 pc")


def test_libc_only_native_crash_emitted_after_timeout() -> None:
    det = CrashDetector()
    line = NATIVE_CRASH.splitlines()[0]
    assert det.feed(line, now=0.0) == []
    assert det.has_pending()
    events = det.poll(now=10.0)
    assert len(events) == 1 and events[0].package == "com.example.app" and events[0].exception_class == "SIGSEGV"


def test_anr_detected() -> None:
    events = _feed(CrashDetector(), ANR)
    assert len(events) == 1
    ev = events[0]
    assert ev.type is CrashType.ANR and ev.package == "com.example.app" and ev.pid == 4500
    assert ev.headline.startswith("Input dispatching timed out")


def test_non_fatal_exception_only_for_tracked_pids() -> None:
    assert [e for e in _feed(CrashDetector(), NON_FATAL) if e.type is CrashType.ERROR_LOG] == []
    det = CrashDetector()
    det.app_pids[4600] = "com.example.app"
    events = _feed(det, NON_FATAL)
    assert len(events) == 1
    ev = events[0]
    assert ev.type is CrashType.ERROR_LOG and not ev.type.is_fatal
    assert ev.package == "com.example.app"
    assert ev.exception_class == "java.io.IOException"
    assert ev.headline == "ImageLoader: java.io.IOException: unexpected end of stream"
    assert ev.stack_trace == ["at com.example.app.net.Http.read(Http.kt:10)"]


def test_idle_flush() -> None:
    det = CrashDetector(idle_flush_seconds=1.0)
    for line in JAVA_CRASH.splitlines()[1:4]:
        assert det.feed(line, now=0.0) == []
    assert det.has_pending()
    assert det.poll(now=0.5) == []
    assert len(det.poll(now=2.0)) == 1
    assert not det.has_pending()


def test_watcher_ring_buffer_cursor_and_filters() -> None:
    lines = (JAVA_CRASH + ANR).splitlines()

    def source(stop: threading.Event) -> Iterator[str | None]:
        yield from lines
        while not stop.is_set():
            yield None
            time.sleep(0.01)

    watcher = LogcatWatcher(
        source, buffer_lines=5, detector=CrashDetector(idle_flush_seconds=0.05), reconnect_delay=0.01
    )
    start = watcher.cursor()
    watcher.start()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and len(watcher.events_since(start)) < 2:
        time.sleep(0.02)
    watcher.stop()
    events = watcher.events_since(start)
    assert [e.type for e in events] == [CrashType.JAVA_CRASH, CrashType.ANR]
    assert [e.seq for e in events] == [1, 2]
    assert watcher.events_since(1) == [events[1]]
    assert watcher.events_since(0, package="com.other") == []
    assert len(watcher.lines) == 5  # ring buffer bounded
    assert all(ln.level in "EF" for ln in watcher.recent_lines(min_level="E"))


def test_watcher_deduplicates_repeated_events() -> None:
    watcher = LogcatWatcher(lambda stop: iter(()), detector=CrashDetector())
    for line in JAVA_CRASH.splitlines():
        watcher.ingest(line)
    for line in JAVA_CRASH.splitlines():
        watcher.ingest(line)
    watcher.flush_pending()
    assert len(watcher.events_since(0)) == 1


MEMINFO = """\
Applications Memory Usage (in Kilobytes):
Uptime: 123 Realtime: 456

** MEMINFO in pid 4321 [com.example.app] **
                   Pss  Private  Private  SwapPss      Rss     Heap     Heap     Heap
                 Total    Dirty    Clean    Dirty    Total     Size    Alloc     Free
                ------   ------   ------   ------   ------   ------   ------   ------
  Native Heap    11360    11300        0       20    12444    16384    13000     3384
        TOTAL    33537    25000     4000       64    90028    30000    20000    10000

 App Summary
                       Pss(KB)                        Rss(KB)
                        ------                         ------
           Java Heap:     5412                          18272
         Native Heap:    11360                          12444
                Code:     6760                          52024
               Stack:      648                            656
            Graphics:     3456                           3456
       Private Other:     1868
              System:     4033
             Unknown:                                    3176

           TOTAL PSS:    33537            TOTAL RSS:    90028       TOTAL SWAP PSS:       64
"""


def test_parse_meminfo() -> None:
    m = parse_meminfo(MEMINFO, "com.example.app")
    assert m.total_pss_kb == 33537 and m.total_rss_kb == 90028
    assert m.java_heap_kb == 5412 and m.native_heap_kb == 11360 and m.graphics_kb == 3456
    assert m.code_kb == 6760 and m.stack_kb == 648
    empty = parse_meminfo("No process found for: com.x", "com.x")
    assert empty.total_pss_kb is None


def _framestats(starts_ms: list[float], frame_ms: float = 8.0) -> str:
    rows = ["Flags,FrameTimelineVsyncId,IntendedVsync,Vsync,HandleInputStart,FrameCompleted,"]
    for s in starts_ms:
        start = int(s * 1e6) + 1_000_000_000
        rows.append(f"0,1,{start},{start},{start},{start + int(frame_ms * 1e6)},")
    rows.append(f"1,1,{2_000_000_000},{2_000_000_000},0,{2_100_000_000},")  # flagged row ignored
    return "---PROFILEDATA---\n" + "\n".join(rows) + "\n---PROFILEDATA---\n"


GFXINFO_HEAD = """\
Applications Graphics Acceleration Info:
** Graphics info for pid 4321 [com.example.app] **

Stats since: 123456ns
Total frames rendered: 1234
Janky frames: 56 (4.54%)
Janky frames (legacy): 80 (6.48%)
50th percentile: 8ms
90th percentile: 13ms
95th percentile: 17ms
99th percentile: 32ms
Number Missed Vsync: 3
Number High input latency: 0
Number Slow UI thread: 20
Number Slow bitmap uploads: 0
Number Slow issue draw commands: 4
Number Frame deadline missed: 10
"""


def test_parse_gfxinfo_and_framestats_fps() -> None:
    # Two 60 fps bursts separated by an idle gap: active FPS must stay ~60.
    burst1 = [i * 16.667 for i in range(31)]
    burst2 = [2000 + i * 16.667 for i in range(31)]
    g = parse_gfxinfo(GFXINFO_HEAD + _framestats(burst1 + burst2), "com.example.app")
    assert g.total_frames == 1234 and g.janky_frames == 56 and g.janky_percent == 4.54
    assert (g.p50_ms, g.p90_ms, g.p95_ms, g.p99_ms) == (8, 13, 17, 32)
    assert g.slow_ui_thread == 20 and g.frame_deadline_missed == 10
    assert g.avg_frame_ms == 8.0
    assert g.fps is not None and 59 < g.fps < 61


def test_parse_framestats_empty() -> None:
    assert parse_framestats("no profile data") is None
