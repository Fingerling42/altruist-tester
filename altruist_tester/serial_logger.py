"""Raw serial logging."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

from serial import SerialException

from altruist_tester.artifacts import RunArtifacts, format_timestamp, utc_now
from altruist_tester.identity import parse_identity_from_serial_line
from altruist_tester.parsers.boot_events import BootEvent, parse_boot_event
from altruist_tester.parsers.build_events import BuildEvent, parse_build_event
from altruist_tester.parsers.dev_metrics import DevMetrics, parse_health_line
from altruist_tester.parsers.keyword_alerts import KeywordAlert, detect_keyword_alerts
from altruist_tester.parsers.payload_events import (
    PayloadObservation,
    parse_payload_observation,
)
from altruist_tester.parsers.subsystem_events import (
    SubsystemEvent,
    parse_sd_diagnostic,
    parse_subsystem_event,
    verified_csv_sensor,
)
from altruist_tester.parsers.upload_events import (
    UploadEvent,
    parse_upload_event,
)
from altruist_tester.samples import SensorSampleSeries
from altruist_tester.sensor_observations import SensorObservationTracker
from altruist_tester.sound import SoundCheck
from altruist_tester.uploads import UploadStats

Number = int | float
MAX_SERIAL_LINE_BYTES = 65536


class SerialIdentityError(ValueError):
    """USB or UART identity cannot confirm the requested device."""

    def __init__(self, message: str, *, uart_id: str | None = None):
        super().__init__(message)
        self.uart_id = uart_id


class SerialReader(Protocol):
    """Minimal serial reader protocol used by the logger.

    ``serial.Serial`` satisfies this protocol, and tests can provide a fake
    object that returns bytes from ``readline``.
    """

    def readline(self, size: int) -> bytes:
        """Read up to size bytes, stopping at LF or a read timeout."""


@dataclass(frozen=True, slots=True)
class DevMetricsSummary:
    """Aggregate parsed firmware health telemetry for a run.

    The summary keeps min/max values needed by reports while
    ``dev_metrics_records`` keeps the individual snapshots for runtime rules.
    """

    count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    last_metrics: dict[str, object] | None = None
    max_boot: int | None = None
    min_uptime_sec: int | None = None
    max_uptime_sec: int | None = None
    min_rssi: int | None = None
    max_rssi: int | None = None
    max_errors: dict[str, int | None] = field(
        default_factory=lambda: {"wifi": None, "sensor": None, "sd": None}
    )

    @property
    def seen(self) -> bool:
        """Return whether at least one health telemetry line was parsed."""

        return self.count > 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary."""

        return {
            "dev_metrics_seen": self.seen,
            "dev_metrics_count": self.count,
            "first_dev_metrics_at": self.first_seen,
            "last_dev_metrics_at": self.last_seen,
            "last_dev_metrics": self.last_metrics,
            "max_boot": self.max_boot,
            "min_uptime_sec": self.min_uptime_sec,
            "max_uptime_sec": self.max_uptime_sec,
            "min_rssi": self.min_rssi,
            "max_rssi": self.max_rssi,
            "max_errors": self.max_errors,
        }


@dataclass(frozen=True, slots=True)
class BootEventsSummary:
    """Aggregate parsed firmware boot/reset events for a run."""

    count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    last_boot: dict[str, Any] | None = None

    @property
    def seen(self) -> bool:
        """Return whether at least one boot/reset event was parsed."""

        return self.count > 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary."""

        return {
            "boot_events_seen": self.seen,
            "boot_events_count": self.count,
            "first_boot_event_at": self.first_seen,
            "last_boot_event_at": self.last_seen,
            "last_boot_event": self.last_boot,
        }


@dataclass(frozen=True, slots=True)
class BuildEventsSummary:
    """Aggregate parsed firmware build identity events for a run."""

    count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    last_build: dict[str, Any] | None = None

    @property
    def seen(self) -> bool:
        """Return whether at least one firmware build event was parsed."""

        return self.count > 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary."""

        return {
            "build_events_seen": self.seen,
            "build_events_count": self.count,
            "first_build_event_at": self.first_seen,
            "last_build_event_at": self.last_seen,
            "last_build_event": self.last_build,
        }


