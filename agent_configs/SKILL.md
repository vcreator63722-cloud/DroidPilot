---
name: android-apk-qa
description: Install, explore, stress-test and debug Android APKs on a real device or emulator with the DroidPilot MCP server. Use after building an Android app, when asked to test or verify an APK, or when reproducing an Android crash/ANR.
---

# Android APK QA with DroidPilot

## Prerequisites

- The `droidpilot` MCP server is connected (tools such as `list_devices` and `get_screen` exist).
- An Android target: USB device with USB debugging, Wireless ADB, a local AVD, or Redroid (Linux + Docker).
- Run `doctor` first if anything fails. It checks the adb server, devices, SDK and Docker.

## How the agent perceives the app

`get_screen` returns two aligned views:

```text
Screen 1080x2340 | app=com.example.app | activity=com.example.app.LoginActivity | 5 interactive elements
 · TextView "Welcome back" #title @(540,250)
[1] EditText "Email" #email {editable} @(540,460)
[2] EditText "••••••" #password {editable} @(540,620)
[3] Button "Sign in" #login @(540,820)
[4] LinearLayout "Settings | Manage your account" #row_settings @(540,1080)
```

It also returns a screenshot with the same numbers drawn on boxes around each element.

- `[N]` is a **Set-of-Mark id**. Use `tap(som_id=N)`. Ids are only valid for the latest screen.
- `·` lines are static text. They have no id, but `tap(text="...")` still works.
- `#id` is the resource-id, so `tap(resource_id="login")` survives layout changes.
- Ask for the image (`get_screen`, or `return_image=true` on actions) to judge visual quality:
  alignment, clipping, colours, overlaps. Use the text tree for navigation, since it costs fewer tokens.

## Procedure

1. **Target**: `list_devices`. If none is online: `list_avds` → `boot_emulator(avd_name)`, or `start_redroid()`.
2. **Session**: `start_qa_session(package, apk_path=..., name="<what you test>")`.
3. **Navigate** one action at a time and read each result. It contains:
   - `screen_changed`: if false after a tap, the tap probably missed or the button is broken.
   - new crashes/ANRs with stack traces. **Stop and diagnose** when one appears.
4. **Cover the risky paths**:
   - Configuration change: `rotate_screen("landscape")`, then `rotate_screen("portrait")`.
   - Process death / fresh start: `launch_app(package, clear_data=true)`.
   - Connectivity: `set_network(airplane_mode=true)`, retry the action, then restore it.
   - Permissions: `set_permission(package, "CAMERA", grant=false)`, then the camera feature.
   - Deep links: `open_deep_link("scheme://path")`.
   - Long lists: `scroll_to(text="...")`.
   - Location features: `set_location(lat, lon)`.
5. **Stress**: `run_monkey_test(package, events=1000)` (keep the seed to reproduce), or `explore_app(package)` for an
   autonomous crawl that skips destructive buttons.
6. **Performance**: `get_performance(package)` before and after a heavy screen. Flag jank above 10%,
   a p90 frame time above 32 ms, or PSS that keeps growing over repeated navigation (a leak).
7. **Report**: `add_qa_finding` for each visual/UX defect, then `end_qa_session`.

## Self-healing loop

```text
build → install_apk/start_qa_session → reproduce → crash reported
     → open "First app frame" file:line → fix root cause → rebuild → replay steps → PASS
```

- Don't mark the task done while the verdict is FAIL.
- Don't wrap the crashing code in a blanket try/catch. Fix the null, state or lifecycle bug.
- Quote the report path and the top crash (exception plus first app frame) in your final message.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `No Android device online` | Boot an emulator / `connect_device("ip:port")` / plug in USB and accept the RSA prompt |
| `Multiple devices online` | Pass `serial` to every call |
| `INSTALL_FAILED_UPDATE_INCOMPATIBLE` | `uninstall_app(package)` then reinstall |
| `INSTALL_FAILED_NO_MATCHING_ABIS` | Use an x86_64 emulator image for x86 builds, or build a universal APK |
| Empty UI tree | Screen is a WebView/game/SurfaceView: use the screenshot and `tap(x=, y=)` |
| Non-ASCII text input fails | Keep `DROIDPILOT_USE_UIAUTOMATOR2=true` (default) |
