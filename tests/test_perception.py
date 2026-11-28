from __future__ import annotations

from PIL import Image

from droidpilot.models import Bounds, ScreenState, UIElement
from droidpilot.perception import (
    PALETTE,
    analyze_hierarchy,
    annotate_screenshot,
    downscale,
    find_elements,
    parse_bounds,
    parse_ui_xml,
    visual_diff,
)

LOGIN_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.example.app"
        content-desc="" clickable="false" enabled="true" bounds="[0,0][1080,2340]">
    <node index="0" text="Welcome back" resource-id="com.example.app:id/title" class="android.widget.TextView"
          package="com.example.app" content-desc="" clickable="false" enabled="true" bounds="[60,200][1020,300]" />
    <node index="1" text="" resource-id="com.example.app:id/email" class="android.widget.EditText"
          package="com.example.app" content-desc="" clickable="true" focusable="true" enabled="true"
          hint="Email" bounds="[60,400][1020,520]" />
    <node index="2" text="secret" resource-id="com.example.app:id/password" class="android.widget.EditText"
          package="com.example.app" content-desc="" clickable="true" password="true" enabled="true"
          bounds="[60,560][1020,680]" />
    <node index="3" text="" resource-id="com.example.app:id/login_container" class="android.widget.FrameLayout"
          package="com.example.app" content-desc="" clickable="true" enabled="true" bounds="[60,760][1020,880]">
      <node index="0" text="Sign in" resource-id="com.example.app:id/login" class="android.widget.Button"
            package="com.example.app" content-desc="" clickable="true" enabled="true" bounds="[60,760][1020,880]" />
    </node>
    <node index="4" text="" resource-id="com.example.app:id/row_settings" class="android.widget.LinearLayout"
          package="com.example.app" content-desc="" clickable="true" enabled="true" bounds="[0,1000][1080,1160]">
      <node index="0" text="Settings" class="android.widget.TextView" package="com.example.app"
            clickable="false" enabled="true" bounds="[40,1010][600,1080]" />
      <node index="1" text="Manage your account" class="android.widget.TextView" package="com.example.app"
            clickable="false" enabled="true" bounds="[40,1080][800,1150]" />
    </node>
    <node index="5" text="" resource-id="com.example.app:id/remember" class="android.widget.CheckBox"
          package="com.example.app" content-desc="Remember me" checkable="true" checked="true" clickable="true"
          enabled="true" bounds="[60,1200][160,1300]" />
    <node index="6" text="Disabled" resource-id="com.example.app:id/disabled" class="android.widget.Button"
          package="com.example.app" clickable="true" enabled="false" bounds="[60,1350][500,1450]" />
    <node index="7" text="Ghost" resource-id="" class="android.widget.Button" package="com.example.app"
          clickable="true" enabled="true" bounds="[0,0][0,0]" />
    <node index="8" text="Offscreen" resource-id="" class="android.widget.Button" package="com.example.app"
          clickable="true" enabled="true" bounds="[0,2500][1080,2600]" />
    <node index="9" text="" resource-id="com.example.app:id/list" class="androidx.recyclerview.widget.RecyclerView"
          package="com.example.app" scrollable="true" enabled="true" bounds="[0,1500][1080,2200]">
      <node index="0" text="Item 1" class="android.widget.TextView" package="com.example.app"
            clickable="false" enabled="true" bounds="[0,1500][1080,1600]" />
    </node>
  </node>