@dataclass(frozen=True, slots=True)
class SubsystemEventsSummary:
    """Aggregate parsed firmware subsystem events for a run."""

    count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    by_subsystem: dict[str, int] = field(default_factory=dict)
    by_reason: dict[str, int] = field(default_factory=dict)

    @property
    def seen(self) -> bool:
        """Return whether at least one subsystem event was parsed."""

        return self.count > 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary."""

        return {
            "subsystem_events_seen": self.seen,
            "subsystem_events_count": self.count,
            "first_subsystem_event_at": self.first_seen,
            "last_subsystem_event_at": self.last_seen,
            "subsystem_events_by_subsystem": self.by_subsystem,
            "subsystem_events_by_reason": self.by_reason,
        }


@dataclass(slots=True)
class SDDiagnostics:
    """Count UART evidence in capture order, independently of acceptance."""

    mounts: int = 0
    remount_attempts: int = 0
    command_errors: int = 0
    first_command_error_line: int | None = None
    csv_writes: int = 0
    csv_verified: dict[str, int] = field(default_factory=dict)
    reported_write_failures: int = 0
    errors: int = 0
    last_error_reason: str | None = None
    last_error_line: int | None = None
    last_csv_line: int | None = None

    def as_dict(self) -> dict[str, object]:
        if not (
            self.mounts
            or self.remount_attempts
            or self.csv_writes
            or self.csv_verified
            or self.reported_write_failures
            or self.errors
            or self.command_errors
        ):
            return {}
        result = asdict(self)
        if self.last_error_line is not None:
            result["csv_after_last_error"] = (
                self.last_csv_line is not None
                and self.last_csv_line > self.last_error_line
            )
        return result


@dataclass(frozen=True, slots=True)
class PayloadObservationsSummary:
    """Aggregate parsed firmware payload metadata for a run."""

    count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    by_channel: dict[str, int] = field(default_factory=dict)
    by_encoding: dict[str, int] = field(default_factory=dict)
    encrypted_count: int = 0
    last_observation: dict[str, Any] | None = None
    malformed_count: int = 0
    malformed_by_reason: dict[str, int] = field(default_factory=dict)
    malformed_examples: tuple[dict[str, Any], ...] = ()

    @property
    def seen(self) -> bool:
        """Return whether at least one payload observation was parsed."""

        return self.count > 0

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary."""

        return {
            "payload_observations_seen": self.seen,
            "payload_observations_count": self.count,
            "first_payload_observation_at": self.first_seen,
            "last_payload_observation_at": self.last_seen,
            "payload_observations_by_channel": self.by_channel,
            "payload_observations_by_encoding": self.by_encoding,
            "encrypted_payload_observations_count": self.encrypted_count,
            "last_payload_observation": self.last_observation,
            "malformed_payload_observations_count": self.malformed_count,
            "malformed_payload_observations_by_reason": self.malformed_by_reason,
            "malformed_payload_observation_examples": list(self.malformed_examples),
        }


@dataclass(frozen=True, slots=True)
class SerialLogStats:
    """Summary of one raw serial logging session.

    The object is passed to the rules engine after capture and contains both
    raw serial counters and parsed health observations.
    """

    lines_read: int
    bytes_read: int
    capture_started_at: str | None = None
    first_line_elapsed_seconds: float | None = None
    last_line_elapsed_seconds: float | None = None
    max_interline_gap_seconds: float | None = None
    dev_metrics: DevMetricsSummary = field(default_factory=DevMetricsSummary)
    dev_metrics_records: tuple[dict[str, object], ...] = ()
    boot_events: BootEventsSummary = field(default_factory=BootEventsSummary)
    boot_event_records: tuple[dict[str, object], ...] = ()
    build_events: BuildEventsSummary = field(default_factory=BuildEventsSummary)
    build_event_records: tuple[dict[str, object], ...] = ()
    subsystem_events: SubsystemEventsSummary = field(
        default_factory=SubsystemEventsSummary
    )
    subsystem_event_records: tuple[dict[str, object], ...] = ()
    payload_observations: PayloadObservationsSummary = field(
        default_factory=PayloadObservationsSummary
    )
    payload_observation_records: tuple[dict[str, object], ...] = ()
    keyword_alerts_count: int = 0
    keyword_alerts: tuple[dict[str, str], ...] = ()
    sensor_samples_count: int = 0
    sensor_series: SensorSampleSeries = field(default_factory=SensorSampleSeries)
    upload_stats: UploadStats = field(default_factory=UploadStats)
    serial_device_ids: tuple[str, ...] = ()
    sensor_observations: dict[str, object] = field(default_factory=dict)
    sd_diagnostics: dict[str, object] = field(default_factory=dict)
    read_error: str | None = None
    capture_elapsed_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class SerialLogProgress:
    """Point-in-time progress for one raw serial logging session.

    Instances are emitted to the optional progress callback while capture is
    running and once more with ``complete=True`` at the end.
    """

    elapsed_seconds: float
    duration_seconds: int
    current_silence_seconds: float
    lines_read: int
    bytes_read: int
    dev_metrics_count: int
    keyword_alerts_count: int
    sensor_samples_count: int
    complete: bool = False
    structured_events_count: int = 0
    first_byte_elapsed_seconds: float | None = None
    wifi_state: str | None = None
    wifi_observed_elapsed_seconds: float | None = None

    @property
    def percent(self) -> float:
        """Return elapsed percentage capped to 100."""

        if self.duration_seconds <= 0:
            return 100.0
        return min(100.0, (self.elapsed_seconds / self.duration_seconds) * 100.0)


