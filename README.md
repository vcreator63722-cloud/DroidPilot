# DroidPilot-MCP

**Autonomous Android QA & device control for AI coding agents.**

DroidPilot-MCP is an [MCP](https://modelcontextprotocol.io) server and CLI that lets Kiro, Claude Code, Cursor,
Windsurf or OpenCode install, see, operate, stress-test and debug an Android APK on a real device or a headless emulator.
With it, the agent's job doesn't end at `./gradlew assembleDebug`. It can run:

```text
Build → Install → Test → Catch bug (stack trace) → Fix → Retest → PASS
```

The project is local, open source (MIT), and needs no cloud device farm.

---

## What the agent gets

| Capability | How |
|---|---|
| **Targets** | USB devices, Wireless ADB (incl. Android 11+ pairing), local AVDs (headless), Dockerized [Redroid](https://github.com/remote-android/redroid-doc) |
| **App lifecycle** | install (with failure hints), launch with cold-start time, force-stop, `pm clear`, uninstall, permissions |
| **Eyes** | Compact accessibility tree + **Set-of-Mark** screenshot (numbered boxes on every interactive element) |
| **Hands** | tap by SoM id / text / resource-id / xy, long-press, type (unicode via uiautomator2), swipe, scroll-until-found, keys, rotate, deep links, network/airplane toggles, mock GPS |
| **Ears** | Background logcat ring buffer that detects **Java crashes, native crashes (tombstones), ANRs** and non-fatal logged exceptions, and attaches them to the action that caused them |
| **Perf** | `dumpsys meminfo` (PSS, Java/native heap) and `gfxinfo` (frames, jank %, percentiles, active FPS from framestats) |
| **Evidence** | `qa_report.md` + `report.json` with verdict, steps, SoM screenshots, crash traces and `screenrecord` MP4s |
| **Autopilot** | `explore_app` crawler (skips destructive buttons) and `run_monkey_test` stress testing with reproducible seeds |

### What the agent sees

`get_screen` returns a token-efficient tree…

```text
Screen 1080x2340 | app=com.example.app | activity=com.example.app.LoginActivity | 7 interactive elements
 · TextView "Welcome back" #title @(540,250)
[1] EditText "Email" #email {editable} @(540,460)
[2] EditText "••••••" #password {editable} @(540,620)
[3] Button "Sign in" #login @(540,820)
[4] LinearLayout "Settings | Manage your account" #row_settings @(540,1080)
[5] CheckBox "Remember me" #remember {checked} @(110,1250)
[6] Button "Disabled" #disabled {disabled} @(280,1400)
[7] RecyclerView "list" {scrollable} @(540,1850)
```

…plus the screenshot with the same numbers drawn on it. The agent calls `tap(som_id=3)` and gets back:

```text
tap: FAILED — tapped [3] Button "Sign in" #login @(540,820) — app crashed/ANR'd (1 event(s))
⚠  1 new crash/ANR event(s) detected:
JAVA_CRASH in com.example.app (pid 4321): java.lang.NullPointerException: Attempt to invoke virtual method ...
    at com.example.app.LoginViewModel.validate(LoginViewModel.kt:42)
    at com.example.app.LoginActivity.onClick(LoginActivity.kt:88)
  First app frame: at com.example.app.LoginViewModel.validate(LoginViewModel.kt:42)
```

---

## Architecture

```mermaid
flowchart LR
    Agent["AI agent<br/>(Kiro / Claude Code / Cursor / OpenCode)"] -- MCP stdio / HTTP --> Server["mcp_server.py<br/>42 tools"]
    CLI["cli.py<br/>droidpilot …"] --> Facade
    Server --> Facade["qa_runner.DroidPilot<br/>(composition root)"]
    Facade --> QA["QARunner<br/>sessions · explorer · monkey · reports"]
    Facade --> Actions["ActionEngine<br/>tap · type · swipe · scroll_to …"]
    Actions --> Perception["Perception<br/>XML → SoM tree + annotated PNG"]
    Actions --> Diag["Diagnostics<br/>logcat watcher · meminfo · gfxinfo · screenrecord"]
    Facade --> Emu["EmulatorManager<br/>AVD · Redroid (docker compose)"]
    Perception & Diag & Actions & Emu --> ADB["AdbManager<br/>adbutils (+ uiautomator2)"]
    ADB --> Devices[("USB · Wi-Fi · AVD · Redroid")]
```

Each action follows the same sequence: take a logcat cursor, perform the gesture, wait for the UI to settle, re-dump
the UI (fresh SoM ids, `screen_changed`), then collect any crash/ANR events after the cursor. Because of this, an
agent can't miss a crash.

```text
src/droidpilot/
├── config.py            Settings (DROIDPILOT_* env vars)
├── models.py            Pydantic schemas: DeviceInfo, UIElement, ScreenState, ActionResult, CrashEvent, QAReport…
├── adb_manager.py       Discovery, install/launch, permissions, network, location, input, UI dump, APK manifest reader
├── emulator_manager.py  AVD create/boot/stop, Redroid lifecycle
├── perception.py        Hierarchy filtering, label merging, SoM rendering, visual diff
├── actions.py           Crash-aware high-level actions
├── diagnostics.py       Logcat crash/ANR state machine, ring buffer, perf parsers, screen recording
├── qa_runner.py         QA sessions, explorer, monkey, Markdown/JSON report, DroidPilot facade, doctor
├── mcp_server.py        MCP tools (FastMCP on mcp 1.x, MCPServer on mcp 2.x)
└── cli.py               Typer CLI
```

---

## Quickstart

### 1. Install

Requires Python 3.11+. `adbutils` ships an `adb` binary, so platform-tools are optional.

```bash
# Run without installing (recommended for MCP configs)
uvx --from git+https://github.com/vcreator63722-cloud/DroidPilot droidpilot doctor

# Or install
pip install "git+https://github.com/vcreator63722-cloud/DroidPilot"
# From a checkout, for development
pip install -e ".[dev]"
```

### 2. Get an Android target

| Option | Command |
|---|---|
| USB phone | Enable *Developer options → USB debugging*, plug in, accept the RSA prompt |
| Wireless ADB (Android 11+) | *Wireless debugging → Pair with code*, then `pair_device("ip:pairport", "123456")` and `connect_device("ip:port")` |
| Local AVD | `droidpilot avds` then `droidpilot boot Pixel_8_API_34` (headless; `--window` to show it) |
| Redroid (Linux) | `sudo modprobe binder_linux devices=binder,hwbinder,vndbinder` then `droidpilot boot --redroid --android-version 14` |

Redroid uses [`docker/docker-compose.redroid.yml`](docker/docker-compose.redroid.yml), which binds ADB to `127.0.0.1:5555`
because Redroid's adbd accepts connections without authorization. It needs a Linux kernel with binder. On macOS or
Windows, run it inside a Linux VM or WSL2 with a binder-enabled kernel, or use an AVD instead.

```bash
droidpilot doctor     # adb server, devices, uiautomator2, SDK, Docker
droidpilot devices
```

### 3. Connect your agent

**Kiro**: copy [`agent_configs/kiro_mcp.json`](agent_configs/kiro_mcp.json) to `.kiro/settings/mcp.json`
(workspace) or `~/.kiro/settings/mcp.json` (user). Copy
[`agent_configs/kiro_steering_android_qa.md`](agent_configs/kiro_steering_android_qa.md) to `.kiro/steering/` so
Kiro always closes the loop with a device test.

**Claude Code**: put [`agent_configs/claude_cursor_mcp.json`](agent_configs/claude_cursor_mcp.json) in `.mcp.json` at
the project root, or run:

```bash
claude mcp add droidpilot -- uvx --from git+https://github.com/vcreator63722-cloud/DroidPilot droidpilot-mcp
```

**Cursor / Windsurf**: use the same JSON in `.cursor/mcp.json` or `~/.codeium/windsurf/mcp_config.json`.

**OpenCode** (`opencode.json`):

```json
{
  "mcp": {
    "droidpilot": {
      "type": "local",
      "command": ["uvx", "--from", "git+https://github.com/vcreator63722-cloud/DroidPilot", "droidpilot-mcp"],
      "enabled": true
    }
  }
}
```

**Agent skill**: [`agent_configs/SKILL.md`](agent_configs/SKILL.md) is a self-contained procedure for autonomous APK
testing. Drop it into your agent's skills directory (e.g. `.claude/skills/android-apk-qa/SKILL.md`).

**HTTP transport** (remote agent or several clients):

```bash
droidpilot-mcp --transport streamable-http --host 127.0.0.1 --port 8765   # endpoint: http://127.0.0.1:8765/mcp
```

Only bind to a non-loopback address on a trusted network. Anyone who can reach the port can control your devices.

### 4. Ask your agent

> Build the app, install it on the emulator, log in with test@example.com / hunter2, rotate the screen on the
> dashboard, go offline and pull to refresh. Fix any crash you find and give me the QA report.

---

## CLI

```bash
droidpilot doctor                         # environment check
droidpilot devices                        # list targets
droidpilot connect 192.168.1.20:5555      # Wireless ADB
droidpilot boot Pixel_8_API_34 [--window] # boot AVD
droidpilot boot --redroid                 # boot Redroid
droidpilot stop emulator-5554 | --redroid
droidpilot install app-debug.apk
droidpilot inspect -o screen.png          # SoM tree + annotated screenshot
droidpilot test-apk app-debug.apk --steps 40 --monkey 500 --record --seed 7   # exit code 1 on FAIL (CI-friendly)
droidpilot monkey com.example.app --events 2000
droidpilot serve [--transport streamable-http]
```

## MCP tools

| Group | Tools |
|---|---|
| Environment | `doctor`, `list_devices`, `connect_device`, `pair_device`, `disconnect_device` |
| Emulators | `list_avds`, `create_avd`, `boot_emulator`, `stop_emulator`, `start_redroid`, `stop_redroid` |
| Apps | `install_apk`, `uninstall_app`, `launch_app`, `stop_app`, `clear_app_data`, `list_packages`, `get_current_app` |
| Perception | `get_screen` |
| Interaction | `tap`, `long_press`, `input_text`, `swipe`, `scroll_to`, `press_key`, `rotate_screen`, `open_deep_link`, `wait_for_element` |
| Conditions | `set_network`, `set_permission`, `list_permissions`, `set_location` |
| Diagnostics | `get_crashes`, `get_logs`, `get_performance`, `start_screen_recording`, `stop_screen_recording` |
| QA | `start_qa_session`, `add_qa_finding`, `end_qa_session`, `run_monkey_test`, `explore_app` |

Interaction tools return the refreshed compact tree by default (`return_screen=true`) and the image on request
(`return_image=true`), which saves a `get_screen` round trip.

## QA reports

`end_qa_session`, `explore_app` and `droidpilot test-apk` write the following files:

```text
droidpilot_artifacts/sessions/20261128-184408-app/
├── qa_report.md      verdict, device, summary, crashes (raw trace + "start fixing at"), findings, steps, perf, recordings
├── report.json       the same data, machine-readable (QAReport schema)
├── crashes/001-java_crash.txt
├── screens/…-som.jpg annotated screenshot for every step
└── recordings/…mp4
```

The verdict is **FAIL** on any Java/native crash or ANR, a failed install/launch, or a `critical`/`high` finding. It
is **PASS** when steps ran cleanly and **INCONCLUSIVE** when nothing was tested.

## Configuration

All settings are environment variables. They can go in the `env` block of the MCP config.

| Variable | Default | Meaning |
|---|---|---|
| `DROIDPILOT_ARTIFACT_DIR` | `droidpilot_artifacts` | Where screenshots, reports and recordings go |
| `DROIDPILOT_DEFAULT_SERIAL` / `ANDROID_SERIAL` | – | Default device when several are connected |
| `DROIDPILOT_ADB_HOST` / `DROIDPILOT_ADB_PORT` | `127.0.0.1` / `5037` | ADB server |
| `DROIDPILOT_USE_UIAUTOMATOR2` | `true` | Use the uiautomator2 agent (faster dumps, unicode typing); falls back to pure ADB |
| `DROIDPILOT_SCREENSHOT_MAX_DIM` | `1280` | Longest side of images sent to the model |
| `DROIDPILOT_SCREENSHOT_FORMAT` / `_QUALITY` | `jpeg` / `70` | Image encoding for the model |
| `DROIDPILOT_UI_SETTLE_SECONDS` | `0.8` | Wait after each action before re-reading the screen |
| `DROIDPILOT_LOGCAT_BUFFER_LINES` | `5000` | Logcat ring buffer size |
| `DROIDPILOT_LOGCAT_BUFFERS` | `main,system,crash` | `logcat -b` buffers |
| `DROIDPILOT_COMMAND_TIMEOUT` / `_INSTALL_TIMEOUT` / `_BOOT_TIMEOUT` | `30` / `300` / `300` | Seconds |
| `ANDROID_SDK_ROOT` / `ANDROID_HOME` | auto-detected | SDK for `emulator` / `avdmanager` |
| `DROIDPILOT_REDROID_IMAGE` / `_PORT` / `_COMPOSE_FILE` | `redroid/redroid:14.0.0-latest` / `5555` | Redroid |

## Security notes

- Tool arguments come from an LLM, so DroidPilot validates package, activity, permission and address names against
  strict patterns and shell-quotes free text (deep-link URIs, typed text). There is deliberately no raw "adb shell" tool.
- The explorer skips buttons labelled like logout, delete, buy, pay, send, etc. unless `allow_destructive=true`.
  Point it at test accounts anyway.
- Redroid and the HTTP transport bind to localhost by default.

## Limitations

- WebViews, games and Compose screens without semantics may expose few nodes. Use the screenshot with `tap(x=, y=)`.
- `screenrecord` caps recordings at 180 s, and some Redroid images have no hardware encoder.
- Mock location on physical devices needs Android 12+. AVDs use the emulator console (`geo fix`).
- `adb shell input text` is ASCII-only. Unicode typing needs uiautomator2 (enabled by default).

## Development

```bash
pip install -e ".[dev]"
pytest              # unit tests (no device needed)
ruff check src tests && ruff format --check src tests
mypy                # strict
```

## License

[MIT](LICENSE)
