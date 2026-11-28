"""Human-friendly CLI mirroring the most useful MCP tools."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn, Optional

import typer
from rich.console import Console
from rich.table import Table

from droidpilot import __version__
from droidpilot.adb_manager import DroidPilotError, read_apk_manifest
from droidpilot.models import DeviceInfo, Verdict

if TYPE_CHECKING:  # pragma: no cover
    from droidpilot.qa_runner import DroidPilot

app = typer.Typer(
    name="droidpilot",
    help="DroidPilot-MCP: autonomous Android QA & device control for AI coding agents.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
err = Console(stderr=True)

SerialOpt = Annotated[Optional[str], typer.Option("--serial", "-s", help="Device serial (default: only device).")]  # noqa: UP045


def _pilot() -> DroidPilot:
    # Lazy import keeps `--help` fast.
    from droidpilot.qa_runner import DroidPilot

    return DroidPilot()


def _fail(exc: Exception) -> NoReturn:
    err.print(f"[bold red]error:[/] {exc}")
    raise typer.Exit(1)


@app.callback()
def _main(verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )


@app.command()
def version() -> None:
    """Print the DroidPilot version."""
    console.print(f"droidpilot {__version__}")


@app.command()
def doctor() -> None:
    """Check adb, devices, uiautomator2, Android SDK and Docker."""
    checks = _pilot().doctor()
    table = Table(title="DroidPilot doctor")
    for col in ("", "Check", "Detail"):
        table.add_column(col)
    for c in checks:
        mark = "[green]✔[/]" if c["ok"] else ("[red]✘[/]" if c["required"] else "[yellow]–[/]")
        table.add_row(mark, c["check"], str(c["detail"]))
    console.print(table)
    if any(not c["ok"] and c["required"] for c in checks):
        raise typer.Exit(1)


def _device_table(devices: list[DeviceInfo]) -> Table:
    table = Table(title="Android targets")
    for col in ("Serial", "Type", "State", "Model", "Android", "Screen"):
        table.add_column(col)
    for d in devices:
        table.add_row(
            d.serial,
            d.kind.value,
            d.state,
            f"{d.manufacturer or ''} {d.model or ''}".strip(),
            f"{d.android_version or '?'} (API {d.sdk or '?'})",
            f"{d.screen_width}x{d.screen_height}" if d.screen_width else "",
        )
    return table


@app.command()
def devices() -> None:
    """List connected devices, emulators and Redroid containers."""
    try:
        found = _pilot().adb.list_devices()
    except Exception as exc:
        _fail(exc)
    if not found:
        console.print(
            "No devices. Try `droidpilot boot <avd>`, `droidpilot boot --redroid` or `droidpilot connect <ip>`."
        )
        return
    console.print(_device_table(found))


@app.command()
def connect(address: str) -> None:
    """Connect to a Wireless-ADB / TCP device (host[:port])."""
    try:
        console.print(_pilot().adb.connect(address))
    except DroidPilotError as exc:
        _fail(exc)


@app.command()
def avds() -> None:
    """List local Android Virtual Devices."""
    names = _pilot().emulators.list_avds()
    console.print("\n".join(names) if names else "No AVDs found.")


@app.command()
def boot(
    avd: Annotated[Optional[str], typer.Argument(help="AVD name (omit with --redroid).")] = None,  # noqa: UP045
    redroid: Annotated[bool, typer.Option("--redroid", help="Start a Redroid Docker container instead.")] = False,
    android_version: Annotated[str, typer.Option(help="Redroid Android version (11-14).")] = "14",
    window: Annotated[bool, typer.Option("--window", help="Show the emulator window.")] = False,
    wipe: Annotated[bool, typer.Option("--wipe", help="Wipe AVD data.")] = False,
) -> None:
    """Boot an AVD (headless by default) or a Redroid container and wait for boot."""
    pilot = _pilot()
    try:
        with console.status("Booting Android…"):
            if redroid:
                info = pilot.emulators.start_redroid(android_version)
            elif avd:
                info = pilot.emulators.boot_avd(avd, headless=not window, wipe_data=wipe)
            else:
                raise DroidPilotError("Give an AVD name or --redroid.")
    except DroidPilotError as exc:
        _fail(exc)
    console.print(f"[green]Ready:[/] {info.describe() if isinstance(info, DeviceInfo) else info}")


@app.command()
def stop(
    serial: Annotated[Optional[str], typer.Argument(help="Emulator serial, or omit with --redroid.")] = None,  # noqa: UP045
    redroid: Annotated[bool, typer.Option("--redroid")] = False,
) -> None:
    """Stop an emulator or the Redroid container."""
    pilot = _pilot()
    try:
        console.print(pilot.emulators.stop_redroid() if redroid else pilot.emulators.stop_emulator(serial or ""))
    except DroidPilotError as exc:
        _fail(exc)


@app.command()
def install(apk: Path, serial: SerialOpt = None) -> None:
    """Install an APK (replacing, test-only allowed, permissions granted)."""
    try:
        res = _pilot().adb.install_apk(apk, serial)
    except DroidPilotError as exc:
        _fail(exc)
    console.print(res.to_text())
    if not res.success:
        raise typer.Exit(1)


@app.command()
def inspect(
    serial: SerialOpt = None,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write annotated PNG here.")] = None,  # noqa: UP045
) -> None:
    """Capture the screen: print the compact SoM tree and save the annotated screenshot."""
    pilot = _pilot()
    try:
        cap = pilot.perception.capture(serial)
    except DroidPilotError as exc:
        _fail(exc)
    console.print(cap.state.compact_tree(), markup=False, highlight=False)
    if output and cap.annotated is not None:
        cap.annotated.save(output)
        console.print(f"[green]saved[/] {output}")
    elif cap.state.annotated_path:
        console.print(f"annotated screenshot: {cap.state.annotated_path}")


@app.command("test-apk")
def test_apk(
    apk: Annotated[Path, typer.Argument(help="APK to install and test.")],
    package: Annotated[Optional[str], typer.Option(help="Package name (auto-detected from APK).")] = None,  # noqa: UP045
    steps: Annotated[int, typer.Option(help="Explorer steps.")] = 40,
    monkey: Annotated[int, typer.Option(help="Extra monkey events after exploring (0 = skip).")] = 0,
    record: Annotated[bool, typer.Option("--record", help="Record an MP4 of the run.")] = False,
    seed: Annotated[Optional[int], typer.Option(help="Random seed for reproducible runs.")] = None,  # noqa: UP045
    serial: SerialOpt = None,
) -> None:
    """Install an APK, explore it autonomously (+ optional monkey), and write a QA report. Exit 1 on FAIL."""
    pilot = _pilot()
    pkg = package or read_apk_manifest(apk).get("package")
    if not pkg:
        _fail(DroidPilotError("Could not read package name from APK; pass --package."))
    try:
        with console.status(f"Testing {pkg}…"):
            session, setup = pilot.qa.start_session(
                pkg, serial, apk_path=str(apk), record_video=record, name="test-apk"
            )
            for r in setup:
                console.print(r.to_text(), markup=False)
            if not session.setup_failed:
                pilot.qa.explore(pkg, session.serial, max_steps=steps, seed=seed)
                if monkey > 0:
                    console.print(
                        pilot.qa.run_monkey(pkg, monkey, seed=seed, serial=session.serial).to_text(), markup=False
                    )
            report = pilot.qa.end_session(session.id)
    except DroidPilotError as exc:
        _fail(exc)
    finally:
        pilot.close()
    from droidpilot.qa_runner import report_summary

    color = {"PASS": "green", "FAIL": "red"}.get(report.verdict.value, "yellow")
    console.print(f"[bold {color}]{report.verdict.value}[/]")
    console.print(report_summary(report), markup=False)
    if report.verdict is Verdict.FAIL:
        raise typer.Exit(1)


@app.command("monkey")
def monkey_cmd(
    package: str,
    events: int = 1000,
    throttle: int = 100,
    seed: Optional[int] = None,  # noqa: UP045
    serial: SerialOpt = None,
) -> None:
    """Run a monkey stress test against an installed app."""
    pilot = _pilot()
    try:
        res = pilot.qa.run_monkey(package, events, throttle, seed, serial)
    except DroidPilotError as exc:
        _fail(exc)
    finally:
        pilot.close()
    console.print(res.to_text(), markup=False)
    if not res.success:
        raise typer.Exit(1)


@app.command()
def serve(
    transport: Annotated[str, typer.Option(help="stdio | streamable-http")] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    """Start the MCP server (same as `droidpilot-mcp`)."""
    if transport not in ("stdio", "streamable-http"):
        _fail(DroidPilotError("transport must be stdio or streamable-http"))
    from droidpilot.mcp_server import main as mcp_main

    mcp_main(["--transport", transport, "--host", host, "--port", str(port)])


def main() -> None:
    app()


if __name__ == "__main__":
    main()
