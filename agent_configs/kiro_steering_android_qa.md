---
inclusion: always
---

# Android QA loop (DroidPilot MCP)

This project is an Android app. A build that compiles is not done. Verify every change on a
device with the `droidpilot` MCP tools before reporting the task as complete.

## Required loop

1. **Build**: `./gradlew assembleDebug`. The APK is at `app/build/outputs/apk/debug/app-debug.apk`.
2. **Target**: call `list_devices`. If none is online, `boot_emulator` (an AVD from `list_avds`)
   or `start_redroid` on Linux. Pass `serial` to every tool when more than one device is online.
3. **Install & start**: `start_qa_session(package=<applicationId>, apk_path=<apk>, name=<feature>)`.
   This installs the APK, clears data, launches the app and starts crash monitoring.
4. **Verify the change**: `get_screen`, then act with `tap(som_id=N)`, `input_text`, `scroll_to`,
   `press_key("back")`. SoM ids change after every action, so use the ids from the latest output.
   - Exercise the happy path of the feature you changed.
   - Also test: rotation (`rotate_screen("landscape")` and back), offline (`set_network(airplane_mode=true)`),
     empty input / invalid input, and back navigation.
   - For permission flows install with `grant_permissions=false`, or `set_permission(..., grant=false)`.
5. **Record visual bugs** with `add_qa_finding` (overlapping/clipped text, wrong strings, broken layout
   in landscape, missing loading/error states). Use severity `high` for anything that blocks a user.
6. **Finish**: `end_qa_session`, then read the verdict.

## When a crash or ANR is reported

- Each action result lists new crashes with a stack trace and a **First app frame**. Open that file
  and line first.
- Fix the root cause. Don't add a try/catch just to hide the crash.
- Rebuild, start a new QA session, and replay the exact steps that crashed. Repeat until the verdict is PASS.
- Use `get_logs(package=..., min_level="W")` for context when the stack trace alone is not enough.

## Definition of done

- `end_qa_session` verdict is **PASS** for the flows you touched.
- No new Java/native crash or ANR, and no unresolved `high`/`critical` findings.
- Mention the report path (`droidpilot_artifacts/sessions/<id>/qa_report.md`) in your summary.