def _decode_serial_line(line: bytes | bytearray) -> str:
    return line.decode("utf-8", errors="replace").rstrip("\r\n")


def _min_optional(current: Number | None, value: Number | None) -> Number | None:
    if value is None:
        return current
    if current is None:
        return value
    return min(current, value)


def _max_optional(current: Number | None, value: Number | None) -> Number | None:
    if value is None:
        return current
    if current is None:
        return value
    return max(current, value)


def _max_error_counters(
    current: dict[str, int | None],
    metrics: DevMetrics,
) -> dict[str, int | None]:
    errors = metrics.errors.as_dict()
    return {
        name: _max_optional(current.get(name), errors.get(name))
        for name in ("wifi", "sensor", "sd")
    }


def _increment_counter(current: dict[str, int], key: str) -> dict[str, int]:
    updated = dict(current)
    updated[key] = updated.get(key, 0) + 1
    return updated


def _update_subsystem_events_summary(
    summary: SubsystemEventsSummary,
    event: SubsystemEvent,
    event_ts: str,
) -> SubsystemEventsSummary:
    return SubsystemEventsSummary(
        count=summary.count + 1,
        first_seen=summary.first_seen or event_ts,
        last_seen=event_ts,
        by_subsystem=_increment_counter(summary.by_subsystem, event.subsystem),
        by_reason=_increment_counter(summary.by_reason, event.reason),
    )


def _append_keyword_alerts(
    artifacts: RunArtifacts,
    alerts: list[KeywordAlert],
) -> tuple[dict[str, str], ...]:
    appended_alerts = []
    for alert in alerts:
        payload = alert.as_event_payload()
        artifacts.append_event("keyword_alert", **payload)
        appended_alerts.append(payload)
    return tuple(appended_alerts)


def _append_boot_event(
    artifacts: RunArtifacts,
    boot_event: BootEvent,
    records: list[dict[str, object]],
    summary: BootEventsSummary,
) -> BootEventsSummary:
    payload = boot_event.as_event_payload()
    event = artifacts.append_event("boot_event", **payload)
    records.append({"ts": event["ts"], **payload})
    return BootEventsSummary(
        count=summary.count + 1,
        first_seen=summary.first_seen or event["ts"],
        last_seen=event["ts"],
        last_boot=payload,
    )


def _append_build_event(
    artifacts: RunArtifacts,
    build_event: BuildEvent,
    records: list[dict[str, object]],
    summary: BuildEventsSummary,
) -> BuildEventsSummary:
    payload = build_event.as_event_payload()
    event = artifacts.append_event("build_event", **payload)
    records.append({"ts": event["ts"], **payload})
    return BuildEventsSummary(
        count=summary.count + 1,
        first_seen=summary.first_seen or event["ts"],
        last_seen=event["ts"],
        last_build=payload,
    )


def _append_subsystem_event(
    artifacts: RunArtifacts,
    subsystem_event: SubsystemEvent,
    records: list[dict[str, object]],
    summary: SubsystemEventsSummary,
    line_number: int,
) -> SubsystemEventsSummary:
    payload = subsystem_event.as_event_payload()
    payload["line_number"] = line_number
    event = artifacts.append_event("subsystem_event", **payload)
    records.append({"ts": event["ts"], **payload})
    return _update_subsystem_events_summary(summary, subsystem_event, event["ts"])


