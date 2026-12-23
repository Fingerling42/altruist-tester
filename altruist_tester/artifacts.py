"""Run artifact helpers."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from altruist_tester.config import (
    BatchConfig,
    BatchDeviceConfig,
    parse_mac,
    safe_artifact_name,
)
from altruist_tester.samples import SensorSample, SensorSampleRecord

ARTIFACT_FILENAMES = ("serial.log", "events.jsonl", "samples.jsonl")


def load_summary(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        summary = json.load(handle)
    if not isinstance(summary, dict):
        raise ValueError(f"{path.name} must contain an object")
    return summary


def utc_now() -> datetime:
    """Return the current timezone-aware UTC time."""

    return datetime.now(UTC)


def format_timestamp(value: datetime) -> str:
    """Format a timestamp for JSON and JSONL artifacts.

    The output uses millisecond precision and the ``Z`` suffix so all run
    files share one compact UTC timestamp format.
    """

    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _format_run_id_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H-%M-%SZ")


def device_hint_from_port(port: Path) -> str:
    """Build a filesystem-safe device hint from a serial port path."""

    return safe_artifact_name(port.name)


def _format_finding_line(finding: dict[str, Any]) -> str:
    severity = str(finding.get("severity", "warn")).upper()
    code = str(finding.get("code", "FINDING"))
    message = str(finding.get("message", ""))
    return f"- [{severity}] {code}: {message}"


def _acceptance_line(choice: dict[str, Any]) -> str:
    return (
        f"Acceptance ({choice['mode']}): {choice['decision']} "
        f"[{choice['reason']}] - {choice['action']}. No shipping authorization."
    )


def observed_errors_line(details: dict) -> str:
    errors = details.get("observed_errors") or {}
    if not errors:
        return ""
    return "Observed errors (message counts): " + ", ".join(
        f"{code} x{count}" for code, count in sorted(errors.items())
    )


def capture_warning(devices: list[dict]) -> str:
    affected = []
    for device in devices:
        issues = device.get("uart_issues")
        counts = device.get("snapshot_counts")
        missed = isinstance(counts, dict) and any(
            row.get("missed") for row in counts.values() if isinstance(row, dict)
        )
        if (
            missed
            or (
                isinstance(issues, dict)
                and any(
                    issues.get(k)
                    for k in ("invalid_json", "duplicate_json_key", "line_too_long")
                )
            )
            or (device.get("acceptance") or {}).get("reason") == "BUILD_DAMAGED"
        ):
            affected.append(device["slot"])
    if len(affected) < 2:
        return ""
    return (
        f"UART gaps or malformed records on {len(affected)}/{len(devices)} slots "
        f"({', '.join(affected)}). Check the shared capture setup before retesting. "
        "Cause unconfirmed."
    )


def _acceptance_coverage(details: dict[str, Any]) -> Iterator[str]:
    yield f"Expected: {details['device_model']} {details['expected_mac']}"
    if details.get("capture_interrupted"):
        yield "USB interrupted. Only confirmed findings follow."
        for finding in details["findings"]:
            yield _format_finding_line(finding)
    if "verdict" not in details:
        yield (
            "No sensor verdict. Check BUILD and capture."
            if "observed_errors" in details
            else "Incomplete capture. No full-window verdict."
        )
        return
    if details["acceptance"]["mode"] == "quick":
        yield "Short screen only. Production and long-term stability unverified."
    for name in (
        "sensor_presence",
        "sensor_ranges",
        "sensor_flatlines",
        "sensor_cadence",
        "runtime_counters",
        "serial_silence",
        "log_contract",
        "subsystem_health",
        "upload_health",
    ):
        yield f"- {name}: {details[name]['status']}"
    for item in details["sensor_cadence"]["findings"]:
        if item["status"] == "initial_wait":
            yield (
                f"- {item['sensor']}/{item['metric']}: {item['samples_count']} fresh, "
                "initial VOC wait allowed with verified gas readings"
            )
            continue
        yield (
            f"- {item['sensor']}/{item['metric']}: {item['samples_count']} fresh, "
            f"cadence {item['status']} (minimum 3 for positive cadence)"
        )
    for pair in details["sensor_observations"].get("activity_only", []):
        yield f"- {pair}: activity only, measurements unverified"
    yield "Check separately: SD contents if fitted, local Wi-Fi, controls and release."


def _map_lines(sends: dict | None, check: dict | None) -> Iterator[str]:
    if check:
        counts = (
            f", {check['evidence']}={check['count']}" if "evidence" in check else ""
        )
        yield (
            f"Map check: {check['route']} {check['mode']} {check['status']} "
            f"({check['reason']}{counts})"
        )
    if not sends:
        return
    if sends["routes"]:
        yield (
            f"Map sequences: {sends['successes']} HTTP successes "
            f"({sends['fallback_successes']} via fallback), "
            f"{sends['failures']} failed, "
            f"{sends['incomplete']} incomplete. Map visibility unverified."
        )
    for route, row in sorted(sends["routes"].items()):
        yield (
            f"Map {route}: {row['attempt']} attempts, {row['success']} successes, "
            f"{row['failure']} failures, HTTP {row['http'] or 'n/a'}"
        )
        rate = row["success_rate"]
        percentage = "n/a" if rate is None else f"{rate:.1%}"
        yield (
            f"  Matched HTTP successes: {row['accepted']}/{row['valid_attempts']} "
            f"({percentage}), pending={row['pending']}, "
            f"unpaired={row['unpaired']}, ambiguous={row['ambiguous']}, "
            f"targets={row['targets']}, reasons={row['reasons']}"
        )
    if sends["unclassified_events"]:
        yield f"Unclassified Map events: {sends['unclassified_events']}"


def _rpc_line(channel: dict) -> str:
    codes = channel.get("rpc_codes", {})
    return " ".join(f"RPC {code} x{count}" for code, count in sorted(codes.items()))


def _startup_line(startup: dict) -> str:
    line = (
        f"Startup: {startup['status']}, BOOT {startup['boot']}, "
        f"reset {startup['reset_reason']} ({startup['reset_code']}), "
        f"first HEALTH uptime (s) {startup['first_uptime_sec']}"
    )
    if clock := startup.get("host_minus_device_s"):
        line += (
            f", host receipt minus device (s): first={clock['first']}, "
            f"last={clock['last']}, range={clock['min']}..{clock['max']} "
            f"({clock['count']} HEALTH)"
        )
    return line


def _measurement_lines(coverage: dict | None) -> Iterator[str]:
    if not coverage:
        return
    if sound := coverage.get("sound"):
        yield (
            f"Urban sound: {sound['status']}, "
            f"{sound['start_utc']} to {sound['stop_utc']}, "
            f"minimum rise {sound['min_rise_db']:g} dB"
        )
        for phase, count in sound["intervals"].items():
            value = sound["median_dba"].get(phase)
            level = "unavailable" if value is None else f"{value:.2f} dBA"
            yield f"  {phase}: {count} intervals, median {level}"
    if coverage.get("interrupted"):
        yield "Measurement coverage unavailable across device reboots."
        return
    if gas := coverage.get("gas_readings"):
        yield (
            f"BME680 gas cycles: valid={gas['valid']}, "
            f"VOC calculated={gas['updated']}, "
            f"warming={gas['warming']}, cooling={gas['cooling']}, "
            f"unavailable={gas['unavailable']} "
            f"(initial wait within warming/cooling={gas['initial_wait']})"
        )
    for channel, row in coverage.get("recovery", {}).items():
        reasons = ", ".join(row["reasons"]) or "unknown"
        streak = row["timely_streak"]
        recovered = row["recovered_ms"]
        yield (
            f"{channel}: {row['failed']} failed cycle(s) ({reasons}, "
            f"{row['missing_reasons']} unseen), last at {row['last_failed_ms']} ms, "
            + (
                f"recovery at {recovered} ms"
                if recovered is not None
                else "recovery unconfirmed"
            )
            + (f", {streak} consecutive timely readings" if streak is not None else "")
        )
    groups = {}
    for name, row in coverage.get("slow", {}).items():
        sensor, metric = name.split(".", 1)
        key = sensor, row["fresh"], row["nominal"], row["percent"]
        groups.setdefault(key, []).append(metric)
    for (sensor, fresh, nominal, percent), names in groups.items():
        ratio = f"{fresh}/{nominal} ({percent:g}%)" if nominal else f"{fresh} (n/a)"
        yield f"{sensor} {', '.join(names)}: {ratio} fresh per metric vs nominal"
    if mic := coverage.get("microphone"):
        hz = mic["min_rate_hz"]
        rate = f"{hz:.2f} Hz" if hz is not None else "unverified"
        yield (
            f"ICS43434 after baseline: {mic['blocks']} good blocks, "
            f"{mic['failed']} failed, {mic['windows']} full windows, min rate {rate}"
        )


def _gas_lines(gas: dict | None) -> Iterator[str]:
    if gas:
        yield (
            f"BME680 gas after baseline: {gas['status']} "
            f"({gas['valid']} valid, {sum(gas['invalid'].values())} invalid, "
            f"{gas['unseen']} unseen, {gas['consecutive_valid']} valid in a row)"
        )
        yield f"Invalid attempts: {gas['invalid'] or 'none'}"
        yield (
            f"Longest observed gap: {gas['max_gap_seconds']:g}s. "
            "Physical probes only. VOC accuracy and readiness unverified."
        )


def _sd_lines(sd: object, model: object) -> Iterator[str]:
    if model == "insight":
        verified = sd.get("csv_verified", {}) if isinstance(sd, dict) else {}
        missing = [name for name in ("BME680", "SCD4x") if not verified.get(name)]
        if missing:
            yield "SD local CSV readback unconfirmed: " + ", ".join(missing)
    if not isinstance(sd, dict) or not sd:
        return
    yield (
        f"SD UART: mounts={sd.get('mounts')}, "
        f"remount attempts={sd.get('remount_attempts')}, "
        f"CSV writes={sd.get('csv_writes')}, subsystem errors={sd.get('errors')}"
    )
    if verified := sd.get("csv_verified"):
        counts = ", ".join(
            f"{name}={count}" for name, count in sorted(verified.items())
        )
        yield f"SD CSV readback verified: {counts}"
    elif sd.get("csv_writes"):
        yield "SD CSV readback unconfirmed"
    if count := sd.get("reported_write_failures"):
        yield f"SD CSV failure deltas total: {count} (may overlap subsystem errors)"
    if sd.get("first_command_error_line"):
        yield (
            f"SD command warnings (CRC/token): {sd.get('command_errors')}, "
            f"first at line {sd['first_command_error_line']}"
        )
    if sd.get("last_error_line"):
        after = "observed" if sd.get("csv_after_last_error") else "not observed"
        yield (
            f"Last SD subsystem error: {sd.get('last_error_reason')} "
            f"(line {sd['last_error_line']}), "
            f"CSV write after error: {after}"
        )


def _snapshot_lines(counts: object) -> Iterator[str]:
    if not isinstance(counts, dict):
        return
    for sensor, values in sorted(counts.items()):
        if isinstance(values, dict):
            yield (
                f"{sensor} UART snapshots: {values.get('received')} received, "
                f"{values.get('missed')} missed, first seq {values.get('first_seq')}"
            )


def _format_last_dev_metrics(metrics: dict[str, Any]) -> str:
    if not metrics:
        return "none"

    errors = metrics.get("errors")
    error_text = ""
    if isinstance(errors, dict):
        error_text = (
            f", errors wifi={errors.get('wifi')} "
            f"sensor={errors.get('sensor')} sd={errors.get('sd')}"
        )

    return (
        f"status={metrics.get('status')}, uptime={metrics.get('uptime_sec')}s, "
        f"boot={metrics.get('boot')}, wifi={metrics.get('wifi_state')}, "
        f"rssi={metrics.get('rssi')}, tx={metrics.get('tx')}{error_text}"
    )


def _format_boot_context(context: dict[str, Any]) -> str:
    if not context:
        return "none"

    return (
        f"reset_reason={context.get('reset_reason') or 'unknown'}, "
        f"reset_code={context.get('reset_code')}, "
        f"boot={context.get('boot')}, "
        f"crash_valid={context.get('crash_valid')}, "
        f"prev_uptime={context.get('prev_uptime_sec')}s, "
        f"prev_heap={context.get('prev_free_heap')}, "
        f"last_section={context.get('last_section') or 'unknown'}"
    )


def _dev_metrics_boot_context(metrics: dict[str, Any]) -> dict[str, Any]:
    if not metrics or metrics.get("reset_reason") is None:
        return {}

    return {
        "reset_reason": metrics.get("reset_reason"),
        "reset_code": metrics.get("reset_code"),
        "boot": metrics.get("boot"),
        "crash_valid": metrics.get("crash_valid"),
        "prev_uptime_sec": metrics.get("prev_uptime_sec"),
        "prev_free_heap": metrics.get("prev_free_heap"),
        "last_section": metrics.get("last_section"),
    }


def _append_final_report_details(lines: list[str], details: dict[str, Any]) -> None:
    identity = details.get("device_identity")
    if isinstance(identity, dict):
        lines.extend(
            [
                "",
                "Device:",
                f"- id: {identity.get('device_id') or 'unknown'}",
                f"- mac: {identity.get('mac') or 'unknown'}",
                f"- usb serial: {identity.get('usb_serial') or 'unknown'}",
                f"- by-id: {identity.get('by_id') or 'unknown'}",
                f"- by-path: {identity.get('by_path') or 'unknown'}",
            ]
        )
        conflicts = identity.get("conflicts")
        if isinstance(conflicts, list) and conflicts:
            lines.append("- identity conflicts: yes")

    last_metrics_text = _format_last_dev_metrics(details.get("last_dev_metrics") or {})
    last_metrics = details.get("last_dev_metrics") or {}
    boot_reset = details.get("boot_reset") or {}
    if startup := details.get("startup"):
        lines.append(_startup_line(startup))
    lines.extend(
        _map_lines(
            details.get("map_sends"),
            (details.get("upload_health") or {}).get("map_check"),
        )
    )
    if isinstance(boot_reset, dict):
        last_boot = boot_reset.get("last_boot_event")
        last_boot_context = last_boot if isinstance(last_boot, dict) else {}
        health_boot_context = (
            _dev_metrics_boot_context(last_metrics)
            if isinstance(last_metrics, dict)
            else {}
        )
        lines.extend(
            [
                "",
                "Boot/reset:",
                f"- boot events seen: {boot_reset.get('boot_events_count', 0)}",
                f"- last boot event: {_format_boot_context(last_boot_context)}",
                "- last HEALTH reset context: "
                f"{_format_boot_context(health_boot_context)}",
            ]
        )

    rules = details.get("rules")
    if isinstance(rules, dict):
        lines.extend(
            [
                "",
                "Verdict:",
                f"- verdict: {rules.get('verdict')}",
                f"- status: {rules.get('status')}",
            ]
        )

        findings = rules.get("findings")
        if isinstance(findings, list) and findings:
            lines.extend(["", "Findings:"])
            # Keep the text report readable; summary.json keeps the full list.
            for finding in findings[:10]:
                if isinstance(finding, dict):
                    lines.append(_format_finding_line(finding))
            if len(findings) > 10:
                lines.append(f"- ... {len(findings) - 10} more findings")
        else:
            lines.extend(["", "Findings:", "- none"])

    lines.extend(
        [
            "",
            "Health:",
            f"- config: {details.get('config') or 'built-in defaults'}",
            f"- HEALTH records seen: {details.get('metrics_seen')}",
            f"- samples seen: {details.get('samples_seen')}",
            f"- serial lines: {details.get('serial_lines_read')}",
            f"- serial bytes: {details.get('serial_bytes_read')}",
            f"- max serial silence: {details.get('max_serial_silence_seconds')}s",
            f"- last HEALTH: {last_metrics_text}",
        ]
    )

    sensor_presence = details.get("sensor_presence")
    sensor_ranges = details.get("sensor_ranges")
    sensor_flatlines = details.get("sensor_flatlines")
    sensor_cadence = details.get("sensor_cadence")
    urban_pm = details.get("urban_pm")
    firmware_build = details.get("firmware_build")
    subsystem_health = details.get("subsystem_health")
    observations = details.get("sensor_observations")
    if isinstance(observations, dict):
        lines.extend(_measurement_lines(details.get("measurement_coverage")))
        lines.extend(_gas_lines(observations.get("gas_probe")))
        lines.extend(
            [
                "",
                "## UART observation contract",
                "",
                f"- source: {observations.get('source')}",
                f"- valid snapshots: {observations.get('snapshots', 0)}",
                *(
                    f"- {line}"
                    for line in _snapshot_lines(observations.get("snapshot_counts"))
                ),
                "- issues: " + json.dumps(observations.get("issues", {})),
                "",
                "```json",
                json.dumps(
                    {
                        k: observations.get(k)
                        for k in (
                            "coverage",
                            "acceptance",
                            "expected_settings",
                            "activity_only",
                            "probe_baselines",
                            "gas_probe",
                            "profile_rules",
                            "profile_error",
                            "sensors",
                        )
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                "```",
            ]
        )
    payload_observations = details.get("payload_observations")
    upload_health = details.get("upload_health")
    if isinstance(sensor_presence, dict):
        observed = sensor_presence.get("observed_metrics") or []
        missing = sensor_presence.get("missing_metrics") or []
        lines.extend(
            [
                "",
                "Sensors:",
                f"- samples: {details.get('sensor_samples_count')}",
                f"- observed metrics: {', '.join(observed) if observed else 'none'}",
                f"- missing metrics: {', '.join(missing) if missing else 'none'}",
                f"- presence: {sensor_presence.get('status')} "
                f"— {sensor_presence.get('message')}",
            ]
        )
    if isinstance(sensor_ranges, dict):
        lines.append(
            "- ranges: "
            f"{sensor_ranges.get('status')} "
            f"({sensor_ranges.get('checked_samples_count')} samples, "
            f"{sensor_ranges.get('failure_count')} failures, "
            f"{sensor_ranges.get('warning_count')} warnings)"
        )
    if isinstance(sensor_flatlines, dict):
        lines.append(
            "- flatlines: "
            f"{sensor_flatlines.get('status')} "
            f"({sensor_flatlines.get('failure_count')} failures, "
            f"{sensor_flatlines.get('warning_count')} warnings)"
        )
    if isinstance(sensor_cadence, dict):
        lines.append(
            "- cadence: "
            f"{sensor_cadence.get('status')} "
            f"({sensor_cadence.get('failure_count')} failures, "
            f"{sensor_cadence.get('warning_count')} warnings)"
        )
    if isinstance(urban_pm, dict):
        lines.append(
            "- urban pm: "
            f"{urban_pm.get('status')} "
            f"({urban_pm.get('checked_series_count')} series, "
            f"{urban_pm.get('warning_count')} warnings)"
        )
    if isinstance(firmware_build, dict):
        build = firmware_build.get("last_build_event")
        if isinstance(build, dict):
            lines.extend(
                [
                    "",
                    "Firmware:",
                    f"- version: {build.get('version')}",
                    f"- channel: {build.get('channel')}",
                    f"- profile: {build.get('profile')}",
                    f"- model: {build.get('model')}",
                    f"- target: {build.get('target')}",
                    f"- language: {build.get('language')}",
                    f"- commit: {build.get('commit')}",
                ]
            )
    if observed := observed_errors_line(details):
        lines.append(observed)
    if isinstance(subsystem_health, dict):
        lines.extend(
            [
                "",
                "Subsystems:",
                "- health: "
                f"{subsystem_health.get('status')} "
                f"({subsystem_health.get('events_count')} events, "
                f"{subsystem_health.get('failure_count')} failures, "
                f"{subsystem_health.get('warning_count')} warnings)",
            ]
        )
    lines.extend(
        f"- {line}"
        for line in _sd_lines(
            details.get("sd_diagnostics"), details.get("device_model")
        )
    )
    if isinstance(payload_observations, dict):
        by_channel = payload_observations.get("payload_observations_by_channel")
        channels = (
            ", ".join(
                f"{channel}={count}" for channel, count in sorted(by_channel.items())
            )
            if isinstance(by_channel, dict) and by_channel
            else "none"
        )
        observations_count = payload_observations.get("payload_observations_count")
        malformed_count = payload_observations.get(
            "malformed_payload_observations_count", 0
        )
        lines.extend(
            [
                "",
                "Payloads:",
                f"- observations: {observations_count}",
                f"- malformed observations: {malformed_count}",
                f"- channels: {channels}",
                "- encrypted: "
                f"{payload_observations.get('encrypted_payload_observations_count')}",
            ]
        )
    if isinstance(upload_health, dict):
        lines.extend(
            [
                "",
                "Upload diagnostics:" if upload_health.get("map_check") else "Uploads:",
            ]
        )
        channels = upload_health.get("channels")
        if isinstance(channels, dict):
            for channel_name in sorted(channels):
                channel = channels[channel_name]
                if not isinstance(channel, dict):
                    continue
                success_rate = channel.get("success_rate")
                if isinstance(success_rate, float):
                    success_rate_text = f"{success_rate:.1%}"
                else:
                    success_rate_text = "n/a"
                lines.append(
                    f"- {channel_name}: {channel.get('status')} "
                    f"(mode={channel.get('mode')}, "
                    f"attempts={channel.get('attempts')}, "
                    f"successes={channel.get('successes')}, "
                    f"failures={channel.get('failures')}, "
                    f"success_rate={success_rate_text}, "
                    f"health_checks={channel.get('health_checks', 0)})"
                )
                if rpc := _rpc_line(channel):
                    lines.append(f"  {rpc}")


@dataclass(slots=True)
class RunArtifacts:
    """Paths and metadata for one test run.

    Instances know where every run artifact lives and provide the only write
    helpers used by the logger and CLI. This keeps JSONL formatting and report
    layout consistent across success and failure paths.
    """

    run_id: str
    run_dir: Path
    started_at: datetime
    port: Path
    baud: int
    duration_input: str
    duration_seconds: int
    device_identity: dict[str, Any] | None = None
    mode: str | None = None
    expected_mac: str | None = None
    device_model: str | None = None
    serial_log: Path = field(init=False)
    events_jsonl: Path = field(init=False)
    samples_jsonl: Path = field(init=False)
    summary_json: Path = field(init=False)
    report_txt: Path = field(init=False)
    _events_writer: TextIO | None = field(
        init=False, default=None, repr=False, compare=False
    )
    _samples_writer: TextIO | None = field(
        init=False, default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self.serial_log = self.run_dir / "serial.log"
        self.events_jsonl = self.run_dir / "events.jsonl"
        self.samples_jsonl = self.run_dir / "samples.jsonl"
        self.summary_json = self.run_dir / "summary.json"
        self.report_txt = self.run_dir / "report.txt"

    @contextmanager
    def capture_jsonl(self) -> Iterator[None]:
        """Reuse line-buffered JSONL writers for one serial capture."""
        with (
            self.events_jsonl.open("a", encoding="utf-8", buffering=1) as events,
            self.samples_jsonl.open("a", encoding="utf-8", buffering=1) as samples,
        ):
            self._events_writer, self._samples_writer = events, samples
            try:
                yield
            finally:
                self._events_writer = self._samples_writer = None

    @staticmethod
    def _append_jsonl(path: Path, value: dict[str, Any], writer: TextIO | None) -> None:
        line = json.dumps(value, sort_keys=True) + "\n"
        if writer is None:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        else:
            writer.write(line)

    def append_event(self, event_type: str, **payload: Any) -> dict[str, Any]:
        """Append one structured runtime event to ``events.jsonl``.

        :param event_type: Stable event type name.
        :param payload: JSON-serializable event fields.
        :returns: The exact event object written to disk, including its
            timestamp.
        """

        event = {
            "ts": format_timestamp(utc_now()),
            "type": event_type,
            **payload,
        }
        self._append_jsonl(self.events_jsonl, event, self._events_writer)
        return event

    def append_sample(self, sample: SensorSample) -> SensorSampleRecord:
        """Append one timestamped sensor sample to ``samples.jsonl``.

        :returns: The stored sample record, including the generated timestamp.
        """

        record = {
            "ts": format_timestamp(utc_now()),
            **sample.as_payload(),
        }
        self._append_jsonl(self.samples_jsonl, record, self._samples_writer)
        return SensorSampleRecord.from_mapping(record)

    def write_summary(
        self,
        status: str,
        *,
        message: str | None = None,
        finished_at: datetime | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Write the current machine-readable run summary.

        ``summary.json`` is rewritten as the run progresses. The final write is
        the authoritative machine-readable result for automation and CI-style
        consumers.
        """

        summary: dict[str, Any] = {
            "status": status,
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "started_at": format_timestamp(self.started_at),
            "port": str(self.port),
            "baud": self.baud,
            "duration": self.duration_input,
            "duration_sec": self.duration_seconds,
            **(
                {
                    "mode": self.mode,
                    "expected_mac": self.expected_mac,
                    "device_model": self.device_model,
                }
                if self.mode
                else {}
            ),
            "artifacts": {
                "serial_log": str(self.serial_log),
                "events_jsonl": str(self.events_jsonl),
                "samples_jsonl": str(self.samples_jsonl),
                "summary_json": str(self.summary_json),
                "report_txt": str(self.report_txt),
            },
        }
        if self.device_identity is not None:
            summary["device_identity"] = self.device_identity
        if finished_at is not None:
            summary["finished_at"] = format_timestamp(finished_at)
        if message is not None:
            summary["message"] = message
        if extra is not None:
            summary.update(extra)

        self.summary_json.write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def write_report(
        self,
        status: str,
        *,
        message: str | None = None,
        finished_at: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Write a human-readable run report.

        ``report.txt`` is intentionally compact and review-oriented. Detailed
        per-rule payloads stay in ``summary.json``.
        """

        lines = [
            "Altruist Tester Run Report",
            "===========================",
            "",
            f"Run ID: {self.run_id}",
            f"Status: {status}",
            f"Started at: {format_timestamp(self.started_at)}",
        ]
        if finished_at is not None:
            lines.append(f"Finished at: {format_timestamp(finished_at)}")
        lines.extend(
            [
                f"Port: {self.port}",
                f"Baud: {self.baud}",
                f"Duration: {self.duration_input} ({self.duration_seconds}s)",
            ]
        )
        if self.mode:
            lines.append(f"Mode: {self.mode}")
        if details and details.get("acceptance"):
            lines.append(_acceptance_line(details["acceptance"]))
            lines.extend(_acceptance_coverage(details))
        if message is not None:
            lines.extend(["", message])
        if details is not None:
            _append_final_report_details(lines, details)
        lines.extend(
            [
                "",
                "Artifacts:",
                f"- serial log: {self.serial_log}",
                f"- events: {self.events_jsonl}",
                f"- samples: {self.samples_jsonl}",
                f"- summary: {self.summary_json}",
            ]
        )

        self.report_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")


@dataclass(frozen=True, slots=True)
class BatchDeviceArtifacts:
    """Paths reserved for one device inside a batch run directory."""

    slot: str
    slot_dir_name: str
    device: BatchDeviceConfig
    output_dir: Path


@dataclass(frozen=True, slots=True)
class BatchArtifacts:
    """Paths and metadata for one USB batch run."""

    batch_id: str
    batch_dir: Path
    started_at: datetime
    config: BatchConfig
    summary_json: Path
    report_txt: Path
    devices_dir: Path
    devices: tuple[BatchDeviceArtifacts, ...]

    def write_summary(
        self,
        status: str,
        *,
        message: str | None = None,
        finished_at: datetime | None = None,
        worker_results: tuple[dict[str, Any], ...] = (),
        device_results: tuple[dict[str, Any], ...] = (),
        aggregate: dict[str, Any] | None = None,
    ) -> None:
        """Write the current machine-readable batch summary."""

        _write_batch_summary(
            self,
            status,
            message=message,
            finished_at=finished_at,
            worker_results=worker_results,
            device_results=device_results,
            aggregate=aggregate,
        )

    def write_report(
        self,
        status: str,
        *,
        message: str | None = None,
        finished_at: datetime | None = None,
        worker_results: tuple[dict[str, Any], ...] = (),
        device_results: tuple[dict[str, Any], ...] = (),
        aggregate: dict[str, Any] | None = None,
    ) -> None:
        """Write the current human-readable batch report."""

        _write_batch_report(
            self,
            status,
            message=message,
            finished_at=finished_at,
            worker_results=worker_results,
            device_results=device_results,
            aggregate=aggregate,
        )


def _batch_device_summary(device_artifacts: BatchDeviceArtifacts) -> dict[str, Any]:
    device = device_artifacts.device
    return {
        "slot": device.slot,
        "slot_dir": str(device_artifacts.output_dir),
        **(
            {"previous_batch": str(device.previous_batch)}
            if device.previous_batch
            else {}
        ),
        **(
            {"expected_mac": parse_mac(device.expected_mac)}
            if device.expected_mac
            else {}
        ),
        "port": str(device.port),
        "model": device.model,
        "config": str(device.effective_config) if device.effective_config else None,
        "expected_sensors": list(device.expected_sensors),
        "expected_metrics": list(device.expected_metrics),
    }


def _write_batch_summary(
    artifacts: BatchArtifacts,
    status: str,
    *,
    message: str | None = None,
    finished_at: datetime | None = None,
    worker_results: tuple[dict[str, Any], ...] = (),
    device_results: tuple[dict[str, Any], ...] = (),
    aggregate: dict[str, Any] | None = None,
) -> None:
    summary = {
        "status": status,
        "batch_id": artifacts.batch_id,
        "batch_dir": str(artifacts.batch_dir),
        "started_at": format_timestamp(artifacts.started_at),
        "duration": artifacts.config.duration_input,
        "duration_sec": artifacts.config.duration_seconds,
        **({"mode": artifacts.config.mode} if artifacts.config.mode else {}),
        **(
            {"sound": artifacts.config.sound.schedule()}
            if artifacts.config.sound
            else {}
        ),
        "baud": artifacts.config.baud,
        "output_dir": str(artifacts.config.output_dir),
        "device_config": (
            str(artifacts.config.device_config)
            if artifacts.config.device_config is not None
            else None
        ),
        "artifacts": {
            "batch_summary_json": str(artifacts.summary_json),
            "batch_report_txt": str(artifacts.report_txt),
            "devices_dir": str(artifacts.devices_dir),
        },
        "devices": [
            _batch_device_summary(device_artifacts)
            for device_artifacts in artifacts.devices
        ],
    }
    if finished_at is not None:
        summary["finished_at"] = format_timestamp(finished_at)
    if message is not None:
        summary["message"] = message
    if len(artifacts.devices) == 1 and artifacts.devices[0].device.previous_batch:
        summary["previous_batch"] = str(artifacts.devices[0].device.previous_batch)
    if worker_results:
        summary["workers"] = list(worker_results)
    if device_results:
        summary["device_results"] = list(device_results)
    if aggregate is not None:
        summary.update(aggregate)
    artifacts.summary_json.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _batch_report_device_line(device: dict[str, Any]) -> str:
    identity = device.get("device_id") or device.get("mac") or "unknown-device"
    verdict = (
        "ERROR" if device.get("summary_error") else device.get("verdict") or "unknown"
    )
    findings_count = device.get("findings_count")
    findings_text = (
        f"{findings_count} findings" if findings_count is not None else "n/a"
    )
    return (
        f"- {device.get('slot')} {identity} {verdict} "
        f"({device.get('model') or 'unspecified'}, {findings_text})"
    )


def _append_batch_report_device_details(
    lines: list[str],
    device: dict[str, Any],
) -> None:
    lines.extend(
        [
            f"  port: {device.get('port')}",
            f"  config: {device.get('config')}",
            f"  run dir: {device.get('run_dir') or 'unknown'}",
            f"  report: {device.get('report_txt') or 'unknown'}",
        ]
    )
    if prior := device.get("previous_batch"):
        lines.append(f"  Previous batch: {prior}")
    if choice := device.get("acceptance"):
        lines.append("  " + _acceptance_line(choice))
    usb_serial = device.get("usb_serial")
    by_id = device.get("by_id")
    by_path = device.get("by_path")
    identity_values = (
        device.get("device_id"),
        device.get("mac"),
        usb_serial,
        by_id,
        by_path,
    )
    if not any(identity_values):
        lines.append("  identity warning: identity was not resolved")
    else:
        if usb_serial:
            lines.append(f"  usb serial: {usb_serial}")
        if by_id:
            lines.append(f"  by-id: {by_id}")
        if by_path:
            lines.append(f"  by-path: {by_path}")
    conflicts = device.get("identity_conflicts")
    if isinstance(conflicts, list) and conflicts:
        lines.append("  identity warning: conflicting identity sources")
        for conflict in conflicts:
            if not isinstance(conflict, dict):
                continue
            source = conflict.get("source") or "unknown"
            device_id = conflict.get("device_id") or "unknown"
            lines.append(f"    - {source}: {device_id}")
    if startup := device.get("startup"):
        lines.append(f"  {_startup_line(startup)}")
    lines.extend(
        f"  {line}"
        for line in _map_lines(device.get("map_sends"), device.get("map_check"))
    )
    if datalog := device.get("datalog"):
        lines.append(
            f"  Datalog: {datalog.get('attempts')} attempts, "
            f"{datalog.get('successes')} successes, {datalog.get('failures')} failures"
        )
        if rpc := _rpc_line(datalog):
            lines.append(f"  {rpc}")
    lines.extend(f"  {line}" for line in _snapshot_lines(device.get("snapshot_counts")))
    lines.extend(
        f"  {line}" for line in _measurement_lines(device.get("measurement_coverage"))
    )
    lines.extend(f"  {line}" for line in _gas_lines(device.get("gas_probe")))
    lines.extend(
        f"  {line}"
        for line in _sd_lines(device.get("sd_diagnostics"), device.get("model"))
    )
    failed_checks = device.get("failed_checks")
    if isinstance(failed_checks, list) and failed_checks:
        checks = ", ".join(str(check) for check in failed_checks)
        lines.append(f"  failed checks: {checks}")
    finding_messages = device.get("finding_messages")
    if isinstance(finding_messages, list) and finding_messages:
        lines.append("  findings:")
        for message in finding_messages:
            lines.append(f"    - {message}")
    if device.get("worker_returncode") is not None:
        lines.append(f"  worker exit code: {device['worker_returncode']}")
    if device.get("failure_kind"):
        lines.append(f"  worker failure: {device['failure_kind']}")
    if device.get("worker_error"):
        lines.append(f"  worker error: {device['worker_error']}")
    summary_error = device.get("summary_error")
    if summary_error:
        lines.append(f"  summary error: {summary_error}")


def _write_batch_report(
    artifacts: BatchArtifacts,
    status: str,
    *,
    message: str | None = None,
    finished_at: datetime | None = None,
    worker_results: tuple[dict[str, Any], ...] = (),
    device_results: tuple[dict[str, Any], ...] = (),
    aggregate: dict[str, Any] | None = None,
) -> None:
    lines = [
        "Altruist Tester Batch Report",
        "============================",
        "",
        f"Batch ID: {artifacts.batch_id}",
        f"Status: {status}",
        f"Started at: {format_timestamp(artifacts.started_at)}",
    ]
    if finished_at is not None:
        lines.append(f"Finished at: {format_timestamp(finished_at)}")
    lines.extend(
        [
            f"Duration: {artifacts.config.duration_input} "
            f"({artifacts.config.duration_seconds}s)",
            f"Baud: {artifacts.config.baud}",
            f"Output dir: {artifacts.config.output_dir}",
        ]
    )
    if artifacts.config.mode:
        lines.append(f"Mode: {artifacts.config.mode}")
    if any(d.device.previous_batch for d in artifacts.devices):
        lines.append(
            "Only SENSOR_RECOVERY_CLEARED closes a single recovered sensor incident."
        )
    if message is not None:
        lines.extend(["", message])
    if aggregate is not None:
        lines.extend(
            [
                "",
                f"Verdict: {aggregate.get('verdict')}",
                "Devices: "
                f"{aggregate.get('devices_total')} total, "
                f"{aggregate.get('devices_passed')} pass, "
                f"{aggregate.get('devices_warned')} warn, "
                f"{aggregate.get('devices_failed')} fail",
            ]
        )
    if aggregate and aggregate.get("acceptance_counts"):
        counts = aggregate["acceptance_counts"]
        lines.append("Acceptance: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
        lines.extend(["", "Operator decisions (no shipping authorization):"])
        for device in aggregate["devices"]:
            choice = device["acceptance"]
            lines.append(
                f"  {choice['decision']:<6} {device['slot']} "
                f"[{choice['reason']}] {choice['action']}"
            )
            if observed := observed_errors_line(device):
                lines.append(f"         {observed}")
        if warning := capture_warning(aggregate["devices"]):
            lines.extend(["", warning])
    lines.extend(["", "Devices:"])
    if aggregate is not None and isinstance(aggregate.get("devices"), list):
        for device in aggregate["devices"]:
            if not isinstance(device, dict):
                continue
            lines.append(_batch_report_device_line(device))
            _append_batch_report_device_details(lines, device)
    else:
        for device_artifacts in artifacts.devices:
            device = device_artifacts.device
            lines.extend(
                [
                    f"- {device.slot}",
                    f"  model: {device.model or 'unspecified'}",
                    f"  port: {device.port}",
                    f"  config: {device.effective_config}",
                    f"  output dir: {device_artifacts.output_dir}",
                ]
            )
    if worker_results:
        lines.extend(["", "Workers:"])
        for result in worker_results:
            lines.extend(
                [
                    f"- {result.get('slot')}: {result.get('status')}",
                    f"  return code: {result.get('returncode')}",
                    f"  stdout: {result.get('stdout_log')}",
                    f"  stderr: {result.get('stderr_log')}",
                ]
            )
    lines.extend(
        [
            "",
            "Artifacts:",
            f"- batch summary: {artifacts.summary_json}",
            f"- batch report: {artifacts.report_txt}",
            f"- devices: {artifacts.devices_dir}",
        ]
    )
    artifacts.report_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")


def create_batch_artifacts(
    output_dir: Path,
    *,
    config: BatchConfig,
    started_at: datetime | None = None,
) -> BatchArtifacts:
    """Create the artifact directory skeleton for one USB batch run.

    This initializes only batch-level files and per-slot output directories.
    The usual per-device run files are created later by each device worker
    inside its reserved slot directory.
    """

    started_at = started_at or utc_now()
    batch_id = f"batch_{_format_run_id_time(started_at)}"
    batch_dir = output_dir / batch_id
    suffix = 1
    while batch_dir.exists():
        suffix += 1
        batch_dir = output_dir / f"{batch_id}-{suffix}"

    devices_dir = batch_dir / "devices"
    devices_dir.mkdir(parents=True)
    device_artifacts = tuple(
        BatchDeviceArtifacts(
            slot=device.slot,
            slot_dir_name=safe_artifact_name(device.slot),
            device=device,
            output_dir=devices_dir / safe_artifact_name(device.slot),
        )
        for device in config.devices
    )
    for device in device_artifacts:
        device.output_dir.mkdir()

    artifacts = BatchArtifacts(
        batch_id=batch_dir.name,
        batch_dir=batch_dir,
        started_at=started_at,
        config=config,
        summary_json=batch_dir / "batch_summary.json",
        report_txt=batch_dir / "batch_report.txt",
        devices_dir=devices_dir,
        devices=device_artifacts,
    )
    artifacts.write_summary("initialized")
    artifacts.write_report("initialized")
    return artifacts


def create_run_artifacts(
    output_dir: Path,
    *,
    port: Path,
    baud: int,
    duration_input: str,
    duration_seconds: int,
    device_identity: dict[str, Any] | None = None,
    started_at: datetime | None = None,
    mode: str | None = None,
    expected_mac: str | None = None,
    device_model: str | None = None,
) -> RunArtifacts:
    """Create and initialize the artifact directory for one run.

    Creates ``serial.log``, ``events.jsonl``, ``samples.jsonl``,
    ``summary.json``, and ``report.txt``. If the timestamp/port-derived run ID
    already exists, a numeric suffix is appended.
    """

    started_at = started_at or utc_now()
    run_id = f"{_format_run_id_time(started_at)}_{device_hint_from_port(port)}"
    run_dir = output_dir / run_id
    suffix = 1
    while run_dir.exists():
        suffix += 1
        run_dir = output_dir / f"{run_id}-{suffix}"

    run_dir.mkdir(parents=True)
    artifacts = RunArtifacts(
        run_id=run_dir.name,
        mode=mode,
        expected_mac=expected_mac,
        device_model=device_model,
        run_dir=run_dir,
        started_at=started_at,
        port=port,
        baud=baud,
        duration_input=duration_input,
        duration_seconds=duration_seconds,
        device_identity=device_identity,
    )

    for filename in ARTIFACT_FILENAMES:
        (run_dir / filename).touch()
    artifacts.write_summary("running")
    artifacts.write_report("running", message="Run artifacts were initialized.")
    # events.jsonl is a runtime audit trail; final rule payloads are written to
    # summary.json/report.txt at the end of the run.
    artifacts.append_event(
        "run_started",
        port=str(port),
        baud=baud,
        duration=duration_input,
        duration_sec=duration_seconds,
        device_identity=device_identity,
    )
    return artifacts