</hierarchy>
"""


def test_parse_bounds() -> None:
    b = parse_bounds("[10,20][110,220]")
    assert b == Bounds(left=10, top=20, right=110, bottom=220)
    assert b is not None and b.center == (60, 120) and b.width == 100 and b.height == 200
    assert parse_bounds("garbage") is None


def test_parse_ui_xml_keeps_all_nodes() -> None:
    nodes = parse_ui_xml(LOGIN_XML)
    assert len(nodes) == 15
    email = next(n for n in nodes if n.short_id == "email")
    assert email.is_editable and email.hint == "Email" and email.label == "Email"


def test_analyze_filters_and_numbers_interactive_elements() -> None:
    screen = analyze_hierarchy(LOGIN_XML, (1080, 2340))
    labels = [(e.som_id, e.label) for e in screen.elements]
    # Reading order, 1-based, zero-size and off-screen elements excluded.
    assert [sid for sid, _ in labels] == list(range(1, len(labels) + 1))
    names = [label for _, label in labels]
    assert "Ghost" not in names and "Offscreen" not in names
    assert names[:2] == ["Email", "secret"]
    # Clickable container with identical bounds collapsed into the Button child.
    sign_in = [e for e in screen.elements if e.label == "Sign in"]
    assert len(sign_in) == 1 and sign_in[0].short_class == "Button"
    assert all(e.short_id != "login_container" for e in screen.elements)
    # Row container gets a derived label from its text children, which are absorbed.
    row = next(e for e in screen.elements if e.short_id == "row_settings")
    assert row.derived_label == "Settings | Manage your account"
    static = [s.text for s in screen.static_texts]
    assert "Welcome back" in static and "Settings" not in static
    # Scrollable containers do not absorb their children.
    assert "Item 1" in static
    disabled = next(e for e in screen.elements if e.label == "Disabled")
    assert not disabled.enabled


def test_compact_tree_is_token_friendly() -> None:
    screen = analyze_hierarchy(LOGIN_XML, (1080, 2340))
    state = ScreenState(
        serial="emulator-5554",
        package="com.example.app",
        activity="com.example.app.LoginActivity",
        width=screen.width,
        height=screen.height,
        elements=screen.elements,
        static_texts=screen.static_texts,
    )
    tree = state.compact_tree()
    assert tree.splitlines()[0].startswith("Screen 1080x2340 | app=com.example.app")
    assert '[3] Button "Sign in" #login @(540,820)' in tree
    assert "{editable}" in tree
    assert "{checked}" in tree
    assert "{disabled}" in tree
    assert "secret" not in tree  # password text masked
    assert ' · TextView "Welcome back"' in tree


def test_ui_hash_changes_with_content() -> None:
    a = analyze_hierarchy(LOGIN_XML, (1080, 2340)).ui_hash
    b = analyze_hierarchy(LOGIN_XML.replace("Welcome back", "Hello"), (1080, 2340)).ui_hash
    assert a != b
    assert a == analyze_hierarchy(LOGIN_XML, (1080, 2340)).ui_hash


def test_find_elements_prefers_exact_and_specific() -> None:
    screen = analyze_hierarchy(LOGIN_XML, (1080, 2340))
    hits = find_elements(screen.elements, text="sign in")
    assert hits and hits[0].label == "Sign in"
    assert find_elements(screen.elements, resource_id="email")[0].short_id == "email"
    assert find_elements(screen.elements, content_desc="remember")[0].checkable
    assert find_elements(screen.elements, text="nonexistent") == []


def test_som_annotation_draws_boxes_in_right_place() -> None:
    img = Image.new("RGB", (540, 1170), (255, 255, 255))  # half-resolution screenshot
    el = UIElement(
        som_id=1,
        class_name="android.widget.Button",
        text="OK",
        bounds=Bounds(left=200, top=1000, right=800, bottom=1200),
        clickable=True,
    )
    out = annotate_screenshot(img, [el], ui_size=(1080, 2340), line_width=3)
    assert out.size == img.size and img.getpixel((100, 500)) == (255, 255, 255)  # input untouched
    color = PALETTE[0]
    # Box scaled by 0.5: left edge at x=100, spanning y=500..600.
    assert out.getpixel((101, 560)) == color
    assert out.getpixel((300, 560)) == (255, 255, 255)  # interior not filled
    # Label tag sits above the box (filled with the box colour).
    tag_pixels = [out.getpixel((x, y)) for x in range(100, 115) for y in range(470, 500)]
    assert color in tag_pixels


def test_som_tag_clamped_inside_image_at_top() -> None:
    img = Image.new("RGB", (200, 200), (255, 255, 255))
    el = UIElement(som_id=2, bounds=Bounds(left=0, top=0, right=100, bottom=50), clickable=True)
    out = annotate_screenshot(img, [el])
    assert out.getpixel((2, 2)) == PALETTE[1]


def test_downscale_and_visual_diff() -> None:
    big = Image.new("RGB", (1080, 2340), (0, 0, 0))
    small = downscale(big, 1280)
    assert max(small.size) == 1280
    assert downscale(small, 2000) is small
    after = big.copy()
    after.paste((255, 255, 255), (0, 0, 1080, 234))  # top 10% changed
    diff = visual_diff(big, after)
    assert diff.changed and 0.08 < diff.changed_ratio < 0.12
    assert diff.bbox is not None and diff.bbox[1] == 0
    assert not visual_diff(big, big.copy()).changed