def _append_payload_observation(
    artifacts: RunArtifacts,
    observation: PayloadObservation,
    records: list[dict[str, object]],
    summary: PayloadObservationsSummary,
    *,
    line_number: int,
) -> PayloadObservationsSummary:
    reason = observation.malformed_reason
    if reason is not None:
        examples = summary.malformed_examples
        if len(examples) < 5:
            metadata: dict[str, str] = {}
            example = {
                "ts": format_timestamp(utc_now()),
                "line_number": line_number,
                "reason": reason,
                "metadata": metadata,
                "truncated": False,
            }
            for key in (
                "channel",
                "encoding",
                "encrypted",
                "payload_len",
            ):
                value = (observation.raw_fields or {}).get(key)
                if value is None:
                    continue
                metadata[key] = value[:128]
                if len(value) > 128:
                    example["truncated"] = True
                # Bound the serialized event as well as individual text fields;
                # non-ASCII metadata may expand to six-byte JSON escapes.
                event = {"type": "malformed_payload_observation", **example}
                if len(json.dumps(event, sort_keys=True).encode("utf-8")) > 1024:
                    del metadata[key]
                    example["truncated"] = True
            event = artifacts.append_event("malformed_payload_observation", **example)
            examples = (*examples, event)
        return replace(
            summary,
            malformed_count=summary.malformed_count + 1,
            malformed_by_reason=_increment_counter(summary.malformed_by_reason, reason),
            malformed_examples=examples,
        )

    payload = observation.as_event_payload()
    event = artifacts.append_event("payload_observation", **payload)
    records.append({"ts": event["ts"], **payload})
    by_channel = summary.by_channel
    if observation.channel is not None:
        by_channel = _increment_counter(by_channel, observation.channel)

    by_encoding = summary.by_encoding
    if observation.encoding is not None:
        by_encoding = _increment_counter(by_encoding, observation.encoding)

    return replace(
        summary,
        count=summary.count + 1,
        first_seen=summary.first_seen or event["ts"],
        last_seen=event["ts"],
        by_channel=by_channel,
        by_encoding=by_encoding,
        encrypted_count=summary.encrypted_count
        + (1 if observation.encrypted is True else 0),
        last_observation=payload,
    )


def _append_dev_metrics(
    artifacts: RunArtifacts,
    metrics: DevMetrics,
    records: list[dict[str, object]],
    summary: DevMetricsSummary,
) -> DevMetricsSummary:
    payload = metrics.as_event_payload()
    event = artifacts.append_event("dev_metrics", **payload)
    records.append({"ts": event["ts"], **payload})
    return DevMetricsSummary(
        count=summary.count + 1,
        first_seen=summary.first_seen or event["ts"],
        last_seen=event["ts"],
        last_metrics=payload,
        max_boot=_max_optional(summary.max_boot, metrics.boot),
        min_uptime_sec=_min_optional(summary.min_uptime_sec, metrics.uptime_sec),
        max_uptime_sec=_max_optional(summary.max_uptime_sec, metrics.uptime_sec),
        min_rssi=_min_optional(summary.min_rssi, metrics.rssi),
        max_rssi=_max_optional(summary.max_rssi, metrics.rssi),
        max_errors=_max_error_counters(summary.max_errors, metrics),
    )


def _append_upload_event(
    artifacts: RunArtifacts,
    upload_event: UploadEvent,
    upload_stats: UploadStats,
) -> None:
    payload = upload_event.as_event_payload()
    artifacts.append_event("upload_event", **payload)
    upload_stats.append(upload_event)


