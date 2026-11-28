"""Pydantic schemas shared by every DroidPilot subsystem."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, computed_field


def utcnow() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------


class DeviceKind(StrEnum):
    USB = "usb"
    WIFI = "wifi"
    EMULATOR = "emulator"
    REDROID = "redroid"
    UNKNOWN = "unknown"


class DeviceInfo(BaseModel):
    serial: str
    state: str = "device"
    kind: DeviceKind = DeviceKind.UNKNOWN
    model: str | None = None
    manufacturer: str | None = None
    android_version: str | None = None
    sdk: int | None = None
    abi: str | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    density: int | None = None

    def describe(self) -> str:
        parts = [self.serial, f"[{self.kind.value}]", self.state]
        if self.manufacturer or self.model:
            parts.append(f"{self.manufacturer or ''} {self.model or ''}".strip())
        if self.android_version:
            parts.append(f"Android {self.android_version} (API {self.sdk})")
        if self.screen_width and self.screen_height:
            parts.append(f"{self.screen_width}x{self.screen_height}")
        return " | ".join(parts)


# ---------------------------------------------------------------------------
# Perception
# ---------------------------------------------------------------------------


class Bounds(BaseModel):
    left: int
    top: int
    right: int
    bottom: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    def contains(self, other: Bounds) -> bool:
        return (
            self.left <= other.left
            and self.top <= other.top
            and self.right >= other.right
            and self.bottom >= other.bottom
        )

    def intersection(self, other: Bounds) -> Bounds | None:
        left, top = max(self.left, other.left), max(self.top, other.top)
        right, bottom = min(self.right, other.right), min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return Bounds(left=left, top=top, right=right, bottom=bottom)

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)


class UIElement(BaseModel):
    """One node of the Android view hierarchy, enriched for agents."""

    som_id: int | None = Field(default=None, description="Set-of-Mark number drawn on screenshot.")
    index: int = Field(default=0, description="Document order index in the raw XML dump.")
    depth: int = 0
    class_name: str = ""
    resource_id: str = ""
    text: str = ""
    content_desc: str = ""
    hint: str = ""
    package: str = ""
    bounds: Bounds
    clickable: bool = False
    long_clickable: bool = False
    scrollable: bool = False
    checkable: bool = False
    checked: bool = False
    focusable: bool = False
    focused: bool = False
    enabled: bool = True
    selected: bool = False
    password: bool = False
    derived_label: str = Field(default="", description="Text merged from non-interactive descendants (e.g. list rows).")

    @property
    def short_class(self) -> str:
        return self.class_name.rsplit(".", 1)[-1] if self.class_name else "View"

    @property
    def short_id(self) -> str:
        return self.resource_id.split(":id/", 1)[-1] if self.resource_id else ""

    @property
    def label(self) -> str:
        """Best human-readable label for this element."""
        return (self.text or self.content_desc or self.derived_label or self.hint or self.short_id).strip()

    @property
    def is_editable(self) -> bool:
        return "EditText" in self.class_name or "AutoCompleteTextView" in self.class_name

    @property
    def is_interactive(self) -> bool:
        return self.clickable or self.long_clickable or self.scrollable or self.checkable or self.is_editable

    def to_compact(self) -> str:
        """One-line, token-efficient representation used in the compact tree."""
        prefix = f"[{self.som_id}]" if self.som_id is not None else " ·"
        parts = [prefix, self.short_class]
        label = self.label
        if label:
            shown = "•" * min(len(label), 8) if self.password and self.text else label
            parts.append(f'"{_truncate(shown, 60)}"')
        if self.short_id and self.short_id != label:
            parts.append(f"#{self.short_id}")
        flags: list[str] = []
        if self.is_editable:
            flags.append("editable")
        if self.scrollable:
            flags.append("scrollable")
        if self.checkable:
            flags.append("checked" if self.checked else "unchecked")
        if self.long_clickable and not self.clickable:
            flags.append("long-press")
        if self.focused:
            flags.append("focused")
        if self.selected:
            flags.append("selected")
        if not self.enabled:
            flags.append("disabled")
        if flags:
            parts.append("{" + ",".join(flags) + "}")
        cx, cy = self.bounds.center
        parts.append(f"@({cx},{cy})")
        return " ".join(parts)


def _truncate(value: str, limit: int) -> str:
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


class ScreenState(BaseModel):
    serial: str
    package: str | None = None
    activity: str | None = None
    timestamp: datetime = Field(default_factory=utcnow)
    width: int
    height: int
    elements: list[UIElement] = Field(default_factory=list, description="SoM-numbered elements.")
    static_texts: list[UIElement] = Field(default_factory=list)
    screenshot_path: str | None = None
    annotated_path: str | None = None
    ui_hash: str = ""
    keyboard_visible: bool | None = None

    def element(self, som_id: int) -> UIElement | None:
        for el in self.elements:
            if el.som_id == som_id:
                return el
        return None

    def compact_tree(self, include_static_text: bool = True) -> str:
        header = (
            f"Screen {self.width}x{self.height} | app={self.package or '?'}"
            f" | activity={self.activity or '?'} | {len(self.elements)} interactive elements"
        )
        rows: list[UIElement] = list(self.elements)
        if include_static_text:
            rows.extend(self.static_texts)
        rows.sort(key=lambda e: (e.bounds.top, e.bounds.left, e.index))
        lines = [header] + [el.to_compact() for el in rows]
        if not self.elements:
            lines.append("(no interactive elements found — the screen may be loading or a WebView/game)")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


class CrashType(StrEnum):
    JAVA_CRASH = "java_crash"
    NATIVE_CRASH = "native_crash"
    ANR = "anr"
    ERROR_LOG = "error_log"

    @property
    def is_fatal(self) -> bool:
        return self in (CrashType.JAVA_CRASH, CrashType.NATIVE_CRASH, CrashType.ANR)


class CrashEvent(BaseModel):
    seq: int = 0
    type: CrashType
    package: str | None = None
    pid: int | None = None
    timestamp: str | None = Field(default=None, description="Logcat timestamp of first line.")
    detected_at: datetime = Field(default_factory=utcnow)
    headline: str = ""
    exception_class: str | None = None
    message: str | None = None
    stack_trace: list[str] = Field(default_factory=list)
    raw: str = ""

    def app_frames(self, package: str | None = None) -> list[str]:
        """Stack frames that belong to the app (best place to start fixing)."""
        pkg = package or self.package
        if not pkg:
            return []
        root = ".".join(pkg.split(".")[:2])
        return [f for f in self.stack_trace if f"at {pkg}" in f or f"at {root}" in f]

    def summary(self, max_frames: int = 12) -> str:
        lines = [f"{self.type.value.upper()} in {self.package or '?'} (pid {self.pid}): {self.headline}"]
        frames = self.stack_trace[:max_frames]
        lines.extend(f"    {f}" for f in frames)
        if len(self.stack_trace) > max_frames:
            lines.append(f"    ... {len(self.stack_trace) - max_frames} more lines")
        culprit = self.app_frames()
        if culprit:
            lines.append(f"  First app frame: {culprit[0]}")
        return "\n".join(lines)


class MemInfo(BaseModel):
    package: str
    total_pss_kb: int | None = None
    total_rss_kb: int | None = None
    java_heap_kb: int | None = None
    native_heap_kb: int | None = None
    graphics_kb: int | None = None
    code_kb: int | None = None
    stack_kb: int | None = None


class GfxInfo(BaseModel):
    package: str
    total_frames: int | None = None
    janky_frames: int | None = None
    janky_percent: float | None = None
    p50_ms: float | None = None
    p90_ms: float | None = None
    p95_ms: float | None = None
    p99_ms: float | None = None
    slow_ui_thread: int | None = None
    frame_deadline_missed: int | None = None
    avg_frame_ms: float | None = Field(default=None, description="From framestats, if available.")
    fps: float | None = Field(
        default=None,
        description="Frames / wall time across the framestats window (meaningful during motion).",
    )


class PerfSnapshot(BaseModel):
    package: str
    timestamp: datetime = Field(default_factory=utcnow)
    meminfo: MemInfo | None = None
    gfxinfo: GfxInfo | None = None

    def summary(self) -> str:
        parts = [f"perf[{self.package}]"]
        if self.meminfo and self.meminfo.total_pss_kb is not None:
            parts.append(f"PSS={self.meminfo.total_pss_kb / 1024:.1f}MB")
            if self.meminfo.java_heap_kb is not None:
                parts.append(f"java={self.meminfo.java_heap_kb / 1024:.1f}MB")
            if self.meminfo.native_heap_kb is not None:
                parts.append(f"native={self.meminfo.native_heap_kb / 1024:.1f}MB")
        if self.gfxinfo and self.gfxinfo.total_frames is not None:
            parts.append(f"frames={self.gfxinfo.total_frames} jank={self.gfxinfo.janky_percent or 0:.1f}%")
            if self.gfxinfo.p90_ms is not None:
                parts.append(f"p90={self.gfxinfo.p90_ms:.0f}ms")
            if self.gfxinfo.fps is not None:
                parts.append(f"fps≈{self.gfxinfo.fps:.0f}")
        return " ".join(parts)


# ---------------------------------------------------------------------------
# Actions & QA
# ---------------------------------------------------------------------------


class ActionResult(BaseModel):
    action: str
    success: bool
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    screen_changed: bool | None = None
    new_crashes: list[CrashEvent] = Field(default_factory=list)
    perf: PerfSnapshot | None = None
    artifacts: list[str] = Field(default_factory=list)
    duration_ms: int = 0
    timestamp: datetime = Field(default_factory=utcnow)

    def to_text(self) -> str:
        status = "OK" if self.success else "FAILED"
        lines = [f"{self.action}: {status} — {self.message}".rstrip(" —")]
        if self.screen_changed is not None:
            lines.append(f"screen_changed={self.screen_changed}")
        if self.perf:
            lines.append(self.perf.summary())
        if self.new_crashes:
            lines.append(f"⚠️  {len(self.new_crashes)} new crash/ANR event(s) detected:")
            lines.extend(c.summary() for c in self.new_crashes)
        for art in self.artifacts:
            lines.append(f"artifact: {art}")
        return "\n".join(lines)


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class Finding(BaseModel):
    severity: Severity
    title: str
    details: str = ""
    screenshot: str | None = None
    timestamp: datetime = Field(default_factory=utcnow)


class TestStep(BaseModel):
    __test__ = False  # keep pytest from collecting this model

    index: int
    action: str
    params: dict[str, Any] = Field(default_factory=dict)
    success: bool
    message: str = ""
    screenshot: str | None = None
    crashes: list[int] = Field(default_factory=list, description="CrashEvent.seq references.")
    duration_ms: int = 0
    timestamp: datetime = Field(default_factory=utcnow)


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class QAReport(BaseModel):
    session_id: str
    package: str
    device: DeviceInfo | None = None
    started_at: datetime
    ended_at: datetime | None = None
    verdict: Verdict = Verdict.INCONCLUSIVE
    steps: list[TestStep] = Field(default_factory=list)
    crashes: list[CrashEvent] = Field(default_factory=list)
    errors: list[CrashEvent] = Field(default_factory=list)
    perf_samples: list[PerfSnapshot] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    recordings: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    report_path: str | None = None
    json_path: str | None = None
