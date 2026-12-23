"""Command line interface for the Altruist tester."""

import math
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Protocol

import serial
import typer

from altruist_tester import __version__
from altruist_tester.acceptance import (
    assess_capture,
    confirmed_failure,
    confirmed_recovery,
    decision,
    production_repeat,
    startup_evidence,
)
from altruist_tester.artifacts import (
    BatchArtifacts,
    BatchDeviceArtifacts,
    capture_warning,
    create_batch_artifacts,
    create_run_artifacts,
    load_summary,
    observed_errors_line,
    utc_now,
)
from altruist_tester.batch_generation import generate_batch_toml
from altruist_tester.batch_review import peer_lines, read_batch, timing_lines
from altruist_tester.batch_terminal import (
    BatchSlotStatus,
    BatchTerminal,
    compact_worker_error,
    terminal_text,
)
from altruist_tester.config import (
    ACCEPTANCE_WINDOWS,
    BATCH_DEVICE_MODELS,
    PRODUCTION_REPEAT_SECONDS,
    BatchConfig,
    BatchDeviceConfig,
    ConfigError,
    TesterConfig,
    capture_window,
    load_batch_config,
    load_tester_config,
    parse_mac,
    parse_wait_port_timeout,
    validate_acceptance_profile,
    validate_batch_config,
)
from altruist_tester.duration import DurationParseError, parse_duration_seconds
from altruist_tester.history import build_commit, quality_lines, read_attempts
from altruist_tester.identity import (
    DeviceIdentity,
    detect_device_identity,
    normalize_device_id,
)
from altruist_tester.ports import SerialPortInfo, list_serial_ports
from altruist_tester.progress import read_worker_status, write_worker_status
from altruist_tester.rules.engine import (
    RuleEngineConfig,
    RuleEngineResult,
    evaluate_rules,
)
from altruist_tester.rules.log_contract import DAMAGED_BUILD, firmware_profile_error
from altruist_tester.rules.presence import (
    UnknownExpectedSensorError,
    expected_metrics_for_sensors,
)
from altruist_tester.sensor_acceptance import measurement_coverage
from altruist_tester.serial_logger import (
    SerialIdentityError,
    SerialLogProgress,
    SerialSettingsError,
    capture_raw_serial,
)
from altruist_tester.sound import PHASE, SoundCheck

DEFAULT_OUTPUT_DIR = Path("runs")
BATCH_PROGRESS_INTERVAL_SECONDS = 10.0
BATCH_TERMINATE_GRACE_SECONDS = 5.0
RUN_PROGRESS_FILE_INTERVAL_SECONDS = 5 * 60


class BatchInterrupted(RuntimeError):
    """Raised when a batch run receives an external interruption signal."""


class RuleReportMessage(Protocol):
    """Report subset used for CLI status output."""

    status: str
    message: str


@dataclass(frozen=True, slots=True)
class BatchWorkerProcess:
    """One subprocess worker launched for a batch device slot."""

    slot: str
    command: list[str]
    output_dir: Path
    stdout_log: Path
    stderr_log: Path
    process: subprocess.Popen[str]


@dataclass(frozen=True, slots=True)
class BatchWorkerStartFailure:
    """A batch worker that could not be launched."""

    slot: str
    command: list[str]
    output_dir: Path
    stdout_log: Path
    stderr_log: Path
    error: str


app = typer.Typer(
    help=(
        "Post-assembly burn-in tester for Altruist devices. "
        "The initial workflow focuses on one USB-C serial device."
    ),
    no_args_is_help=True,
)