def _build_progress(
    *,
    now: float,
    started_at: float,
    duration_seconds: int,
    last_line_elapsed_seconds: float | None,
    lines_read: int,
    bytes_read: int,
    metrics_summary: DevMetricsSummary,
    keyword_alerts_count: int,
    sensor_series: SensorSampleSeries,
    complete: bool = False,
    structured_events_count: int = 0,
    first_byte_elapsed_seconds: float | None = None,
    wifi_observed_elapsed_seconds: float | None = None,
) -> SerialLogProgress:
    elapsed_seconds = max(0.0, now - started_at)
    if last_line_elapsed_seconds is None:
        current_silence_seconds = elapsed_seconds
    else:
        current_silence_seconds = max(0.0, elapsed_seconds - last_line_elapsed_seconds)

    return SerialLogProgress(
        elapsed_seconds=elapsed_seconds,
        duration_seconds=duration_seconds,
        current_silence_seconds=current_silence_seconds,
        lines_read=lines_read,
        bytes_read=bytes_read,
        dev_metrics_count=metrics_summary.count,
        keyword_alerts_count=keyword_alerts_count,
        sensor_samples_count=sensor_series.count(),
        complete=complete,
        structured_events_count=structured_events_count,
        first_byte_elapsed_seconds=first_byte_elapsed_seconds,
        wifi_state=(metrics_summary.last_metrics or {}).get("wifi_state"),
        wifi_observed_elapsed_seconds=wifi_observed_elapsed_seconds,
    )


class SerialSettingsError(ValueError):
    """A declared profile mismatch stops capture without a sensor-defect verdict."""

    def __init__(self, details: dict):
        self.details = details
        error = details["sensor_observations"]["profile_error"]
        super().__init__(
            f"UART settings {error['reason']} for {error['sensor']}; "
            "select/correct the expected firmware profile before capture"
        )


