"""Screen perception: UI hierarchy parsing, Set-of-Mark annotation and visual diffing.

The agent "sees" the app through two aligned channels:

* a **compact UI tree**: one line per interactive element, prefixed with its
  Set-of-Mark number, e.g. ``[4] Button "Sign in" #login_btn @(540,1620)``;
* an **annotated screenshot** where every numbered element is outlined and tagged
  with the same number.

The agent can then act with ``tap(som_id=4)`` instead of guessing coordinates.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageChops, ImageDraw, ImageFont

from droidpilot.config import Settings, get_settings
from droidpilot.models import Bounds, ScreenState, UIElement

if TYPE_CHECKING:  # pragma: no cover
    from droidpilot.adb_manager import AdbManager

log = logging.getLogger(__name__)

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# High-contrast palette (colour-blind friendly-ish), cycled by SoM id.
PALETTE: list[tuple[int, int, int]] = [
    (230, 25, 75),
    (60, 180, 75),
    (0, 130, 200),
    (245, 130, 48),
    (145, 30, 180),
    (0, 160, 160),
    (240, 50, 230),
    (128, 128, 0),
    (0, 0, 128),
    (170, 110, 40),
]

MAX_SOM_ELEMENTS = 150


def parse_bounds(value: str) -> Bounds | None:
    m = _BOUNDS_RE.search(value or "")
    if not m:
        return None
    left, top, right, bottom = (int(g) for g in m.groups())
    return Bounds(left=left, top=top, right=right, bottom=bottom)


def _bool(attr: str | None) -> bool:
    return (attr or "").lower() == "true"


@dataclass
class _Node:
    element: UIElement
    parent: int | None
    visible: bool
    children: list[int] = field(default_factory=list)


def parse_ui_xml(xml: str) -> list[UIElement]:
    """Parse a uiautomator XML dump into a flat list of elements (document order)."""
    return [n.element for n in _parse_nodes(xml)]


def _parse_nodes(xml: str) -> list[_Node]:
    try:
        root = ET.fromstring(xml.strip().encode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError(f"Invalid UI hierarchy XML: {exc}") from exc
    nodes: list[_Node] = []

    def walk(el: ET.Element, parent: int | None, depth: int) -> None:
        idx: int | None = parent
        if el.tag == "node":
            bounds = parse_bounds(el.get("bounds", ""))
            if bounds is not None:
                ui = UIElement(
                    index=len(nodes),
                    depth=depth,
                    class_name=el.get("class", ""),
                    resource_id=el.get("resource-id", ""),
                    text=el.get("text", "") or "",
                    content_desc=el.get("content-desc", "") or "",
                    hint=el.get("hint", "") or "",
                    package=el.get("package", ""),
                    bounds=bounds,
                    clickable=_bool(el.get("clickable")),
                    long_clickable=_bool(el.get("long-clickable")),
                    scrollable=_bool(el.get("scrollable")),
                    checkable=_bool(el.get("checkable")),
                    checked=_bool(el.get("checked")),
                    focusable=_bool(el.get("focusable")),
                    focused=_bool(el.get("focused")),
                    enabled=el.get("enabled", "true").lower() != "false",
                    selected=_bool(el.get("selected")),
                    password=_bool(el.get("password")),
                )
                visible = el.get("visible-to-user", "true").lower() != "false"
                nodes.append(_Node(element=ui, parent=parent, visible=visible))
                idx = len(nodes) - 1
                if parent is not None:
                    nodes[parent].children.append(idx)
        for child in el:
            walk(child, idx, depth + 1)

    walk(root, None, 0)
    return nodes


def _screen_size(nodes: list[_Node]) -> tuple[int, int]:
    width = max((n.element.bounds.right for n in nodes), default=0)
    height = max((n.element.bounds.bottom for n in nodes), default=0)
    return width, height


def _descendants(nodes: list[_Node], idx: int) -> list[int]:
    out: list[int] = []
    stack = list(nodes[idx].children)
    while stack:
        i = stack.pop()
        out.append(i)
        stack.extend(nodes[i].children)
    return out


def _same_bounds(a: Bounds, b: Bounds, tol: int = 2) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a.as_tuple(), b.as_tuple(), strict=True))


@dataclass
class AnalyzedScreen:
    elements: list[UIElement]
    static_texts: list[UIElement]
    width: int
    height: int
    ui_hash: str


def analyze_hierarchy(
    xml: str, screen_size: tuple[int, int] | None = None, max_elements: int = MAX_SOM_ELEMENTS
) -> AnalyzedScreen:
    """Filter the hierarchy to actionable elements, merge labels and assign SoM ids."""
    nodes = _parse_nodes(xml)
    width, height = screen_size or _screen_size(nodes)
    if not width or not height:
        width, height = _screen_size(nodes)
    screen = Bounds(left=0, top=0, right=width, bottom=height)

    def on_screen(n: _Node) -> Bounds | None:
        if not n.visible or n.element.bounds.area <= 0:
            return None
        return n.element.bounds.intersection(screen)

    visible = {i for i, n in enumerate(nodes) if on_screen(n) is not None}
    interactive = [i for i in visible if nodes[i].element.is_interactive]
    interactive_set = set(interactive)

    # Collapse nested interactive nodes with identical bounds (keep the deepest, merge flags).
    dropped: set[int] = set()
    for i in interactive:
        parent = nodes[i].parent
        while parent is not None:
            if parent in interactive_set and parent not in dropped:
                pe, ce = nodes[parent].element, nodes[i].element
                if _same_bounds(pe.bounds, ce.bounds) and not pe.scrollable:
                    for flag in ("clickable", "long_clickable", "checkable", "checked", "focusable"):
                        if getattr(pe, flag):
                            setattr(ce, flag, True)
                    if not ce.resource_id and pe.resource_id:
                        ce.resource_id = pe.resource_id
                    if not ce.content_desc and pe.content_desc:
                        ce.content_desc = pe.content_desc
                    dropped.add(parent)
                break
            parent = nodes[parent].parent
    kept = [i for i in interactive if i not in dropped]

    # Absorb descendant text into non-scrollable interactive containers (list rows, cards).
    absorbed: set[int] = set()
    for i in kept:
        el = nodes[i].element
        if el.scrollable:
            continue
        texts: list[str] = []
        for d in sorted(_descendants(nodes, i)):
            de = nodes[d].element
            if d in visible and d not in interactive_set and (de.text or de.content_desc):
                absorbed.add(d)
                label = (de.text or de.content_desc).strip()
                if label and label not in texts:
                    texts.append(label)
        if texts and not (el.text or el.content_desc):
            el.derived_label = " | ".join(texts[:3])

    elements = [nodes[i].element for i in kept]
    elements.sort(key=lambda e: (e.bounds.top, e.bounds.left, e.index))
    elements = elements[:max_elements]
    for n, el in enumerate(elements, start=1):
        el.som_id = n
        clipped = el.bounds.intersection(screen)
        if clipped is not None:
            el.bounds = clipped

    statics = [
        nodes[i].element
        for i in sorted(visible)
        if i not in interactive_set
        and i not in absorbed
        and (nodes[i].element.text.strip() or nodes[i].element.content_desc.strip())
    ]
    signature = "\n".join(
        f"{e.class_name}|{e.resource_id}|{e.label}|{e.checked}|{e.bounds.as_tuple()}" for e in elements + statics
    )
    ui_hash = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:12]
    return AnalyzedScreen(elements=elements, static_texts=statics, width=width, height=height, ui_hash=ui_hash)


def find_elements(
    elements: list[UIElement],
    text: str | None = None,
    resource_id: str | None = None,
    content_desc: str | None = None,
    class_name: str | None = None,
    exact: bool = False,
) -> list[UIElement]:
    """Find elements by text/label, resource-id, content-desc or class (case-insensitive)."""

    def match(value: str, needle: str | None) -> bool:
        if needle is None:
            return True
        v, n = value.lower().strip(), needle.lower().strip()
        return v == n if exact else n in v

    results = []
    for el in elements:
        if text is not None and not (match(el.text, text) or match(el.label, text) or match(el.content_desc, text)):
            continue
        if resource_id is not None and not (match(el.resource_id, resource_id) or match(el.short_id, resource_id)):
            continue
        if content_desc is not None and not match(el.content_desc, content_desc):
            continue
        if class_name is not None and not match(el.class_name, class_name):
            continue
        results.append(el)
    # Prefer exact label matches, then smaller (more specific) elements.
    if text is not None:
        needle = text.lower().strip()
        results.sort(key=lambda e: (e.label.lower() != needle, e.bounds.area))
    return results


# ---------------------------------------------------------------------------
# Set-of-Mark rendering
# ---------------------------------------------------------------------------


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for name in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _text_color(bg: tuple[int, int, int]) -> tuple[int, int, int]:
    luminance = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
    return (0, 0, 0) if luminance > 150 else (255, 255, 255)


def annotate_screenshot(
    image: Image.Image,
    elements: list[UIElement],
    ui_size: tuple[int, int] | None = None,
    line_width: int | None = None,
) -> Image.Image:
    """Draw numbered Set-of-Mark boxes. ``ui_size`` is the coordinate space of ``bounds``."""
    img = image.convert("RGB").copy()
    w, h = img.size
    sx, sy = 1.0, 1.0
    if ui_size and ui_size[0] and ui_size[1]:
        sx, sy = w / ui_size[0], h / ui_size[1]
    draw = ImageDraw.Draw(img)
    lw = line_width or max(2, round(min(w, h) / 360))
    font_size = max(12, round(min(w, h) / 34))
    font = _font(font_size)
    for el in elements:
        if el.som_id is None:
            continue
        color = PALETTE[(el.som_id - 1) % len(PALETTE)]
        left, top = round(el.bounds.left * sx), round(el.bounds.top * sy)
        right, bottom = round(el.bounds.right * sx) - 1, round(el.bounds.bottom * sy) - 1
        if right <= left or bottom <= top:
            continue
        draw.rectangle((left, top, right, bottom), outline=color, width=lw)
        tag = str(el.som_id)
        tb = draw.textbbox((0, 0), tag, font=font)
        tw, th = int(tb[2] - tb[0]), int(tb[3] - tb[1])
        pad = max(2, font_size // 6)
        box_w, box_h = tw + 2 * pad, th + 2 * pad
        # Prefer placing the tag just above the box; fall back to inside the top-left corner.
        tx, ty = left, top - box_h
        if ty < 0:
            ty = top
        tx = min(max(0, tx), w - box_w)
        ty = min(max(0, ty), h - box_h)
        draw.rectangle((tx, ty, tx + box_w, ty + box_h), fill=color)
        draw.text((tx + pad - tb[0], ty + pad - tb[1]), tag, fill=_text_color(color), font=font)
    return img


def downscale(image: Image.Image, max_dim: int) -> Image.Image:
    w, h = image.size
    longest = max(w, h)
    if longest <= max_dim:
        return image
    scale = max_dim / longest
    return image.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)


def encode_image(image: Image.Image, fmt: str = "jpeg", quality: int = 70) -> bytes:
    buf = io.BytesIO()
    if fmt == "jpeg":
        image.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
    else:
        image.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


@dataclass
class VisualDiff:
    changed_ratio: float
    bbox: tuple[int, int, int, int] | None

    @property
    def changed(self) -> bool:
        return self.changed_ratio > 0.002


def visual_diff(before: Image.Image, after: Image.Image, threshold: int = 24, sample_width: int = 270) -> VisualDiff:
    """Fraction of pixels that changed noticeably between two screenshots."""
    if before.size != after.size:
        after = after.resize(before.size)
    w, h = before.size
    scale = sample_width / w if w > sample_width else 1.0
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    a = before.convert("L").resize(size)
    b = after.convert("L").resize(size)
    diff = ImageChops.difference(a, b).point(lambda p: 255 if p > threshold else 0)
    hist = diff.histogram()
    changed = hist[255]
    total = size[0] * size[1]
    box = diff.getbbox()
    bbox: tuple[int, int, int, int] | None = None
    if box:
        bbox = (round(box[0] / scale), round(box[1] / scale), round(box[2] / scale), round(box[3] / scale))
    return VisualDiff(changed_ratio=changed / total if total else 0.0, bbox=bbox)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


@dataclass
class Capture:
    state: ScreenState
    image: Image.Image | None
    annotated: Image.Image | None

    def agent_image(self, settings: Settings) -> bytes | None:
        img = self.annotated or self.image
        if img is None:
            return None
        return encode_image(
            downscale(img, settings.screenshot_max_dim), settings.screenshot_format, settings.screenshot_quality
        )


class Perception:
    """Captures screen state and keeps the latest SoM mapping per device."""

    def __init__(self, adb: AdbManager, settings: Settings | None = None) -> None:
        self.adb = adb
        self.settings = settings or get_settings()
        self._last: dict[str, Capture] = {}
        self._lock = threading.Lock()
        self._counter = 0
        # Per-device screenshot directory override (set by an active QA session).
        self.out_dirs: dict[str, Path] = {}

    def capture(
        self,
        serial: str | None = None,
        screenshot: bool = True,
        annotate: bool = True,
        out_dir: Path | None = None,
        save: bool = True,
    ) -> Capture:
        serial = self.adb.resolve_serial(serial)
        xml = self.adb.dump_ui_xml(serial)
        image = self.adb.screenshot(serial) if screenshot else None
        # screencap is in device pixels of the current rotation, the same space as the
        # hierarchy bounds. Without a screenshot, fall back to `wm size` (+ rotation).
        screen_size = image.size if image is not None else self._screen_size_hint(serial, xml)
        analyzed = analyze_hierarchy(xml, screen_size)
        package, activity = self.adb.current_app(serial)
        try:
            keyboard = self.adb.keyboard_visible(serial)
        except Exception:
            keyboard = None
        state = ScreenState(
            serial=serial,
            package=package,
            activity=activity,
            width=analyzed.width,
            height=analyzed.height,
            elements=analyzed.elements,
            static_texts=analyzed.static_texts,
            ui_hash=analyzed.ui_hash,
            keyboard_visible=keyboard,
        )
        annotated = None
        if image is not None and annotate:
            annotated = annotate_screenshot(image, analyzed.elements, ui_size=(analyzed.width, analyzed.height))
        if save and image is not None:
            target = out_dir or self.out_dirs.get(serial) or (self.settings.ensure_artifact_dir() / "screens")
            target.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._counter += 1
                stem = f"{time.strftime('%Y%m%d-%H%M%S')}-{self._counter:04d}"
            raw_path = target / f"{stem}.jpg"
            downscale(image, max(self.settings.screenshot_max_dim, 1600)).convert("RGB").save(raw_path, quality=85)
            state.screenshot_path = str(raw_path)
            if annotated is not None:
                som_path = target / f"{stem}-som.jpg"
                downscale(annotated, max(self.settings.screenshot_max_dim, 1600)).save(som_path, quality=85)
                state.annotated_path = str(som_path)
        cap = Capture(state=state, image=image, annotated=annotated)
        with self._lock:
            self._last[serial] = cap
        return cap

    def _screen_size_hint(self, serial: str, xml: str) -> tuple[int, int] | None:
        try:
            info = self.adb.device_info(serial)
        except Exception:
            return None
        if not info.screen_width or not info.screen_height:
            return None
        m = re.search(r'<hierarchy[^>]*rotation="(\d)"', xml)
        if m and int(m.group(1)) % 2 == 1:
            return (info.screen_height, info.screen_width)
        return (info.screen_width, info.screen_height)

    def last(self, serial: str) -> Capture | None:
        with self._lock:
            return self._last.get(serial)

    def ensure_state(self, serial: str) -> ScreenState:
        cap = self.last(serial)
        if cap is None:
            cap = self.capture(serial, screenshot=False, annotate=False, save=False)
        return cap.state