def version_callback(value: bool) -> None:
    """Print the package version for Typer's eager ``--version`` option."""

    if value:
        typer.echo(f"altruist-tester {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=version_callback,
            help="Show the installed tester version.",
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Run Altruist tester commands."""


def _format_port_info(port: SerialPortInfo) -> str:
    parts = [port.device]
    details = []
    if port.description:
        details.append(port.description)
    if port.manufacturer:
        details.append(port.manufacturer)
    if port.product and port.product != port.description:
        details.append(port.product)
    if port.vid_pid:
        details.append(f"VID:PID={port.vid_pid}")
    if port.serial_number:
        details.append(f"SER={port.serial_number}")
        device_id = normalize_device_id(port.serial_number)
        if device_id is not None:
            details.append(f"device_id={device_id}")
    if port.location:
        details.append(f"LOCATION={port.location}")
    if port.hwid:
        details.append(f"HWID={port.hwid}")
    if details:
        parts.append(" - " + "; ".join(details))
    return "".join(parts)


def _print_ports(port_infos: list[SerialPortInfo]) -> None:
    if not port_infos:
        typer.echo("No serial ports found.")
        return

    for port_info in port_infos:
        typer.echo(_format_port_info(port_info))


def _format_optional_path(path: Path | None) -> str:
    if path is None:
        return "<none>"
    return str(path)


def _format_batch_identity(identity: DeviceIdentity) -> str:
    if identity.device_id is None and identity.usb_serial is None:
        return "<not detected>"

    parts = []
    if identity.device_id is not None:
        parts.append(f"device_id={identity.device_id}")
    if identity.mac is not None:
        parts.append(f"mac={identity.mac}")
    if identity.usb_serial is not None:
        parts.append(f"usb_serial={identity.usb_serial}")
    return ", ".join(parts)


def _sound_check(
    mode: str | None, duration: int, rise: float | None, start: str | None
) -> SoundCheck | None:
    if rise is None and start is None:
        return None
    if mode != "production" or rise is None or not math.isfinite(rise) or rise <= 0:
        raise typer.BadParameter(
            "Sound requires production and a positive finite --sound-rise-db"
        )
    now = utc_now()
    try:
        when = (
            datetime.fromisoformat(start)
            if start is not None
            else (now + timedelta(minutes=6)).replace(microsecond=0)
        )
    except ValueError as exc:
        raise typer.BadParameter(
            "Use an ISO timestamp with UTC offset for --sound-start"
        ) from exc
    if (
        when.tzinfo is None
        or not PHASE <= when - now <= timedelta(seconds=duration) - 2 * PHASE
    ):
        raise typer.BadParameter(
            "--sound-start needs a UTC offset, 4 min before and 8 min remaining"
        )
    return SoundCheck(when.astimezone(UTC), rise)


def _show_sound(check: SoundCheck, *, preview: bool = False) -> None:
    label = "Preview only" if preview else "Play external sound"
    typer.echo(
        f"Urban: {label} from {check.start.isoformat()} "
        f"to {(check.start + PHASE).isoformat()} (minimum rise {check.rise_db:g} dB)"
    )


def _print_batch_dry_run(config: BatchConfig) -> None:
    port_infos = list_serial_ports()

    typer.echo("Batch dry-run")
    if config.mode:
        typer.echo(f"- mode: {config.mode}")
    typer.echo(f"- duration: {config.duration_input} ({config.duration_seconds}s)")
    typer.echo(f"- baud: {config.baud}")
    typer.echo(f"- output_dir: {config.output_dir}")
    typer.echo(f"- wait_port: {'yes' if config.wait_port else 'no'}")
    if config.wait_port:
        typer.echo(
            f"- wait_port_timeout: {config.wait_port_timeout_input} "
            f"({config.wait_port_timeout_seconds}s)"
            if config.wait_port_timeout_seconds is not None
            else "- wait_port_timeout: infinite"
        )
    typer.echo(f"- default_config: {_format_optional_path(config.device_config)}")
    typer.echo("Devices:")
    for device in config.devices:
        port_exists = "yes" if device.port.exists() else "no"
        typer.echo(f"  - {device.slot}")
        typer.echo(f"    model: {device.model or '<unspecified>'}")
        typer.echo(f"    port: {device.port}")
        typer.echo(f"    port_exists: {port_exists}")
        typer.echo(f"    config: {_format_optional_path(device.effective_config)}")
        if config.mode:
            check = load_tester_config(device.effective_config).map_check
            selection = f"{check.route} {check.mode}" if check else "disabled"
            typer.echo(f"    Map check: {selection}")
        identity = detect_device_identity(
            device.port,
            port_infos=port_infos,
            require_usb_serial=device.expected_mac is not None,
        )
        typer.echo(f"    identity: {_format_batch_identity(identity)}")
        if device.expected_mac is not None:
            actual = normalize_device_id(identity.usb_serial)
            mapping = "UNVERIFIED (USB MAC unavailable)"
            if actual is not None:
                mapping = (
                    "USB verified"
                    if actual == parse_mac(device.expected_mac)
                    else f"MISMATCH (observed USB MAC {actual})"
                )
            typer.echo(f"    expected_mac: {device.expected_mac}")
            typer.echo(f"    mapping: {mapping}")


def _explicit_batch_config(
    *,
    ports: list[Path] | None,
    duration: str | None,
    baud: int,
    output_dir: Path,
    device_config: Path | None,
    wait_port: bool,
    wait_port_timeout: str | None,
) -> BatchConfig:
    if not ports:
        raise typer.BadParameter(
            "Specify --config or at least one --port.",
            param_hint="--port",
        )
    if duration is None:
        raise typer.BadParameter(
            "Specify --duration when using explicit --port mode.",
            param_hint="--duration",
        )
    if device_config is None:
        raise typer.BadParameter(
            "Specify --device-config when using explicit --port mode.",
            param_hint="--device-config",
        )

    try:
        duration_seconds = parse_duration_seconds(duration)
    except DurationParseError as exc:
        raise typer.BadParameter(str(exc), param_hint="--duration") from exc
    wait_port_timeout_input = wait_port_timeout or "2m"
    try:
        wait_port_timeout_seconds = parse_wait_port_timeout(wait_port_timeout_input)
    except DurationParseError as exc:
        raise typer.BadParameter(str(exc), param_hint="--wait-port-timeout") from exc

    config = BatchConfig(
        duration_input=duration,
        duration_seconds=duration_seconds,
        baud=baud,
        output_dir=output_dir,
        device_config=device_config,
        wait_port=wait_port,
        wait_port_timeout_input=wait_port_timeout_input,
        wait_port_timeout_seconds=wait_port_timeout_seconds,
        devices=tuple(
            BatchDeviceConfig(
                slot=f"device-{index:02d}",
                port=port,
                effective_config=device_config,
            )
            for index, port in enumerate(ports, start=1)
        ),
    )
    try:
        validate_batch_config(config)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc), param_hint="--device-config") from exc
    return config


def _load_batch_cli_config(
    *,
    mode: str | None,
    config: Path | None,
    ports: list[Path] | None,
    duration: str | None,
    baud: int,
    output_dir: Path,
    device_config: Path | None,
    wait_port: bool,
    wait_port_timeout: str | None,
) -> BatchConfig:
    if config is not None:
        if ports or duration is not None or device_config is not None:
            raise typer.BadParameter(
                "Use either --config or explicit --port mode, not both.",
                param_hint="--config",
            )
        try:
            batch_config = load_batch_config(config, mode=mode)
        except ConfigError as exc:
            raise typer.BadParameter(str(exc), param_hint="--config") from exc
        if wait_port_timeout is not None:
            try:
                wait_port_timeout_seconds = parse_wait_port_timeout(wait_port_timeout)
            except DurationParseError as exc:
                raise typer.BadParameter(
                    str(exc),
                    param_hint="--wait-port-timeout",
                ) from exc
            batch_config = replace(
                batch_config,
                wait_port_timeout_input=wait_port_timeout,
                wait_port_timeout_seconds=wait_port_timeout_seconds,
            )
        if wait_port:
            batch_config = replace(batch_config, wait_port=True)
        return batch_config

    if mode is not None:
        raise typer.BadParameter(
            "Acceptance needs --config with per-slot model and expected_mac",
            param_hint="--mode",
        )
    return _explicit_batch_config(
        ports=ports,
        duration=duration,
        baud=baud,
        output_dir=output_dir,
        device_config=device_config,
        wait_port=wait_port,
        wait_port_timeout=wait_port_timeout,
    )


def _batch_worker_command(
    config: BatchConfig,
    device_artifacts: BatchDeviceArtifacts,
) -> list[str]:
    device = device_artifacts.device
    command = [
        sys.executable,
        "-u",
        "-m",
        "altruist_tester.cli",
        "run",
        "--port",
        str(device.port),
        "--duration",
        config.duration_input,
        "--baud",
        str(config.baud),
        "--output-dir",
        str(device_artifacts.output_dir),
    ]
    if config.mode:
        command.extend(["--mode", config.mode])
    if config.sound and device.model == "urban":
        command.extend(
            [
                "--sound-start",
                config.sound.start.isoformat(),
                "--sound-rise-db",
                str(config.sound.rise_db),
            ]
        )
    if device.effective_config is not None:
        command.extend(["--config", str(device.effective_config)])
    command.extend(
        ["--status-file", str(device_artifacts.output_dir / "worker.progress.json")]
    )
    if device.expected_mac is not None:
        command.extend(["--expected-mac", device.expected_mac])
    if device.model is not None:
        command.extend(["--device-model", device.model])
    if config.wait_port:
        command.extend(
            [
                "--wait-port",
                "--wait-port-timeout",
                config.wait_port_timeout_input,
            ]
        )
    for sensor in device.expected_sensors:
        command.extend(["--expect-sensor", sensor])
    for metric in device.expected_metrics:
        command.extend(["--expect-metric", metric])
    return command


def _start_batch_worker(
    config: BatchConfig,
    device_artifacts: BatchDeviceArtifacts,
) -> BatchWorkerProcess:
    stdout_log = device_artifacts.output_dir / "worker.stdout.log"
    stderr_log = device_artifacts.output_dir / "worker.stderr.log"
    command = _batch_worker_command(config, device_artifacts)

    with stdout_log.open("w", encoding="utf-8") as stdout:
        with stderr_log.open("w", encoding="utf-8") as stderr:
            process = subprocess.Popen(
                command,
                stdout=stdout,
                stderr=stderr,
                text=True,
            )

    return BatchWorkerProcess(
        slot=device_artifacts.slot,
        command=command,
        output_dir=device_artifacts.output_dir,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        process=process,
    )


def _batch_worker_failure_kind(returncode: int | None) -> str | None:
    if returncode == 0:
        return None
    if returncode == 1:
        return "health_check_failed"
    if returncode == 2:
        return "infrastructure_or_config_failed"
    if returncode is None:
        return "worker_start_failed"
    return "worker_failed"


def _batch_worker_error(worker: BatchWorkerProcess) -> str | None:
    try:
        snapshot = read_worker_status(worker.output_dir / "worker.progress.json")
        if snapshot and snapshot["state"] == "ERROR" and snapshot.get("message"):
            return terminal_text(str(snapshot["message"]))
    except (OSError, ValueError):
        pass  # A broken status must not hide the worker's stderr diagnostic.
    try:
        with worker.stderr_log.open("rb") as error_log:
            error_log.seek(0, 2)
            error_log.seek(max(0, error_log.tell() - 4096))
            return (
                terminal_text(
                    error_log.read().decode("utf-8", errors="replace").strip()
                )
                or None
            )
    except OSError as exc:
        return f"Could not read worker stderr: {exc}"


def _batch_worker_result(
    worker: BatchWorkerProcess,
    returncode: int,
) -> dict[str, object]:
    failure_kind = _batch_worker_failure_kind(returncode)
    return {
        "error": _batch_worker_error(worker) if returncode else None,
        "slot": worker.slot,
        "status": "completed" if returncode == 0 else "failed",
        "failure_kind": failure_kind,
        "returncode": returncode,
        "command": list(worker.command),
        "output_dir": str(worker.output_dir),
        "stdout_log": str(worker.stdout_log),
        "stderr_log": str(worker.stderr_log),
    }


def _batch_worker_start_failure_result(
    failure: BatchWorkerStartFailure,
) -> dict[str, object]:
    return {
        "slot": failure.slot,
        "status": "failed",
        "failure_kind": _batch_worker_failure_kind(None),
        "returncode": None,
        "command": list(failure.command),
        "output_dir": str(failure.output_dir),
        "stdout_log": str(failure.stdout_log),
        "stderr_log": str(failure.stderr_log),
        "error": failure.error,
    }


def _handle_batch_signal(signum, frame) -> None:
    raise BatchInterrupted(f"Received signal {signum}")


def _find_device_summary(output_dir: Path) -> Path | None:
    candidates = sorted(
        (
            child / "summary.json"
            for child in output_dir.iterdir()
            if child.is_dir() and (child / "summary.json").is_file()
        ),
        key=lambda path: path.parent.name,
    )
    if not candidates:
        return None
    return candidates[-1]


def _device_identity_from_summary(summary: dict[str, object]) -> object:
    identity = summary.get("device_identity")
    if isinstance(identity, dict):
        return identity
    return None


def _findings_count(summary: dict[str, object]) -> int | None:
    findings = summary.get("findings")
    if isinstance(findings, list):
        return len(findings)
    return None


def _finding_messages(
    summary: dict[str, object],
    *,
    limit: int | None = None,
) -> list[str]:
    findings = summary.get("findings")
    if not isinstance(findings, list):
        return []

    messages = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        message = finding.get("message")
        code = finding.get("code")
        severity = finding.get("severity")
        if isinstance(message, str) and message:
            if isinstance(code, str) and code:
                messages.append(f"{code}: {message}")
            elif isinstance(severity, str) and severity:
                messages.append(f"{severity}: {message}")
            else:
                messages.append(message)
        elif isinstance(code, str) and code:
            messages.append(code)
        if limit is not None and len(messages) >= limit:
            break
    return messages


def _collect_device_result(
    device_artifacts: BatchDeviceArtifacts,
    worker_result: dict[str, object],
) -> dict[str, object]:
    summary_path = _find_device_summary(device_artifacts.output_dir)
    summary: dict[str, object] = {}
    summary_error = None
    if summary_path is None:
        summary_error = "summary.json not found"
    else:
        try:
            summary = load_summary(summary_path)
            if worker_result.get("returncode") == 0 and (
                summary.get("status"),
                summary.get("verdict"),
            ) not in (
                ("completed", "PASS_CANDIDATE"),
                ("completed", "WARN"),
                ("failed", "FAIL"),
            ):
                summary_error = "Incomplete worker summary: check status and verdict"
        except (OSError, ValueError) as exc:
            summary_error = f"Could not read summary.json: {exc}"
            summary_path = None

    device = device_artifacts.device
    observations = summary.get("sensor_observations")
    rules = summary.get("rules")
    failed_checks = []
    if isinstance(rules, dict):
        raw_failed_checks = rules.get("failed_checks")
        if isinstance(raw_failed_checks, list):
            failed_checks = raw_failed_checks

    return {
        "slot": device.slot,
        "model": device.model,
        "port": str(device.port),
        "config": str(device.effective_config) if device.effective_config else None,
        **(
            {"expected_mac": parse_mac(device.expected_mac)}
            if device.expected_mac
            else {}
        ),
        "worker_status": worker_result.get("status"),
        "worker_returncode": worker_result.get("returncode"),
        "failure_kind": worker_result.get("failure_kind"),
        "worker_error": (
            summary.get("message")
            if worker_result.get("returncode") not in (0, 1, None)
            and summary.get("status") == "failed"
            and summary.get("message")
            else worker_result.get("error")
        ),
        "summary_json": str(summary_path) if summary_path is not None else None,
        "report_txt": (
            str(summary_path.parent / "report.txt")
            if summary_path is not None
            else None
        ),
        "run_dir": summary.get("run_dir"),
        "status": "failed" if summary_error else summary.get("status"),
        "verdict": summary.get("verdict"),
        **({"acceptance": summary["acceptance"]} if "acceptance" in summary else {}),
        "device_identity": _device_identity_from_summary(summary),
        "findings_count": _findings_count(summary),
        "finding_messages": _finding_messages(summary),
        "failed_checks": failed_checks,
        "upload_health": summary.get("upload_health"),
        "map_sends": summary.get("map_sends"),
        "firmware_commit": build_commit(summary),
        "subsystem_health": summary.get("subsystem_health"),
        "sd_diagnostics": summary.get("sd_diagnostics"),
        "observed_errors": summary.get("observed_errors"),
        "uart_issues": observations.get("issues")
        if isinstance(observations, dict)
        else None,
        "sensor_presence": summary.get("sensor_presence"),
        "measurement_coverage": summary.get("measurement_coverage"),
        "capture_elapsed_seconds": summary.get("capture_elapsed_seconds"),
        "startup": summary.get("startup"),
        "gas_probe": observations.get("gas_probe")
        if isinstance(observations, dict)
        else None,
        "snapshot_counts": (
            observations.get("snapshot_counts")
            if isinstance(observations, dict)
            else None
        ),
        **({"summary_error": summary_error} if summary_error else {}),
    }


def _collect_device_results(
    artifacts_devices: tuple[BatchDeviceArtifacts, ...],
    worker_results: tuple[dict[str, object], ...],
) -> tuple[dict[str, object], ...]:
    by_slot = {device.slot: device for device in artifacts_devices}
    return tuple(
        _collect_device_result(by_slot[str(result["slot"])], result)
        for result in worker_results
        if result.get("slot") in by_slot
    )


def _device_identity_value(device_result: dict[str, object], field: str) -> object:
    identity = device_result.get("device_identity")
    if isinstance(identity, dict):
        return identity.get(field)
    return None


def _batch_device_entry(device_result: dict[str, object]) -> dict[str, object]:
    channels = (device_result.get("upload_health") or {}).get("channels", {})
    datalog = channels.get("datalog") or {}
    return {
        "slot": device_result.get("slot"),
        **(
            {"previous_batch": device_result["previous_batch"]}
            if device_result.get("previous_batch")
            else {}
        ),
        "model": device_result.get("model"),
        "port": device_result.get("port"),
        "config": device_result.get("config"),
        **(
            {"expected_mac": device_result["expected_mac"]}
            if "expected_mac" in device_result
            else {}
        ),
        "device_id": _device_identity_value(device_result, "device_id"),
        "mac": _device_identity_value(device_result, "mac"),
        "usb_serial": _device_identity_value(device_result, "usb_serial"),
        "by_id": _device_identity_value(device_result, "by_id"),
        "by_path": _device_identity_value(device_result, "by_path"),
        "identity_conflicts": _device_identity_value(device_result, "conflicts") or [],
        "run_dir": device_result.get("run_dir"),
        "report_txt": device_result.get("report_txt"),
        "status": device_result.get("status"),
        "verdict": device_result.get("verdict"),
        **(
            {"acceptance": device_result["acceptance"]}
            if "acceptance" in device_result
            else {}
        ),
        "findings_count": device_result.get("findings_count"),
        "finding_messages": device_result.get("finding_messages"),
        "failed_checks": device_result.get("failed_checks"),
        "snapshot_counts": device_result.get("snapshot_counts"),
        "measurement_coverage": device_result.get("measurement_coverage"),
        "capture_elapsed_seconds": device_result.get("capture_elapsed_seconds"),
        "startup": device_result.get("startup"),
        "map_sends": device_result.get("map_sends"),
        "map_check": (device_result.get("upload_health") or {}).get("map_check"),
        "firmware_commit": device_result.get("firmware_commit"),
        "datalog": {
            k: datalog[k]
            for k in ("attempts", "successes", "failures", "rpc_codes")
            if k in datalog
        },
        "gas_probe": device_result.get("gas_probe"),
        "sd_diagnostics": device_result.get("sd_diagnostics"),
        "observed_errors": device_result.get("observed_errors"),
        "uart_issues": device_result.get("uart_issues"),
        "failure_kind": device_result.get("failure_kind"),
        "summary_error": device_result.get("summary_error"),
        "worker_returncode": device_result.get("worker_returncode"),
        "worker_error": device_result.get("worker_error"),
    }


def _is_failed_device(device_result: dict[str, object]) -> bool:
    if device_result.get("worker_returncode") not in (0, None):
        return True
    if device_result.get("failure_kind") == "worker_start_failed":
        return True
    if device_result.get("summary_error") is not None:
        return True
    if device_result.get("status") == "failed":
        return True
    return device_result.get("verdict") == "FAIL"


def _is_warned_device(device_result: dict[str, object]) -> bool:
    return device_result.get("verdict") == "WARN" and not _is_failed_device(
        device_result
    )


def _is_passed_device(device_result: dict[str, object]) -> bool:
    return (
        not _is_failed_device(device_result)
        and device_result.get("verdict") == "PASS_CANDIDATE"
    )


def _batch_aggregate(
    device_results: tuple[dict[str, object], ...],
) -> dict[str, object]:
    devices = [_batch_device_entry(device_result) for device_result in device_results]
    devices_failed = sum(
        1 for device_result in device_results if _is_failed_device(device_result)
    )
    devices_warned = sum(
        1 for device_result in device_results if _is_warned_device(device_result)
    )
    devices_passed = sum(
        1 for device_result in device_results if _is_passed_device(device_result)
    )
    verdict = "PASS_CANDIDATE"
    if devices_failed:
        verdict = "FAIL"
    elif devices_warned:
        verdict = "WARN"

    return {
        "verdict": verdict,
        "devices_total": len(device_results),
        "devices_passed": devices_passed,
        "devices_warned": devices_warned,
        "devices_failed": devices_failed,
        "devices": devices,
    }


def _batch_progress_line(
    *,
    elapsed_seconds: float,
    duration_seconds: int,
    running_count: int,
    completed_count: int,
    failed_count: int,
    batch_dir: Path,
) -> str:
    return (
        f"Batch elapsed={_format_elapsed(elapsed_seconds)} "
        f"| capture per slot={_format_elapsed(duration_seconds)} "
        f"| running={running_count} "
        f"completed={completed_count} "
        f"failed={failed_count} "
        f"| dir={batch_dir}"
    )


def _batch_slot_states(
    slots: tuple[str, ...],
    running_slots: set[str],
    worker_results: list[dict[str, object]],
) -> str:
    results_by_slot = {
        str(result["slot"]): result for result in worker_results if "slot" in result
    }
    states = []
    for slot in slots:
        if slot in running_slots:
            states.append(f"{slot}=running")
            continue
        result = results_by_slot.get(slot)
        if result is None:
            states.append(f"{slot}=pending")
        elif result.get("status") == "completed":
            states.append(f"{slot}=completed")
        else:
            failure_kind = result.get("failure_kind") or "failed"
            states.append(f"{slot}=failed({failure_kind})")
    return "Slots: " + " ".join(states)


def _emit_batch_progress(
    *,
    started_monotonic: float,
    now_monotonic: float,
    duration_seconds: int,
    batch_dir: Path,
    slots: tuple[str, ...],
    running_slots: set[str],
    worker_results: list[dict[str, object]],
) -> None:
    completed_count = sum(
        1 for result in worker_results if result["status"] == "completed"
    )
    failed_count = sum(1 for result in worker_results if result["status"] == "failed")
    typer.echo(
        _batch_progress_line(
            elapsed_seconds=now_monotonic - started_monotonic,
            duration_seconds=duration_seconds,
            running_count=len(running_slots),
            completed_count=completed_count,
            failed_count=failed_count,
            batch_dir=batch_dir,
        )
    )
    typer.echo(_batch_slot_states(slots, running_slots, worker_results))


def _interrupted_worker_result(
    worker: BatchWorkerProcess,
    *,
    returncode: int | None,
) -> dict[str, object]:
    return {
        "slot": worker.slot,
        "status": "interrupted",
        "failure_kind": "interrupted",
        "returncode": returncode,
        "command": list(worker.command),
        "output_dir": str(worker.output_dir),
        "stdout_log": str(worker.stdout_log),
        "stderr_log": str(worker.stderr_log),
    }


def _terminate_batch_workers(
    workers: list[BatchWorkerProcess],
    worker_results: list[dict[str, object]],
) -> None:
    finished_slots = {result["slot"] for result in worker_results}
    running_workers = []
    for worker in workers:
        if worker.slot in finished_slots:
            continue
        returncode = worker.process.poll()
        if returncode is None:
            running_workers.append(worker)
        else:
            worker_results.append(_batch_worker_result(worker, returncode))
    if not running_workers:
        return

    typer.echo("Stopping running batch workers...", err=True)
    for worker in running_workers:
        worker.process.terminate()

    deadline = time.monotonic() + BATCH_TERMINATE_GRACE_SECONDS
    while time.monotonic() < deadline:
        if all(worker.process.poll() is not None for worker in running_workers):
            break
        time.sleep(0.1)

    for worker in running_workers:
        if worker.process.poll() is None:
            worker.process.kill()

    deadline = time.monotonic() + BATCH_TERMINATE_GRACE_SECONDS
    for worker in running_workers:
        returncode = worker.process.poll()
        if returncode is None:
            try:
                returncode = worker.process.wait(
                    timeout=max(0.0, deadline - time.monotonic())
                )
            except subprocess.TimeoutExpired:
                pass
        worker_results.append(_interrupted_worker_result(worker, returncode=returncode))


def _print_worker_status(
    worker: BatchWorkerProcess,
    *,
    last_status: dict[str, tuple[object, ...]] | None = None,
    force: bool = True,
    emit: Callable[[str], None] = typer.echo,
) -> BatchSlotStatus | None:
    try:
        snapshot = read_worker_status(worker.output_dir / "worker.progress.json")
    except (OSError, ValueError) as exc:
        row = BatchSlotStatus(worker.slot, "STATUS_ERROR", {"message": str(exc)})
        emit(row.line())
        return row
    signature = (
        ("STATUS_PENDING",)
        if snapshot is None
        else (
            snapshot["state"],
            bool(snapshot.get("bytes_read")),
            bool(
                snapshot.get("structured_events_count")
                or snapshot.get("sensor_samples_count")
            ),
            snapshot.get("wifi_state"),
        )
    )
    if last_status is not None:
        if not force and last_status.get(worker.slot) == signature:
            return
        last_status[worker.slot] = signature
    if snapshot is None:
        row = BatchSlotStatus(
            worker.slot, "STATUS_PENDING", {"message": "(no worker snapshot)"}
        )
        emit(row.line())
        return row
    state = snapshot["state"]
    age = max(0.0, time.monotonic() - snapshot["updated_monotonic"])
    fields: dict[str, str] = {}
    if state == "WAIT_PORT":
        elapsed = snapshot["wait_elapsed_seconds"] + age
        timeout = snapshot["wait_timeout_seconds"]
        fields["wait"] = _format_elapsed(elapsed)
        if timeout is None:
            fields["wait_limit"] = "unlimited"
        else:
            fields["remaining"] = _format_elapsed(max(0, timeout - elapsed))
    elif state == "CAPTURE":
        elapsed = snapshot["elapsed_seconds"] + age
        duration = snapshot["duration_seconds"]
        percent = min(100.0, 100.0 * elapsed / duration)
        telemetry = (
            "seen"
            if snapshot["structured_events_count"] or snapshot["sensor_samples_count"]
            else "unseen"
        )
        wifi = snapshot.get("wifi_state") or "unknown"
        wifi_observed_at = snapshot.get("wifi_observed_elapsed_seconds")
        fields.update(
            open="yes",
            capture=f"{_format_elapsed(elapsed)}/{_format_elapsed(duration)}",
            progress=f"{percent:.1f}%",
            bytes=str(snapshot["bytes_read"]),
            first_bytes="yes" if snapshot["bytes_read"] else "no",
            quiet=_format_elapsed(snapshot["current_silence_seconds"] + age),
            telemetry=telemetry,
            health=str(snapshot["dev_metrics_count"]),
            samples=str(snapshot["sensor_samples_count"]),
            wifi=wifi,
        )
        if wifi_observed_at is not None:
            fields["wifi_age"] = _format_elapsed(elapsed - wifi_observed_at)
    else:
        message = str(snapshot.get("message", ""))
        fields["message"] = (
            compact_worker_error(message) if state == "ERROR" else message
        )
    fields["status_age"] = _format_elapsed(age)
    row = BatchSlotStatus(worker.slot, str(state), fields)
    emit(row.line())
    return row


def _wait_for_batch_workers(
    workers: list[BatchWorkerProcess],
    worker_results: list[dict[str, object]],
    *,
    duration_seconds: int,
    batch_dir: Path,
    slots: tuple[str, ...],
) -> None:
    with BatchTerminal() as terminal:
        _monitor_batch_workers(
            workers,
            worker_results,
            duration_seconds=duration_seconds,
            batch_dir=batch_dir,
            slots=slots,
            terminal=terminal,
        )


def _monitor_batch_workers(
    workers: list[BatchWorkerProcess],
    worker_results: list[dict[str, object]],
    *,
    duration_seconds: int,
    batch_dir: Path,
    slots: tuple[str, ...],
    terminal: BatchTerminal,
) -> None:
    running = {worker.slot: worker for worker in workers}
    started_monotonic = time.monotonic()
    next_progress_monotonic = started_monotonic
    last_worker_status: dict[str, tuple[object, ...]] = {}
    slot_rows: dict[str, BatchSlotStatus] = {}
    finished_display_slots: set[str] = set()

    while True:
        now_monotonic = time.monotonic()
        force_status = now_monotonic >= next_progress_monotonic
        if force_status and not terminal.enabled:
            _emit_batch_progress(
                started_monotonic=started_monotonic,
                now_monotonic=now_monotonic,
                duration_seconds=duration_seconds,
                batch_dir=batch_dir,
                slots=slots,
                running_slots=set(running),
                worker_results=worker_results,
            )
            next_progress_monotonic = now_monotonic + BATCH_PROGRESS_INTERVAL_SECONDS

        for worker in tuple(running.values()):
            row = _print_worker_status(
                worker,
                last_status=last_worker_status,
                force=force_status or terminal.enabled,
                emit=(lambda line: None) if terminal.enabled else typer.echo,
            )
            if row is not None:
                slot_rows[worker.slot] = row
            returncode = worker.process.poll()
            if returncode is None:
                continue
            result = _batch_worker_result(worker, returncode)
            worker_results.append(result)
            del running[worker.slot]
            if not terminal.enabled:
                typer.echo(f"{worker.slot} finished with exit code {returncode}.")
                _print_worker_status(
                    worker, last_status=last_worker_status, force=False
                )
                if result.get("error"):
                    typer.echo(f"{worker.slot} worker error: {result['error']}")

        if terminal.enabled:
            for result in worker_results:
                slot = str(result["slot"])
                # Preserve the last snapshot after the process has exited.
                if slot not in finished_display_slots:
                    finished_display_slots.add(slot)
                    previous = slot_rows.get(slot)
                    fields = dict(previous.fields) if previous else {}
                    fields["exit"] = str(result.get("returncode"))
                    fields["status_age"] = "—"
                    if result.get("error"):
                        fields["message"] = compact_worker_error(str(result["error"]))
                    elif result.get("failure_kind"):
                        fields["message"] = str(result["failure_kind"])
                    slot_rows[slot] = BatchSlotStatus(
                        slot, str(result["status"]).upper(), fields
                    )
            terminal.draw(
                _batch_progress_line(
                    elapsed_seconds=now_monotonic - started_monotonic,
                    duration_seconds=duration_seconds,
                    running_count=len(running),
                    completed_count=sum(
                        r["status"] == "completed" for r in worker_results
                    ),
                    failed_count=sum(r["status"] == "failed" for r in worker_results),
                    batch_dir=batch_dir,
                ),
                [
                    slot_rows.get(slot, BatchSlotStatus(slot, "PENDING", {}))
                    for slot in slots
                ],
            )
        if not running:
            break
        time.sleep(min(1.0, BATCH_PROGRESS_INTERVAL_SECONDS))

    if not terminal.enabled:
        _emit_batch_progress(
            started_monotonic=started_monotonic,
            now_monotonic=time.monotonic(),
            duration_seconds=duration_seconds,
            batch_dir=batch_dir,
            slots=slots,
            running_slots=set(),
            worker_results=worker_results,
        )


def _valid_slot_decision(choice: object, mode: str) -> bool:
    return (
        isinstance(choice, dict)
        and choice.get("mode") == mode
        and choice.get("decision") in ("PASS", "RETEST", "HOLD", "FAIL")
        and choice.get("shipment_authorized") is False
        and all(
            isinstance(choice.get(k), str) and choice[k] for k in ("reason", "action")
        )
    )


def _write_final_batch_artifacts(
    artifacts: BatchArtifacts,
    *,
    status: str,
    message: str,
    worker_results: list[dict[str, object]],
) -> dict[str, object]:
    finished_at = utc_now()
    worker_results_tuple = tuple(worker_results)
    mode = artifacts.config.mode
    if mode and status == "interrupted":
        started = {r["slot"] for r in worker_results_tuple}
        worker_results_tuple += tuple(
            {"slot": d.slot, "status": "interrupted", "error": "Not started"}
            for d in artifacts.devices
            if d.slot not in started
        )
    device_results = _collect_device_results(artifacts.devices, worker_results_tuple)
    if mode:
        slots = {d.slot: d for d in artifacts.config.devices}
        for device in device_results:
            choice = device.get("acceptance")
            sound = artifacts.config.sound if device["model"] == "urban" else None
            response = (device.get("measurement_coverage") or {}).get("sound") or {}
            if not _valid_slot_decision(choice, mode) or (
                choice["decision"] == "PASS"
                and (
                    not _is_passed_device(device)
                    or device["worker_returncode"] != 0
                    or device["status"] != "completed"
                    or device["firmware_commit"] == "unknown"
                    or (
                        sound
                        and (
                            response.get("status") != "observed"
                            or not sound.schedule().items() <= response.items()
                        )
                    )
                    or _device_identity_value(device, "conflicts")
                    or _device_identity_value(device, "device_id")
                    != device["expected_mac"]
                )
            ):
                if device["worker_returncode"] == 0 and not device.get("summary_error"):
                    device["summary_error"] = (
                        "Missing or inconsistent acceptance decision"
                    )
                    device["status"] = "failed"
                if _device_identity_value(device, "conflicts"):
                    device["acceptance"] = decision(
                        mode, "HOLD", "IDENTITY_CONFLICT", "Check slot, MAC and model"
                    )
                else:
                    device["acceptance"] = decision(
                        mode,
                        "RETEST",
                        "INCOMPLETE_WORKER",
                        "Check worker and repeat this slot",
                    )
            slot = slots[device["slot"]]
            if slot.previous_batch:
                device["previous_batch"] = str(slot.previous_batch)
            if mode == "production" and slot.previous_device:
                device["acceptance"] = production_repeat(
                    slot.previous_device,
                    device,
                    artifacts.config.duration_seconds,
                )
    aggregate = _batch_aggregate(device_results)
    if mode:
        aggregate["acceptance_counts"] = dict(
            Counter(d["acceptance"]["decision"] for d in device_results)
        )
    if status != "interrupted" and aggregate["verdict"] == "FAIL":
        status = "failed"
    artifacts.write_summary(
        status,
        message=message,
        finished_at=finished_at,
        worker_results=worker_results_tuple,
        device_results=device_results,
        aggregate=aggregate,
    )
    artifacts.write_report(
        status,
        message=message,
        finished_at=finished_at,
        worker_results=worker_results_tuple,
        device_results=device_results,
        aggregate=aggregate,
    )
    return aggregate


def _print_batch_result(
    aggregate: dict[str, object], batch_dir: Path, *, slots: tuple[str, ...]
) -> None:
    """Print verdicts from final artifacts, without replaying live snapshots."""
    positions = {slot: index for index, slot in enumerate(slots)}
    devices = sorted(
        aggregate["devices"],
        key=lambda device: positions.get(device["slot"], len(slots)),
    )
    rows = []
    for device in devices:
        failure = device.get("failure_kind")
        verdict = str(device.get("verdict") or "UNKNOWN")
        if failure == "interrupted":
            verdict = "INTERRUPTED"
        elif failure in {
            "worker_start_failed",
            "infrastructure_or_config_failed",
            "worker_failed",
        } or device.get("summary_error"):
            verdict = "ERROR"
        elif device.get("worker_returncode") == 1:
            verdict = "FAIL"
        messages = device.get("finding_messages") or []
        reason = (
            device.get("worker_error") if verdict == "ERROR" else None
        ) or device.get("summary_error")
        if not reason:
            reason = ", ".join(message.split(":", 1)[0] for message in messages[:2])
            if len(messages) > 2:
                reason += f" (+{len(messages) - 2})"
        if not reason:
            reason = ", ".join(device.get("failed_checks") or [])
        if not reason and device.get("findings_count"):
            reason = f"{device['findings_count']} finding(s)"
        action = ""
        if choice := device.get("acceptance"):
            reason = f"technical={verdict}"
            verdict = choice["decision"]
            action = terminal_text(f"[{choice['reason']}] {choice['action']}")
            if observed := observed_errors_line(device):
                action += ". " + terminal_text(observed)
        rows.append(
            (
                terminal_text(str(device["slot"])),
                verdict,
                str(device["worker_returncode"])
                if device.get("worker_returncode") is not None
                else "-",
                terminal_text(compact_worker_error(str(reason or "-"))),
                action,
            )
        )
    slot_width = max(4, min(32, max((len(row[0]) for row in rows), default=4)))
    counts = aggregate.get("acceptance_counts")
    heading = "DECISION" if counts else "RESULT"
    result_width = max(len(heading), max((len(row[1]) for row in rows), default=0))
    width = shutil.get_terminal_size(fallback=(120, 24)).columns
    reason_width = max(12, width - slot_width - result_width - 12)
    color = (
        sys.stdout.isatty()
        and os.environ.get("TERM") != "dumb"
        and "NO_COLOR" not in os.environ
    )
    if counts:
        typer.echo("Acceptance: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
        if warning := capture_warning(devices):
            typer.echo(terminal_text(warning))
    typer.echo(
        ("Technical runs: " if counts else "Results: ")
        + f"{aggregate['devices_passed']} pass, "
        f"{aggregate['devices_warned']} warn, {aggregate['devices_failed']} fail"
    )
    typer.echo(f"{'SLOT':<{slot_width}}  {heading:<{result_width}}  EXIT  DETAILS")
    for slot, result, code, reason, action in rows:
        shade = (
            typer.colors.GREEN
            if result in {"PASS_CANDIDATE", "PASS"}
            else typer.colors.YELLOW
            if result in {"WARN", "INTERRUPTED", "UNKNOWN", "RETEST", "HOLD"}
            else typer.colors.RED
        )
        label = (
            typer.style(f"{result:<{result_width}}", fg=shade, bold=True)
            if color
            else f"{result:<{result_width}}"
        )
        if not action:
            slot = slot[:slot_width]
            reason = textwrap.shorten(reason, width=reason_width, placeholder="...")
        typer.echo(f"{slot:<{slot_width}}  {label}  {code:>4}  {reason}", color=color)
        if action:
            typer.echo(
                textwrap.fill(
                    action,
                    width=max(12, width),
                    initial_indent="  ",
                    subsequent_indent="  ",
                )
            )
    typer.echo(f"Report: {batch_dir / 'batch_report.txt'}")
    typer.echo(f"Artifacts: {batch_dir}")


def _run_batch(config: BatchConfig) -> int:
    artifacts = create_batch_artifacts(config.output_dir, config=config)
    typer.echo(
        f"Started batch {artifacts.batch_id} with {len(artifacts.devices)} devices."
    )
    previous_sigterm_handler = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _handle_batch_signal)

    workers = []
    worker_results = []
    try:
        for device_artifacts in artifacts.devices:
            try:
                worker = _start_batch_worker(config, device_artifacts)
            except OSError as exc:
                stdout_log = device_artifacts.output_dir / "worker.stdout.log"
                stderr_log = device_artifacts.output_dir / "worker.stderr.log"
                command = _batch_worker_command(config, device_artifacts)
                stdout_log.touch()
                stderr_log.write_text(
                    f"Could not start worker: {exc}\n",
                    encoding="utf-8",
                )
                failure = BatchWorkerStartFailure(
                    slot=device_artifacts.slot,
                    command=command,
                    output_dir=device_artifacts.output_dir,
                    stdout_log=stdout_log,
                    stderr_log=stderr_log,
                    error=str(exc),
                )
                worker_results.append(_batch_worker_start_failure_result(failure))
                typer.echo(f"{device_artifacts.slot} could not start: {exc}")
                continue
            else:
                workers.append(worker)
                typer.echo(f"Started {worker.slot}.")

        _wait_for_batch_workers(
            workers,
            worker_results,
            duration_seconds=config.duration_seconds,
            batch_dir=artifacts.batch_dir,
            slots=tuple(device.slot for device in artifacts.devices),
        )
    except (BatchInterrupted, KeyboardInterrupt):
        _terminate_batch_workers(workers, worker_results)
        completed_workers = sum(
            1 for result in worker_results if result["status"] == "completed"
        )
        message = (
            f"Batch interrupted: {completed_workers}/"
            f"{len(artifacts.devices)} workers completed before shutdown."
        )
        aggregate = _write_final_batch_artifacts(
            artifacts,
            status="interrupted",
            message=message,
            worker_results=worker_results,
        )
        typer.echo(message, err=True)
        _print_batch_result(
            aggregate,
            artifacts.batch_dir,
            slots=tuple(device.slot for device in artifacts.devices),
        )
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm_handler)

    failed_workers = [result for result in worker_results if result["returncode"] != 0]
    status = "failed" if failed_workers else "completed"
    message = (
        f"Batch completed: {len(worker_results) - len(failed_workers)}/"
        f"{len(worker_results)} workers succeeded."
    )
    aggregate = _write_final_batch_artifacts(
        artifacts,
        status=status,
        message=message,
        worker_results=worker_results,
    )

    typer.echo(message)
    _print_batch_result(
        aggregate,
        artifacts.batch_dir,
        slots=tuple(device.slot for device in artifacts.devices),
    )
    if any(
        device["worker_returncode"] not in (0, 1)
        or (device["worker_returncode"] == 0 and device["summary_error"])
        for device in aggregate["devices"]
    ):
        return 2
    return 1 if aggregate["verdict"] == "FAIL" else 0


def _format_elapsed(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _format_run_progress(progress: SerialLogProgress) -> str:
    elapsed = min(progress.elapsed_seconds, float(progress.duration_seconds))
    return (
        f"Progress {progress.percent:5.1f}% "
        f"({_format_elapsed(elapsed)}/{_format_elapsed(progress.duration_seconds)}) "
        f"| lines={progress.lines_read} "
        f"bytes={progress.bytes_read} "
        f"quiet={_format_elapsed(progress.current_silence_seconds)} "
        f"health={progress.dev_metrics_count} "
        f"samples={progress.sensor_samples_count} "
        f"alerts={progress.keyword_alerts_count}"
    )


def _make_progress_printer():
    interactive = sys.stderr.isatty()
    last_length = 0
    last_file_progress_elapsed: float | None = None

    def print_progress(progress: SerialLogProgress) -> None:
        nonlocal last_file_progress_elapsed, last_length
        message = _format_run_progress(progress)
        if interactive:
            padding = " " * max(0, last_length - len(message))
            typer.echo(f"\r{message}{padding}", err=True, nl=False)
            last_length = len(message)
            if progress.complete:
                typer.echo("", err=True)
            return

        should_print = (
            progress.complete
            or last_file_progress_elapsed is None
            or progress.elapsed_seconds - last_file_progress_elapsed
            >= RUN_PROGRESS_FILE_INTERVAL_SECONDS
        )
        if not should_print:
            return

        typer.echo(message, err=True)
        last_file_progress_elapsed = progress.elapsed_seconds

    return print_progress


def _resolve_run_port(port: Path | None, auto: bool) -> Path:
    if port is not None and auto:
        raise typer.BadParameter("Use either --port or --auto, not both.")
    if port is not None:
        return port
    if not auto:
        raise typer.BadParameter("Specify --port or --auto.")

    port_infos = list_serial_ports()
    if len(port_infos) == 1:
        return Path(port_infos[0].device)

    if not port_infos:
        typer.secho("No serial ports found. Connect a device or use --port.", err=True)
    else:
        typer.secho(
            "Multiple serial ports found. Choose one with --port:",
            err=True,
        )
        for port_info in port_infos:
            typer.echo(f"  {_format_port_info(port_info)}", err=True)
    raise typer.Exit(code=2)


class PortWaitTimeout(typer.Exit):
    def __init__(self, message: str):
        super().__init__(code=2)
        self.message = message


def _wait_for_explicit_port(
    port: Path,
    *,
    timeout_seconds: int | None,
    poll_interval_seconds: float = 0.25,
    status_file: Path | None = None,
) -> Path:
    if port.exists():
        return port
    limit = (
        "without a deadline"
        if timeout_seconds is None
        else f"up to {_format_elapsed(timeout_seconds)}"
    )
    typer.echo(f"Waiting {limit} for {port}...")
    started = time.monotonic()
    next_update = started
    while True:
        now = time.monotonic()
        elapsed = now - started
        if timeout_seconds is not None and elapsed >= timeout_seconds:
            break
        if now >= next_update:
            write_worker_status(
                status_file,
                "WAIT_PORT",
                wait_elapsed_seconds=elapsed,
                wait_timeout_seconds=timeout_seconds,
                port=str(port),
            )
            remaining = (
                "unlimited"
                if timeout_seconds is None
                else f"remaining={_format_elapsed(timeout_seconds - elapsed)}"
            )
            typer.echo(f"WAIT_PORT wait={_format_elapsed(elapsed)} {remaining}: {port}")
            next_update = now + BATCH_PROGRESS_INTERVAL_SECONDS
        time.sleep(poll_interval_seconds)
        if port.exists():
            typer.echo(f"Serial port appeared: {port}")
            return port
    message = (
        f"Serial port did not appear within {_format_elapsed(timeout_seconds)}: {port}"
    )
    write_worker_status(status_file, "ERROR", message=message)
    raise PortWaitTimeout(message)


def _wait_for_auto_port(
    *,
    timeout_seconds: int | None,
    poll_interval_seconds: float = 0.25,
    status_file: Path | None = None,
) -> Path:
    started = time.monotonic()
    next_update = started
    while True:
        port_infos = list_serial_ports()
        if len(port_infos) == 1:
            resolved_port = Path(port_infos[0].device)
            typer.echo(f"Serial port appeared: {resolved_port}")
            return resolved_port
        if len(port_infos) > 1:
            _resolve_run_port(None, auto=True)
        now = time.monotonic()
        elapsed = now - started
        if timeout_seconds is not None and elapsed >= timeout_seconds:
            break
        if now >= next_update:
            write_worker_status(
                status_file,
                "WAIT_PORT",
                wait_elapsed_seconds=elapsed,
                wait_timeout_seconds=timeout_seconds,
            )
            remaining = (
                "unlimited"
                if timeout_seconds is None
                else f"remaining={_format_elapsed(timeout_seconds - elapsed)}"
            )
            typer.echo(
                f"WAIT_PORT wait={_format_elapsed(elapsed)} "
                f"{remaining}: one serial port"
            )
            next_update = now + BATCH_PROGRESS_INTERVAL_SECONDS
        time.sleep(poll_interval_seconds)
    message = f"No serial ports found within {_format_elapsed(timeout_seconds)}."
    write_worker_status(status_file, "ERROR", message=message)
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(code=2)


def _resolve_or_wait_for_run_port(
    port: Path | None,
    auto: bool,
    *,
    wait_port: bool,
    wait_port_timeout_seconds: int | None,
    status_file: Path | None = None,
) -> Path:
    if not wait_port:
        return _resolve_run_port(port, auto)
    if port is not None and auto:
        raise typer.BadParameter("Use either --port or --auto, not both.")
    if port is not None:
        return _wait_for_explicit_port(
            port,
            timeout_seconds=wait_port_timeout_seconds,
            status_file=status_file,
        )
    if not auto:
        raise typer.BadParameter("Specify --port or --auto.")
    return _wait_for_auto_port(
        timeout_seconds=wait_port_timeout_seconds, status_file=status_file
    )


def _append_check_message(message: str, check_message: str) -> str:
    return f"{message} {check_message}."


def _rule_engine_config(
    tester_config: TesterConfig,
    *,
    mode: str | None,
    expected_sensors: tuple[str, ...],
    expected_metrics: tuple[str, ...],
    device_model: str | None,
    finished_at: datetime,
    duration_seconds: int,
) -> RuleEngineConfig:
    return RuleEngineConfig(
        mode=mode,
        expected_metrics=expected_metrics,
        expected_sensors=expected_sensors,
        device_model=device_model,
        sensor_ranges=tester_config.sensor_ranges,
        warn_on_unknown_ranges=tester_config.warn_on_unknown_ranges,
        unknown_non_negative_metrics=tester_config.unknown_non_negative_metrics,
        flatline_window_seconds=tester_config.flatline_window_seconds,
        flatline_fail_after_seconds=tester_config.flatline_fail_after_seconds,
        flatline_min_distinct_values=tester_config.flatline_min_distinct_values,
        silence_warn_after_seconds=tester_config.silence_warn_after_seconds,
        silence_fail_after_seconds=tester_config.silence_fail_after_seconds,
        connectivity_upload=tester_config.connectivity_upload,
        datalog_upload=tester_config.datalog_upload,
        map_check=tester_config.map_check,
        log_contract_startup_window_seconds=(
            tester_config.log_contract_startup_window_seconds
        ),
        reference_time=finished_at,
        duration_seconds=duration_seconds,
    )


def _report_messages(rule_result: RuleEngineResult) -> tuple[RuleReportMessage, ...]:
    reports = rule_result.reports
    return (
        reports.sensor_presence,
        reports.sensor_ranges,
        reports.sensor_flatlines,
        reports.sensor_cadence,
        reports.urban_pm,
        reports.runtime_counters,
        reports.serial_silence,
        reports.log_contract,
        reports.subsystem_health,
        reports.upload_health,
    )


def _append_failed_report_messages(
    message: str,
    reports: tuple[RuleReportMessage, ...],
) -> str:
    for report in reports:
        if report.status == "fail":
            message = _append_check_message(message, report.message)
    return message


def _emit_report_messages(reports: tuple[RuleReportMessage, ...]) -> None:
    for report in reports:
        if report.status == "warn":
            typer.secho(
                f"Warning: {report.message}",
                fg=typer.colors.YELLOW,
                err=True,
            )
        elif report.status == "fail":
            typer.secho(report.message, fg=typer.colors.RED, err=True)


def _normalize_device_model(value: str | None) -> str | None:
    if value is None:
        return None
    model = value.strip().lower()
    if model not in BATCH_DEVICE_MODELS:
        allowed = ", ".join(sorted(BATCH_DEVICE_MODELS))
        raise typer.BadParameter(
            f"Device model must be one of: {allowed}.",
            param_hint="--device-model",
        )
    return model


@app.command()
def ports() -> None:
    """List likely USB serial ports detected on the host."""

    _print_ports(list_serial_ports())


@app.command()
def history(
    mac: Annotated[
        str | None,
        typer.Option("--mac", help="Full MAC for one unit instead of group counts."),
    ] = None,
    runs_dir: Annotated[
        Path, typer.Option("--runs-dir", exists=True, file_okay=False, readable=True)
    ] = DEFAULT_OUTPUT_DIR,
) -> None:
    """Summarize acceptance attempts or list one unit, oldest first."""
    try:
        expected = parse_mac(mac) if mac is not None else None
    except ConfigError as exc:
        raise typer.BadParameter(str(exc), param_hint="--mac") from exc
    try:
        attempts, unreadable = read_attempts(runs_dir)
    except OSError as exc:
        raise typer.BadParameter(str(exc), param_hint="--runs-dir") from exc
    if expected is None:
        typer.echo(
            "First recorded result per expected MAC, mode and model in this "
            "directory. No shipping authorization."
        )
        for line in quality_lines(attempts):
            typer.echo(line)
    else:
        typer.echo(f"Acceptance history for {expected}. No shipping authorization.")
    count = 0
    for row in attempts if expected else ():
        if expected not in (row["expected"], row["observed"]):
            continue
        count += 1
        line = (
            f"{row['started']} {row['mode']} {row['duration']}s {row['model']} "
            f"{row['slot']} {row['decision']} [{row['reason']}] "
            f"technical={row['verdict']} BUILD={row['commit']} "
            f"USB={row['usb_path'] or 'unknown'}"
        )
        if row["conflict"]:
            line += (
                f" IDENTITY CONFLICT expected={row['expected']} "
                f"observed={row['observed']}"
            )
        elif not row["observed"]:
            line += " ID unconfirmed"
        line += f" {row['path']}"
        if row["previous"]:
            line += f" previous={row['previous']}"
        typer.echo(terminal_text(line))
    if not attempts or (expected and not count):
        typer.echo("No matching acceptance attempts found.")
    for path in unreadable:
        typer.echo(
            terminal_text(f"Incomplete history. Check summary in {path.parent}"),
            err=True,
        )
    if unreadable:
        raise typer.Exit(2)


@app.command("batch-review")
def batch_review(
    batch_dir: Annotated[
        Path, typer.Argument(exists=True, file_okay=False, readable=True)
    ],
    peer: Annotated[
        list[str] | None,
        typer.Option(
            "--peer",
            help="Repeat for slots with like enclosures, revisions and conditions.",
        ),
    ] = None,
    warmup: Annotated[
        str | None,
        typer.Option("--warmup", help="Time to exclude from each peer capture."),
    ] = None,
) -> None:
    """Compare event times and optional peer measurements in a finished batch."""
    try:
        if bool(peer) != (warmup is not None):
            raise ValueError("Provide --peer slots and --warmup together")
        workers, slots = read_batch(batch_dir)
        lines = list(timing_lines(workers))
        if peer:
            lines.extend(
                peer_lines(workers, slots, peer, parse_duration_seconds(warmup))
            )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        OverflowError,
        AttributeError,
    ) as exc:
        raise typer.BadParameter(
            terminal_text(str(exc)), param_hint="BATCH_DIR"
        ) from exc
    typer.echo("Closest host receipt times across slots. No cause or verdict inferred.")
    for line in lines:
        typer.echo(terminal_text(line))


@app.command("batch-generate")
def batch_generate(
    output: Annotated[
        Path, typer.Option("--output", help="New batch TOML path; must not exist.")
    ],
    urban_mac: Annotated[
        list[str] | None, typer.Option("--urban-mac", help="Repeat for Urban devices.")
    ] = None,
    insight_mac: Annotated[
        list[str] | None,
        typer.Option("--insight-mac", help="Repeat for Insight devices."),
    ] = None,
    urban_profile: Annotated[Path | None, typer.Option("--urban-profile")] = None,
    insight_profile: Annotated[Path | None, typer.Option("--insight-profile")] = None,
    port_template: Annotated[
        str | None,
        typer.Option(
            "--port-template",
            help=(
                "Expected path for absent devices; fields: "
                "{mac}, {mac_lower}, {id}, {id_lower}."
            ),
        ),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Acceptance stage: quick, production or soak."),
    ] = None,
    duration: Annotated[
        str | None, typer.Option("--duration", help="Default without --mode: 24h.")
    ] = None,
    baud: Annotated[
        int,
        typer.Option("--baud", min=1, help="Serial baud rate for all batch devices."),
    ] = 115200,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            help=(
                "Directory for all batch artifacts; "
                "relative to the batch launch directory."
            ),
            file_okay=False,
            dir_okay=True,
            resolve_path=False,
        ),
    ] = DEFAULT_OUTPUT_DIR,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print TOML without writing it.")
    ] = False,
) -> None:
    """Generate a mixed batch from MAC lists using existing tester profiles."""
    try:
        content = generate_batch_toml(
            [
                ("urban", urban_mac or [], urban_profile),
                ("insight", insight_mac or [], insight_profile),
            ],
            destination=output,
            mode=mode,
            duration="24h" if mode is None and duration is None else duration,
            baud=baud,
            output_dir=output_dir,
            port_template=port_template,
            port_infos=list_serial_ports(),
        )
        typer.echo(content, nl=False)
        if not dry_run:
            with output.open("x", encoding="utf-8") as handle:
                handle.write(content)
            typer.echo(f"Created batch config: {output}")
    except (ConfigError, DurationParseError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _link_repeat(config: BatchConfig, device: BatchDeviceConfig) -> BatchDeviceConfig:
    previous = device.previous_batch
    if previous is None:
        return device
    if not config.mode:
        raise ConfigError("Previous batch requires an acceptance mode")
    slot = device.slot
    summary = load_summary(previous / "batch_summary.json")
    entries = summary.get("devices")
    if (
        not summary.get("finished_at")
        or summary.get("mode") != config.mode
        or not isinstance(entries, list)
    ):
        raise ConfigError("Expected a finished batch with the same mode")
    matches = [d for d in entries if isinstance(d, dict) and d.get("slot") == slot]
    mac = parse_mac(device.expected_mac)
    if (
        len(matches) != 1
        or matches[0].get("model") != device.model
        or matches[0].get("identity_conflicts")
        or matches[0].get("expected_mac") != mac
        or matches[0].get("device_id") not in (None, mac)
    ):
        raise ConfigError("Previous slot, model and MAC must match")
    prior = matches[0]
    choice = prior.get("acceptance")
    if config.mode == "production" and not _valid_slot_decision(choice, config.mode):
        raise ConfigError("Missing or invalid previous decision")
    if config.mode == "production" and choice.get("reason") == "SENSOR_RECOVERY_RETEST":
        if config.duration_seconds != PRODUCTION_REPEAT_SECONDS:
            raise ConfigError("Sensor recovery requires a 90 min production repeat")
        _, minimum, maximum = ACCEPTANCE_WINDOWS["production"]
        try:
            eligible = (
                choice["decision"] == "RETEST"
                and prior["status"] == "completed"
                and prior["verdict"] == "WARN"
                and prior["worker_returncode"] == 0
                and prior["device_id"] == mac
                and prior["startup"]["status"] == "power_on"
                and minimum <= summary["duration_sec"] <= maximum
                and summary["duration_sec"]
                <= prior["capture_elapsed_seconds"]
                < math.inf
                and confirmed_recovery(
                    choice["sensor_incident"], prior["measurement_coverage"]["recovery"]
                )
            )
        except (KeyError, TypeError, AttributeError):
            eligible = False
        if not eligible:
            raise ConfigError("Unconfirmed original sensor incident")
        sound = config.sound
        prior_sound = prior["measurement_coverage"].get("sound")
        if prior_sound is not None and (
            not isinstance(prior_sound, dict)
            or prior_sound.get("status") != "observed"
            or not sound
            or sound.rise_db != prior_sound.get("min_rise_db")
        ):
            raise ConfigError("Repeat the sound check with the same minimum rise")
        prior_map = prior.get("map_check")
        if prior_map is not None and not isinstance(prior_map, dict):
            raise ConfigError("Invalid Map evidence in the previous batch")
        if prior_map and prior_map.get("mode") == "required":
            check = load_tester_config(device.effective_config).map_check
            if (
                not check
                or check.mode != "required"
                or check.route != prior_map.get("route")
            ):
                raise ConfigError("Keep the required Map route for the repeat")
    elif summary.get("duration_sec") != config.duration_seconds:
        raise ConfigError("Expected the same duration")
    return replace(device, previous_batch=previous.resolve(), previous_device=prior)


@app.command()
def batch(
    sound_rise_db: Annotated[
        float | None,
        typer.Option(help="Urban production: minimum rise for a shared sound."),
    ] = None,
    sound_start: Annotated[
        str | None,
        typer.Option(help="External sound start (ISO with offset, default in 6 min)."),
    ] = None,
    retry_slot: Annotated[
        str | None,
        typer.Option("--retry-slot", help="Repeat one slot with --previous-batch."),
    ] = None,
    previous_batch: Annotated[
        Path | None,
        typer.Option(
            "--previous-batch",
            help="Prior batch directory for --retry-slot.",
            exists=True,
            file_okay=False,
        ),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Acceptance stage: quick, production or soak."),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            help="TOML batch config describing USB slots and device profiles.",
            exists=False,
            file_okay=True,
            dir_okay=False,
            readable=True,
            resolve_path=False,
        ),
    ] = None,
    port: Annotated[
        list[Path] | None,
        typer.Option(
            "--port",
            help=(
                "Serial port path for homogeneous explicit batch mode. "
                "Repeat the option for multiple devices."
            ),
            exists=False,
            file_okay=True,
            dir_okay=False,
            writable=False,
            readable=False,
            resolve_path=False,
        ),
    ] = None,
    duration: Annotated[
        str | None,
        typer.Option(
            "--duration",
            help="Batch duration for explicit --port mode.",
        ),
    ] = None,
    baud: Annotated[
        int,
        typer.Option(
            "--baud",
            min=1,
            help="Serial baud rate for explicit --port mode.",
        ),
    ] = 115200,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            help="Directory where batch artifacts will be written in explicit mode.",
            file_okay=False,
            dir_okay=True,
            resolve_path=False,
        ),
    ] = DEFAULT_OUTPUT_DIR,
    device_config: Annotated[
        Path | None,
        typer.Option(
            "--device-config",
            help="Shared tester profile for explicit homogeneous batch mode.",
            exists=False,
            file_okay=True,
            dir_okay=False,
            readable=True,
            resolve_path=False,
        ),
    ] = None,
    wait_port: Annotated[
        bool,
        typer.Option(
            "--wait-port",
            help="Pass --wait-port to every batch worker.",
        ),
    ] = False,
    wait_port_timeout: Annotated[
        str | None,
        typer.Option(
            "--wait-port-timeout",
            help="Override wait-port timeout: 30s, 2m, or infinite (requires waiting).",
        ),
    ] = None,
    require_expected_mac: Annotated[
        bool,
        typer.Option(
            "--require-expected-mac",
            help="Require expected_mac in every slot before preview or worker startup.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Validate the batch config and print the planned device runs.",
        ),
    ] = False,
) -> None:
    """Run or preview a USB batch burn-in using one worker per device."""

    batch_config = _load_batch_cli_config(
        mode=mode,
        config=config,
        ports=port,
        duration=duration,
        baud=baud,
        output_dir=output_dir,
        device_config=device_config,
        wait_port=wait_port,
        wait_port_timeout=wait_port_timeout,
    )

    if retry_slot is not None or previous_batch is not None:
        if retry_slot is None or previous_batch is None:
            raise typer.BadParameter(
                "Provide --retry-slot and --previous-batch together"
            )
        if any(d.previous_batch for d in batch_config.devices):
            raise typer.BadParameter(
                "Use either per-slot previous_batch or --retry-slot, not both"
            )
        selected = next((d for d in batch_config.devices if d.slot == retry_slot), None)
        if selected is None or not batch_config.mode:
            raise typer.BadParameter(
                "Select an existing slot in an acceptance batch",
                param_hint="--retry-slot",
            )
        batch_config = replace(
            batch_config, devices=(replace(selected, previous_batch=previous_batch),)
        )

    sound = _sound_check(
        batch_config.mode, batch_config.duration_seconds, sound_rise_db, sound_start
    )
    if sound:
        urban = [d for d in batch_config.devices if d.model == "urban"]
        if not urban or any(
            "ICS43434.main"
            in load_tester_config(d.effective_config).observation_activity_only
            for d in urban
        ):
            raise typer.BadParameter("Sound requires full Urban profiles")
        batch_config = replace(batch_config, sound=sound)

    devices = []
    for device in batch_config.devices:
        try:
            linked = _link_repeat(batch_config, device)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(
                terminal_text(f"Slot {device.slot}, previous_batch: {exc}")
            ) from exc
        devices.append(linked)
        if linked.previous_batch:
            typer.echo(
                terminal_text(
                    f"Previous batch: {linked.previous_batch} (slot {linked.slot})"
                )
            )
    batch_config = replace(batch_config, devices=tuple(devices))

    if require_expected_mac:
        missing_slots = [
            device.slot
            for device in batch_config.devices
            if device.expected_mac is None
        ]
        if missing_slots:
            raise typer.BadParameter(
                f"Missing expected_mac for slots: {', '.join(missing_slots)}. "
                "Use a TOML batch config with expected_mac for every slot.",
                param_hint="--require-expected-mac",
            )

    if sound:
        _show_sound(sound, preview=dry_run)
    if dry_run:
        _print_batch_dry_run(batch_config)
        return

    try:
        exit_code = _run_batch(batch_config)
    except OSError as exc:
        raise typer.BadParameter(
            f"Could not start batch worker: {exc}",
            param_hint="--config",
        ) from exc
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def run(
    sound_rise_db: Annotated[
        float | None,
        typer.Option(help="Urban production: minimum rise for a shared sound."),
    ] = None,
    sound_start: Annotated[
        str | None,
        typer.Option(help="External sound start (ISO with offset, default in 6 min)."),
    ] = None,
    port: Annotated[
        Path | None,
        typer.Option(
            "--port",
            help="Serial port path, for example /dev/ttyACM0.",
            exists=False,
            file_okay=True,
            dir_okay=False,
            writable=False,
            readable=False,
            resolve_path=False,
        ),
    ] = None,
    auto: Annotated[
        bool,
        typer.Option(
            "--auto",
            help="Use the only detected serial port.",
        ),
    ] = False,
    wait_port: Annotated[
        bool,
        typer.Option(
            "--wait-port",
            help="Wait for the selected serial port to appear before starting.",
        ),
    ] = False,
    wait_port_timeout: Annotated[
        str,
        typer.Option(
            "--wait-port-timeout",
            help="Maximum time for --wait-port: 30s, 2m, or infinite.",
        ),
    ] = "2m",
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Acceptance stage: quick, production or soak."),
    ] = None,
    duration: Annotated[
        str | None,
        typer.Option(
            "--duration", help="Required without --mode. Examples: 30s, 10m, 2h, 24h."
        ),
    ] = None,
    baud: Annotated[
        int,
        typer.Option(
            "--baud",
            min=1,
            help="Serial baud rate.",
        ),
    ] = 115200,
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            help="Directory where run artifacts will be written.",
            file_okay=False,
            dir_okay=True,
            resolve_path=False,
        ),
    ] = DEFAULT_OUTPUT_DIR,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            help="TOML tester profile with expected sensors and rule thresholds.",
            exists=False,
            file_okay=True,
            dir_okay=False,
            readable=True,
            resolve_path=False,
        ),
    ] = None,
    expected_sensor: Annotated[
        list[str] | None,
        typer.Option(
            "--expect-sensor",
            help=(
                "Sensor preset that must produce data. "
                "Repeat the option for multiple sensors."
            ),
        ),
    ] = None,
    expected_metric: Annotated[
        list[str] | None,
        typer.Option(
            "--expect-metric",
            help=(
                "Sensor metric that must appear at least once. "
                "Repeat the option for multiple metrics."
            ),
        ),
    ] = None,
    status_file: Annotated[
        Path | None,
        typer.Option("--status-file", hidden=True),
    ] = None,
    expected_mac: Annotated[
        str | None,
        typer.Option("--expected-mac", help="Require matching USB MAC before capture."),
    ] = None,
    device_model: Annotated[
        str | None,
        typer.Option(
            "--device-model",
            help=(
                "Optional device model hint for model-specific rules "
                "(urban or insight)."
            ),
        ),
    ] = None,
) -> None:
    """Run a USB-C serial burn-in test for one device.

    The command captures raw UART output, parses health observations, evaluates
    all rules, and writes run artifacts under ``--output-dir``. A failed health
    verdict exits with code 1; CLI/config/serial-open failures exit with code 2.
    """

    try:
        duration, duration_seconds = capture_window(mode, duration)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc), param_hint="--duration") from exc

    try:
        wait_port_timeout_seconds = parse_wait_port_timeout(wait_port_timeout)
    except DurationParseError as exc:
        raise typer.BadParameter(str(exc), param_hint="--wait-port-timeout") from exc

    if expected_mac is not None:
        try:
            expected_mac = parse_mac(expected_mac)
        except ConfigError as exc:
            raise typer.BadParameter(str(exc), param_hint="--expected-mac") from exc

    try:
        tester_config = load_tester_config(config)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc), param_hint="--config") from exc

    device_model = _normalize_device_model(device_model)
    if mode:
        if not expected_mac:
            raise typer.BadParameter(
                "Acceptance requires --expected-mac", param_hint="--expected-mac"
            )
        try:
            validate_acceptance_profile(device_model, tester_config)
        except ConfigError as exc:
            raise typer.BadParameter(str(exc), param_hint="--config") from exc
    sound = _sound_check(mode, duration_seconds, sound_rise_db, sound_start)
    if sound and (
        device_model != "urban"
        or "ICS43434.main" in tester_config.observation_activity_only
    ):
        raise typer.BadParameter("Sound requires a full Urban profile")
    expected_sensors = (*tester_config.expected_sensors, *(expected_sensor or ()))
    expected_metrics = (*tester_config.expected_metrics, *(expected_metric or ()))
    try:
        expected_metrics_for_sensors(expected_sensors)
    except UnknownExpectedSensorError as exc:
        raise typer.BadParameter(str(exc), param_hint="--expect-sensor") from exc

    missing_port = None
    try:
        resolved_port = _resolve_or_wait_for_run_port(
            port,
            auto,
            wait_port=wait_port,
            wait_port_timeout_seconds=wait_port_timeout_seconds,
            status_file=status_file,
        )
    except PortWaitTimeout as exc:
        if not mode or port is None:
            typer.secho(exc.message, fg=typer.colors.RED, err=True)
            raise
        resolved_port = port
        missing_port = exc.message
    except typer.BadParameter as exc:
        raise typer.BadParameter(str(exc), param_hint="--port") from exc

    # Create run artifacts only after static CLI/config validation; from this
    # point on, hardware failures are part of the run record.
    if not missing_port and not resolved_port.exists():
        missing_port = f"Serial port does not exist: {resolved_port}"

    def usb_identity() -> DeviceIdentity:
        return detect_device_identity(
            resolved_port,
            port_infos=list_serial_ports(),
            require_usb_serial=expected_mac is not None,
        )

    device_identity = (
        DeviceIdentity(port=str(resolved_port)) if missing_port else usb_identity()
    )
    artifacts = create_run_artifacts(
        output_dir,
        port=resolved_port,
        baud=baud,
        duration_input=duration,
        duration_seconds=duration_seconds,
        device_identity=device_identity.as_dict(),
        mode=mode,
        expected_mac=expected_mac,
        device_model=device_model,
    )
    artifacts.append_event(
        "device_identity_detected",
        **device_identity.as_dict(),
    )

    def fail_capture(reason: str, message: str, details: dict | None = None) -> None:
        finished_at = utc_now()
        artifacts.append_event("run_failed", reason=reason, message=message)
        if sound:
            details = dict(details or {})
            details.setdefault("measurement_coverage", {})["sound"] = sound.report()
        if tester_config.map_check and not (details or {}).get("upload_health"):
            details = dict(details or {})
            details["upload_health"] = {
                "map_check": {
                    "route": tester_config.map_check.route,
                    "mode": tester_config.map_check.mode,
                    "status": "not_evaluated",
                    "reason": reason,
                }
            }
        if mode:
            retry = reason in {
                "missing_serial_port",
                "serial_capture_failed",
                "serial_open_failed",
            }
            choice = (details or {}).get("acceptance") or decision(
                mode,
                "RETEST" if retry else "HOLD",
                reason,
                "Check USB and repeat this slot"
                if retry
                else "Check identity, profile and firmware",
            )
            details = {
                **(details or {}),
                "acceptance": choice,
                "device_model": device_model,
                "expected_mac": expected_mac,
                "config": str(config) if config else None,
            }
            typer.echo(f"{choice['decision']}: {choice['action']}", err=True)
        artifacts.write_summary(
            "failed", message=message, finished_at=finished_at, extra=details
        )
        artifacts.write_report(
            "failed", message=message, finished_at=finished_at, details=details
        )
        write_worker_status(status_file, "ERROR", message=message)
        typer.secho(message, fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    if missing_port:
        fail_capture("missing_serial_port", missing_port)

    def verify_expected_usb() -> None:
        nonlocal device_identity
        if expected_mac is None:
            return
        device_identity = usb_identity()
        artifacts.device_identity = device_identity.as_dict()
        actual = device_identity.usb_device_id
        if actual != expected_mac:
            error = SerialIdentityError if mode else serial.SerialException
            raise error(
                f"Expected USB MAC {expected_mac}, observed {actual or 'unavailable'} "
                f"on {resolved_port}; refusing capture"
            )

    if expected_mac is not None:
        artifacts.append_event("device_identity_expected", expected_mac=expected_mac)

    printer = _make_progress_printer()

    def show_progress(progress: SerialLogProgress) -> None:
        write_worker_status(status_file, "CAPTURE", **asdict(progress))
        printer(progress)

    serial_opened = False
    try:
        write_worker_status(status_file, "OPENING", message=str(resolved_port))
        verify_expected_usb()
        with serial.Serial(str(resolved_port), baudrate=baud, timeout=1) as serial_port:
            verify_expected_usb()
            if sound:
                _show_sound(sound)
                artifacts.append_event("sound_scheduled", **sound.schedule())
            serial_opened = True
            write_worker_status(
                status_file,
                "CAPTURE",
                elapsed_seconds=0,
                duration_seconds=duration_seconds,
                bytes_read=0,
                current_silence_seconds=0,
                dev_metrics_count=0,
                sensor_samples_count=0,
                structured_events_count=0,
            )
            artifacts.append_event("serial_opened", port=str(resolved_port), baud=baud)
            artifacts.append_event("serial_capture_started")
            stats = capture_raw_serial(
                serial_port,
                artifacts,
                duration_seconds,
                progress_callback=show_progress,
                observation_settings=dict(tester_config.observation_settings),
                observation_rules=dict(tester_config.observation_rules),
                observation_activity_only=tester_config.observation_activity_only,
                sound=sound,
                **({"expected_device_id": expected_mac} if expected_mac else {}),
            )
    except SerialSettingsError as exc:
        fail_capture("observation_settings", str(exc), exc.details)
    except (serial.SerialException, SerialIdentityError) as exc:
        if isinstance(exc, SerialIdentityError) and exc.uart_id:
            artifacts.device_identity = device_identity.with_serial_log_device_id(
                exc.uart_id
            ).as_dict()
        reason = (
            "identity_mismatch"
            if isinstance(exc, SerialIdentityError)
            else ("serial_capture_failed" if serial_opened else "serial_open_failed")
        )
        fail_capture(reason, f"Serial capture failed on {resolved_port}: {exc}")

    finished_at = utc_now()
    serial_log_device_id = (
        stats.serial_device_ids[0] if len(stats.serial_device_ids) == 1 else None
    )
    device_identity = device_identity.with_serial_log_device_id(serial_log_device_id)
    final_device_identity = device_identity.as_dict()
    final_device_identity["serial_log_device_ids"] = list(stats.serial_device_ids)
    artifacts.device_identity = final_device_identity
    artifacts.append_event(
        "device_identity_resolved",
        **final_device_identity,
    )
    startup = startup_evidence(stats, tester_config.log_contract_startup_window_seconds)
    if profile_error := firmware_profile_error(stats):
        artifacts.append_event(
            "serial_capture_stopped" if mode else "serial_capture_completed",
            lines_read=stats.lines_read,
            bytes_read=stats.bytes_read,
        )
        # Keep independent observations without issuing a sensor verdict.
        errors = Counter(
            f"{event['subsystem']}/{event['reason']}"
            for event in stats.subsystem_event_records
            if event["level"] == "error"
        )
        errors.update(alert["code"] for alert in stats.keyword_alerts)
        details = {
            "capture_elapsed_seconds": stats.capture_elapsed_seconds,
            "sd_diagnostics": stats.sd_diagnostics,
            "subsystem_events": stats.subsystem_events.as_dict(),
            "observed_errors": dict(errors),
            "sensor_observations": stats.sensor_observations,
            "firmware_build": stats.build_events.as_dict(),
            "startup": startup,
            "build_event_records": list(stats.build_event_records),
            "serial_lines_read": stats.lines_read,
            "serial_bytes_read": stats.bytes_read,
            "serial_capture_started_at": stats.capture_started_at,
            "device_identity": final_device_identity,
            "device_model": device_model,
            "config": str(config) if config is not None else None,
        }
        if mode and profile_error == DAMAGED_BUILD:
            details["acceptance"] = decision(
                mode,
                "HOLD",
                "BUILD_DAMAGED",
                "Check UART capture and repeat from power-on",
            )
        fail_capture("firmware_profile", profile_error, details)
    rule_result = evaluate_rules(
        stats,
        _rule_engine_config(
            tester_config,
            mode=mode,
            expected_sensors=expected_sensors,
            expected_metrics=expected_metrics,
            device_model=device_model,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
        ),
    )
    rules = rule_result.as_dict()
    if stats.read_error is not None:
        # A short window cannot establish missing, late or unrecovered readings.
        partial = {
            "capture_interrupted": True,
            "upload_health": rule_result.reports.upload_health.as_dict(),
            "startup": startup,
            "map_sends": stats.upload_stats.map_sends.as_dict(),
            "serial_lines_read": stats.lines_read,
            "serial_bytes_read": stats.bytes_read,
            "serial_capture_started_at": stats.capture_started_at,
            "device_identity": final_device_identity,
            "firmware_build": stats.build_events.as_dict(),
            "sensor_observations": stats.sensor_observations,
            "sd_diagnostics": stats.sd_diagnostics,
            "findings": [
                f
                for f in rules["findings"]
                if confirmed_failure(f)
                or f["code"]
                in {
                    "SENSOR_OBSERVATION_IDENTITY_CONFLICT",
                    "SENSOR_ACTIVITY_ONLY_NOT_ENABLED",
                }
            ],
        }
        partial["acceptance"] = assess_capture(
            mode, device_model, expected_mac, partial
        )
        fail_capture(
            "serial_capture_failed",
            f"Serial capture interrupted on {resolved_port}: {stats.read_error}",
            partial,
        )
    reports = rule_result.reports
    message = (
        f"Captured {stats.lines_read} serial lines "
        f"({stats.bytes_read} bytes) from {resolved_port}."
    )
    report_messages = _report_messages(rule_result)
    message = _append_failed_report_messages(message, report_messages)
    artifacts.append_event(
        "serial_capture_completed",
        lines_read=stats.lines_read,
        bytes_read=stats.bytes_read,
    )
    run_status = "failed" if rule_result.verdict == "FAIL" else "completed"
    if run_status == "failed":
        artifacts.append_event(
            "run_failed",
            reason="sensor_checks",
            failed_checks=list(rule_result.failed_checks),
            message="; ".join(
                finding.message
                for finding in rule_result.findings
                if finding.severity == "fail"
            ),
        )
    else:
        artifacts.append_event("run_completed")
    final_details = {
        "verdict": rule_result.verdict,
        "device_model": device_model,
        "config": str(config) if config is not None else None,
        "metrics_seen": stats.dev_metrics.seen,
        "samples_seen": stats.sensor_samples_count > 0,
        "findings": rules["findings"],
        "serial_lines_read": stats.lines_read,
        "serial_bytes_read": stats.bytes_read,
        "serial_capture_started_at": stats.capture_started_at,
        "capture_elapsed_seconds": stats.capture_elapsed_seconds,
        "first_serial_line_elapsed_seconds": stats.first_line_elapsed_seconds,
        "last_serial_line_elapsed_seconds": stats.last_line_elapsed_seconds,
        "max_serial_interline_gap_seconds": stats.max_interline_gap_seconds,
        "max_serial_silence_seconds": reports.serial_silence.max_silence_seconds,
        **stats.dev_metrics.as_dict(),
        "boot_reset": stats.boot_events.as_dict(),
        "startup": startup,
        "boot_event_records": list(stats.boot_event_records),
        "firmware_build": stats.build_events.as_dict(),
        "build_event_records": list(stats.build_event_records),
        "subsystem_events": stats.subsystem_events.as_dict(),
        "sd_diagnostics": stats.sd_diagnostics,
        "subsystem_event_records": list(stats.subsystem_event_records),
        "payload_observations": stats.payload_observations.as_dict(),
        "payload_observation_records": list(stats.payload_observation_records),
        "keyword_alerts_count": stats.keyword_alerts_count,
        "keyword_alerts": list(stats.keyword_alerts),
        "sensor_samples_count": stats.sensor_samples_count,
        "sensor_observations": stats.sensor_observations,
        "measurement_coverage": measurement_coverage(
            stats.sensor_observations, duration_seconds
        ),
        "rules": rules,
        **reports.as_dict(),
        "upload_stats": stats.upload_stats.as_dict(),
        "map_sends": stats.upload_stats.map_sends.as_dict(),
        "device_identity": final_device_identity,
    }
    if sound:
        final_details["measurement_coverage"]["sound"] = sound.report()
    if mode:
        choice = assess_capture(mode, device_model, expected_mac, final_details)
        final_details.update(acceptance=choice, expected_mac=expected_mac)
        typer.echo(
            f"{mode} {choice['decision']} ({choice['reason']}): {choice['action']}"
        )
    artifacts.write_summary(
        run_status,
        message=message,
        finished_at=finished_at,
        extra=final_details,
    )
    artifacts.write_report(
        run_status,
        message=message,
        finished_at=finished_at,
        details=final_details,
    )
    write_worker_status(
        status_file,
        "ERROR" if run_status == "failed" else "COMPLETED",
        message=f"{rule_result.verdict}: {message}",
    )
    _emit_report_messages(report_messages)
    if run_status == "failed":
        raise typer.Exit(code=1)
    typer.echo(
        f"Captured serial output for {duration_seconds}s on {resolved_port} at {baud} "
        f"baud. "
        f"Artifacts were written under {artifacts.run_dir}."
    )


if __name__ == "__main__":
    app()