def capture_raw_serial(
    serial_port: SerialReader,
    artifacts: RunArtifacts,
    duration_seconds: int,
    *,
    clock: Callable[[], float] = time.monotonic,
    mirror_lines_to_events: bool = False,
    progress_callback: Callable[[SerialLogProgress], None] | None = None,
    progress_interval_seconds: float = 1.0,
    expected_device_id: str | None = None,
    observation_settings: dict | None = None,
    observation_rules: dict | None = None,
    observation_activity_only: tuple[str, ...] = (),
    sound: SoundCheck | None = None,
) -> SerialLogStats:
    """Capture raw serial output until the requested duration elapses.

    Every received byte is appended to ``serial.log``. Decoded lines are also
    parsed only after LF, for keyword alerts, health telemetry, and sensor samples;
    those structured observations are written to ``events.jsonl`` or
    ``samples.jsonl`` as appropriate.

    :param serial_port: Object with a ``readline`` method returning bytes.
    :param artifacts: Run artifact paths and writers.
    :param duration_seconds: Capture duration in seconds.
    :param clock: Monotonic clock function, injectable for tests.
    :param mirror_lines_to_events: Also mirror decoded serial lines to
        ``events.jsonl`` when raw line-level events are needed.
    :param progress_callback: Optional receiver for live progress updates.
    :param progress_interval_seconds: Minimum interval between progress
        updates.
    :returns: Aggregated counters and parsed observations for rule evaluation.
    """

    started_at = clock()
    capture_started_at = format_timestamp(utc_now())
    deadline = started_at + duration_seconds
    next_progress_at = started_at
    lines_read = 0
    pending = bytearray()
    discarding_line = False
    bytes_read = 0
    first_line_elapsed_seconds: float | None = None
    last_line_elapsed_seconds: float | None = None
    max_interline_gap_seconds: float | None = None
    metrics_summary = DevMetricsSummary()
    metrics_records: list[dict[str, object]] = []
    boot_events_summary = BootEventsSummary()
    boot_event_records: list[dict[str, object]] = []
    build_events_summary = BuildEventsSummary()
    build_event_records: list[dict[str, object]] = []
    subsystem_events_summary = SubsystemEventsSummary()
    subsystem_event_records: list[dict[str, object]] = []
    sd = SDDiagnostics()
    payload_observations_summary = PayloadObservationsSummary()
    payload_observation_records: list[dict[str, object]] = []
    keyword_alerts: list[dict[str, str]] = []
    sensor_series = SensorSampleSeries()
    observation_tracker = SensorObservationTracker(
        capture_started_at=datetime.fromisoformat(capture_started_at),
        expected_settings=observation_settings,
        profile_rules=observation_rules or {},
        activity_only=observation_activity_only,
        sound=sound,
    )
    upload_stats = UploadStats()
    serial_device_ids: list[str] = []
    structured_events_count = 0
    wifi_observed_elapsed_seconds: float | None = None

    def emit_progress(now: float, *, complete: bool = False) -> None:
        nonlocal next_progress_at
        if progress_callback is None or (not complete and now < next_progress_at):
            return
        next_progress_at = now + progress_interval_seconds
        progress_callback(
            _build_progress(
                now=now,
                started_at=started_at,
                duration_seconds=duration_seconds,
                last_line_elapsed_seconds=last_line_elapsed_seconds,
                lines_read=lines_read,
                bytes_read=bytes_read,
                metrics_summary=metrics_summary,
                keyword_alerts_count=len(keyword_alerts),
                sensor_series=sensor_series,
                complete=complete,
                structured_events_count=structured_events_count,
                first_byte_elapsed_seconds=first_line_elapsed_seconds,
                wifi_observed_elapsed_seconds=wifi_observed_elapsed_seconds,
            )
        )

    read_error = None
    with artifacts.serial_log.open("ab") as raw_log, artifacts.capture_jsonl():
        while (now := clock()) < deadline:
            try:
                chunk = serial_port.readline(MAX_SERIAL_LINE_BYTES + 1)
            except SerialException as exc:
                if not artifacts.mode:
                    raise
                # Preserve observed failures for the interrupted slot.
                read_error = str(exc)
                break
            now = clock()
            if not chunk:
                emit_progress(now)
                continue

            raw_log.write(chunk)
            raw_log.flush()
            bytes_read += len(chunk)
            line_elapsed_seconds = max(0.0, now - started_at)
            if first_line_elapsed_seconds is None:
                first_line_elapsed_seconds = line_elapsed_seconds
            if last_line_elapsed_seconds is not None:
                gap_seconds = max(0.0, line_elapsed_seconds - last_line_elapsed_seconds)
                max_interline_gap_seconds = _max_optional(
                    max_interline_gap_seconds,
                    gap_seconds,
                )
            last_line_elapsed_seconds = line_elapsed_seconds

            if (
                not discarding_line
                and len(pending) + len(chunk) > MAX_SERIAL_LINE_BYTES
            ):
                pending.clear()
                discarding_line = True
                observation_tracker.issues["line_too_long"] += 1
                artifacts.append_event(
                    "serial_line_too_long", line_number=lines_read + 1
                )
            if not chunk.endswith(b"\n"):
                if not discarding_line:
                    pending.extend(chunk)
                emit_progress(now)
                continue

            lines_read += 1
            if discarding_line:
                discarding_line = False
                emit_progress(now)
                continue
            if pending:
                pending.extend(chunk)
                decoded_line = _decode_serial_line(pending)
                pending.clear()
            else:
                decoded_line = _decode_serial_line(chunk)
            if mirror_lines_to_events:
                artifacts.append_event("serial_line", line=decoded_line)

            boot_event = parse_boot_event(decoded_line)
            if boot_event is not None:
                boot_events_summary = _append_boot_event(
                    artifacts,
                    boot_event,
                    boot_event_records,
                    boot_events_summary,
                )

            build_event = parse_build_event(decoded_line)
            if build_event is not None:
                build_events_summary = _append_build_event(
                    artifacts,
                    build_event,
                    build_event_records,
                    build_events_summary,
                )
                if artifacts.mode and build_event.profile not in (None, "debug"):
                    break

            subsystem_event = parse_subsystem_event(decoded_line)
            if subsystem_event is not None:
                subsystem_events_summary = _append_subsystem_event(
                    artifacts,
                    subsystem_event,
                    subsystem_event_records,
                    subsystem_events_summary,
                    lines_read,
                )
                if (
                    subsystem_event.subsystem == "sd"
                    and subsystem_event.level == "error"
                ):
                    sd.errors += 1
                    sd.last_error_line = lines_read
                    sd.last_error_reason = subsystem_event.reason
                elif sensor := verified_csv_sensor(subsystem_event.line):
                    sd.csv_verified[sensor] = sd.csv_verified.get(sensor, 0) + 1

            sd_event = parse_sd_diagnostic(decoded_line)
            if sd_event is not None:
                artifacts.append_event(
                    "sd_diagnostic", line_number=lines_read, **sd_event
                )
                if sd_event["action"] == "csv_write":
                    sd.csv_writes += 1
                    sd.last_csv_line = lines_read
                elif sd_event["action"] == "csv_failure_delta":
                    sd.reported_write_failures += sd_event["count"]
                elif sd_event["action"] == "mount":
                    sd.mounts += 1
                elif sd_event["action"] == "remount":
                    sd.remount_attempts += 1
                elif sd_event["action"] == "command_error":
                    sd.command_errors += 1
                    if sd.first_command_error_line is None:
                        sd.first_command_error_line = lines_read

            serial_device_id = parse_identity_from_serial_line(decoded_line)
            if (
                serial_device_id is not None
                and serial_device_id not in serial_device_ids
            ):
                serial_device_ids.append(serial_device_id)
                artifacts.append_event(
                    "device_identity_observed",
                    source="serial_log",
                    device_id=serial_device_id,
                )

            if (
                expected_device_id is not None
                and serial_device_id is not None
                and serial_device_id != expected_device_id
            ):
                raise SerialIdentityError(
                    f"Expected MAC {expected_device_id}, "
                    f"UART reports {serial_device_id}",
                    uart_id=serial_device_id,
                )

            keyword_alerts.extend(
                _append_keyword_alerts(
                    artifacts,
                    detect_keyword_alerts(decoded_line),
                )
            )
            payload_observation = parse_payload_observation(decoded_line)
            if payload_observation is not None:
                payload_observations_summary = _append_payload_observation(
                    artifacts,
                    payload_observation,
                    payload_observation_records,
                    payload_observations_summary,
                    line_number=lines_read,
                )

            observation, sensor_samples = observation_tracker.feed(
                decoded_line, utc_now()
            )
            if observation_tracker.selected:
                if observation is not None:
                    artifacts.append_event("sensor_observation", **observation)
                    if observation_tracker.profile_error:
                        raise SerialSettingsError(
                            {
                                "sensor_observations": observation_tracker.as_dict(),
                                "firmware_build": build_events_summary.as_dict(),
                                "build_event_records": list(build_event_records),
                                "serial_lines_read": lines_read,
                                "serial_bytes_read": bytes_read,
                                "serial_capture_started_at": capture_started_at,
                            }
                        )
                    observed_id = observation.get("device_id")
                    if observed_id is not None:
                        observed_id = str(observed_id).upper()
                        if (
                            expected_device_id is not None
                            and observed_id != expected_device_id
                        ):
                            raise SerialIdentityError(
                                f"Expected MAC {expected_device_id}, "
                                f"UART reports {observed_id}",
                                uart_id=observed_id,
                            )
                        if observed_id not in serial_device_ids:
                            serial_device_ids.append(observed_id)
            for sample in sensor_samples:
                sensor_series.append(artifacts.append_sample(sample))
            upload_event = parse_upload_event(decoded_line)
            if upload_event is not None:
                _append_upload_event(artifacts, upload_event, upload_stats)

            metrics = parse_health_line(decoded_line)
            if metrics is not None:
                wifi_observed_elapsed_seconds = line_elapsed_seconds
                metrics_summary = _append_dev_metrics(
                    artifacts,
                    metrics,
                    metrics_records,
                    metrics_summary,
                )

            if any(
                item is not None
                for item in (
                    boot_event,
                    build_event,
                    subsystem_event,
                    sd_event,
                    payload_observation,
                    upload_event,
                    metrics,
                )
            ):
                structured_events_count += 1
            emit_progress(now)

    if read_error is None and now >= deadline:
        emit_progress(clock(), complete=True)

    return SerialLogStats(
        read_error=read_error,
        capture_elapsed_seconds=now - started_at,
        lines_read=lines_read,
        bytes_read=bytes_read,
        capture_started_at=capture_started_at,
        first_line_elapsed_seconds=first_line_elapsed_seconds,
        last_line_elapsed_seconds=last_line_elapsed_seconds,
        max_interline_gap_seconds=max_interline_gap_seconds,
        dev_metrics=metrics_summary,
        dev_metrics_records=tuple(metrics_records),
        boot_events=boot_events_summary,
        boot_event_records=tuple(boot_event_records),
        build_events=build_events_summary,
        build_event_records=tuple(build_event_records),
        subsystem_events=subsystem_events_summary,
        subsystem_event_records=tuple(subsystem_event_records),
        sd_diagnostics=sd.as_dict(),
        payload_observations=payload_observations_summary,
        payload_observation_records=tuple(payload_observation_records),
        keyword_alerts_count=len(keyword_alerts),
        keyword_alerts=tuple(keyword_alerts),
        sensor_samples_count=sensor_series.count(),
        sensor_series=sensor_series,
        upload_stats=upload_stats,
        serial_device_ids=tuple(serial_device_ids),
        sensor_observations=observation_tracker.as_dict(utc_now()),
    )
