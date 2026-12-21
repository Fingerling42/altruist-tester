"""Operator actions for one capture. Shipping requires separate final checks."""

from datetime import datetime
from typing import Any

from altruist_tester.config import PRODUCTION_REPEAT_SECONDS
from altruist_tester.parsers.build_events import commit_id
from altruist_tester.sensor_contract import METRICS, VOC_ESTIMATES, metric_channel
from altruist_tester.serial_logger import SerialLogStats


def startup_evidence(stats: SerialLogStats, startup_window_seconds: int) -> dict:
    """Correlate the one-time BOOT with HEALTH independently of repeatable BUILD."""
    boots = stats.boot_event_records
    health = stats.dev_metrics_records
    boot = boots[0] if boots else {}
    first = health[0] if health else {}
    uptime = first.get("uptime_sec")
    keys = ("boot", "reset_reason", "reset_code")
    evidence = {k: boot.get(k) for k in keys}
    if not boots:
        status = "boot_missing"
    elif len(boots) != 1 or any(
        row.get(k) is not None and boot.get(k) is not None and row[k] != boot[k]
        for row in health
        for k in keys
    ):
        status = "conflict"
    elif (
        not stats.capture_started_at
        or type(uptime) is not int
        or uptime < 0
        or any(first.get(k) is None or boot.get(k) is None for k in keys)
        or not boot.get("ts")
        or not first.get("ts")
    ):
        status = "incomplete"
    else:
        start = datetime.fromisoformat(stats.capture_started_at)
        boot_at = datetime.fromisoformat(boot["ts"])
        health_at = datetime.fromisoformat(first["ts"])
        elapsed = (health_at - start).total_seconds()
        evidence["boot_elapsed_sec"] = (boot_at - start).total_seconds()
        evidence["first_health_elapsed_sec"] = elapsed
        # HEALTH uptime is truncated to whole seconds.
        if (
            not start <= boot_at <= health_at
            or (health_at - boot_at).total_seconds() >= uptime + 1
        ):
            status = "conflict"
        elif (
            evidence["boot_elapsed_sec"] > startup_window_seconds
            or uptime - elapsed >= startup_window_seconds
        ):
            status = "late"
        elif boot["reset_reason"] == "power_on_reset" and boot["reset_code"] == 1:
            status = "power_on"
        else:
            status = "reset"
    if len(boots) <= 1 and len({row.get("boot") for row in health}) == 1:
        offsets = [
            int(datetime.fromisoformat(row["ts"]).timestamp()) - row["unix_s"]
            for row in health
            if row.get("unix_s") is not None and row.get("ts")
        ]
        if offsets:
            evidence["host_minus_device_s"] = dict(
                count=len(offsets),
                first=offsets[0],
                last=offsets[-1],
                min=min(offsets),
                max=max(offsets),
            )
    return {"status": status, "first_uptime_sec": uptime, **evidence}


def decision(mode: str, result: str, reason: str, action: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "decision": result,
        "reason": reason,
        "action": action,
        "shipment_authorized": False,
    }


def confirmed_failure(f: dict[str, Any]) -> bool:
    """Evidence independent of whether the capture ran to completion."""
    code = f["code"]
    return f["severity"] == "fail" and (
        f["rule"]
        in {
            "keyword_alerts",
            "runtime_counters",
            "sensor_ranges",
            "sensor_flatlines",
            "urban_pm",
        }
        or code
        in {
            "SENSOR_ERROR_BUDGET",
            "SENSOR_OBSERVATION_REBOOT",
            "SENSOR_NOISE_RATE",
        }
        or code.startswith(("SUBSYSTEM_SD_", "SUBSYSTEM_SENSOR_"))
    )


def _upload_action(details: dict, finding: dict) -> str | None:
    if finding.get("code") == "LEGACY_ATTEMPT_MISSING":
        return "Check Legacy JSON/CSV sending, Wi-Fi, time and server selection"
    if finding.get("code") == "CPS_ACCEPTANCE_MISSING":
        return "Check CPS attempts, HTTP responses, time and endpoint authorization"
    channels = details.get("upload_health", {}).get("channels", {})
    if finding.get("rule") != "upload_health" and finding.get("code") not in {
        "LOG_CONTRACT_DATALOG_UPLOAD_MISSING",
        "LOG_CONTRACT_CONNECTIVITY_UPLOAD_MISSING",
    }:
        return None
    actions = []
    for name, check in (
        ("connectivity", "Map routes, clocks and service"),
        ("datalog", "datalog account, RWS subscription and RPC results"),
    ):
        channel = channels.get(name, {})
        if channel.get("status") in {"warn", "fail"}:
            counts = (
                f"{channel['successes']}/{channel['attempts']} succeeded"
                if channel["attempts"]
                else "no attempts observed"
            )
            actions.append(f"{check} ({counts})")
    return "Check " + " and ".join(actions) if actions else None


def confirmed_recovery(incident: dict, recovery: dict) -> bool:
    """Match every affected channel to one physical cycle and its recovery."""
    sensor = incident["sensor"]
    names = incident["channels"]
    if (
        sensor not in METRICS
        or sensor == "ICS43434"
        or type(incident["cycle_seq"]) is not int
        or incident["cycle_seq"] < 1
        or incident["seq"] != 1
        or type(incident["at_ms"]) is not int
        or incident["at_ms"] < 0
        or not isinstance(names, list)
        or not names
        or len(set(names)) != len(names)
        or not set(names) <= {metric_channel(sensor, m) for m in METRICS[sensor]}
    ):
        return False
    channels = {f"{sensor}.{name}" for name in names}
    return channels == recovery.keys() and all(
        row["failed"] == 1
        and row["missing_reasons"] == 0
        and row["reasons"] == [incident["reason"]]
        and row["last_failed_ms"] == incident["at_ms"]
        and row["recovered_ms"] is not None
        and row["recovered_ms"] > incident["at_ms"]
        and (row["timely_streak"] or 0) >= 3
        for row in recovery.values()
    )


def _single_recovered_cycle(details: dict) -> dict | None:
    """Only warnings attributable to one journaled acquisition may share a retry."""
    observations = details["sensor_observations"]
    records = [
        (snapshot["sensor"], record)
        for snapshot in observations["sensors"]
        for record in snapshot["failures"]["recent"]
    ]
    if len(records) != 1 or details["verdict"] != "WARN":
        return None
    sensor, record = records[0]
    incident = {"sensor": sensor, **record}
    if not confirmed_recovery(incident, details["measurement_coverage"]["recovery"]):
        return None
    states = observations["acceptance"]["sensors"]
    if any(
        channel.get("unattributed_error")
        for state in states
        for channel in state["channels"].values()
    ):
        return None
    state = next(s for s in states if s["sensor"] == sensor)
    allowed = {
        "SENSOR_READ_ERROR_OBSERVED",
        "SENSOR_READ_RECOVERED",
        f"SUBSYSTEM_SENSOR_{record['reason'].upper()}_WARN",
    }
    for row in details["sensor_cadence"]["findings"]:
        metric = row["metric"]
        if (
            row["sensor"] != sensor
            or metric_channel(sensor, metric) not in record["channels"]
        ):
            continue
        timing = state["metrics"][metric]
        if (
            row["status"] == "warn"
            and row["samples_count"] >= 3
            and not timing["unobserved_intervals"]
            and not timing.get("independent_gap")
            and timing["first_wait_seconds"] < row["warn_after_seconds"]
            and row["tail_gap_seconds"] is not None
            and row["tail_gap_seconds"] < row["warn_after_seconds"]
        ):
            allowed.add(f"SENSOR_CADENCE_{sensor.upper()}_{metric.upper()}_WARN")
    codes = {f["code"] for f in details["findings"]}
    if "SENSOR_READ_RECOVERED" not in codes or not codes <= allowed:
        return None
    return incident


def production_repeat(previous: dict, current: dict, duration_seconds: int) -> dict:
    """Apply the linked slot decision without changing either capture's findings."""
    choice = current["acceptance"]
    prior = previous["acceptance"]
    if choice["decision"] == "FAIL" or choice["reason"] == "IDENTITY_CONFLICT":
        return choice
    if prior["decision"] in ("FAIL", "HOLD"):
        if choice["decision"] == "HOLD":
            return choice
        # A later retry sees only its immediate predecessor.
        return decision(
            "production",
            "HOLD",
            "PRIOR_BLOCKER",
            "Review the previous hold or failure before proceeding",
        )
    if prior["reason"] != "SENSOR_RECOVERY_RETEST":
        return choice

    earlier = previous["measurement_coverage"]["recovery"]
    later = (current.get("measurement_coverage") or {}).get("recovery") or {}
    if earlier.keys() & later.keys():
        return decision(
            "production",
            "FAIL",
            "SENSOR_FAILURE_REPEATED",
            "Isolate the unit. The same sensor channel failed again",
        )
    if later:
        return decision(
            "production",
            "HOLD",
            "MULTIPLE_SENSOR_INCIDENTS",
            "Review both sensor incidents before proceeding",
        )
    if choice["decision"] == "HOLD":
        return choice

    elapsed = current.get("capture_elapsed_seconds")
    if (
        choice["decision"] != "PASS"
        or duration_seconds != PRODUCTION_REPEAT_SECONDS
        or not isinstance(elapsed, (int, float))
        or not PRODUCTION_REPEAT_SECONDS <= elapsed < float("inf")
        or current.get("findings_count") != 0
        or (current.get("startup") or {}).get("status") != "power_on"
    ):
        return decision(
            "production",
            "HOLD",
            "SENSOR_RETEST_INCOMPLETE",
            "Review this attempt and link a 90 min repeat to the original incident",
        )
    return decision(
        "production",
        "PASS",
        "SENSOR_RECOVERY_CLEARED",
        "Sensor incident closed. Check other holds and final release",
    )


def assess_capture(
    mode: str, model: str, expected_mac: str, details: dict[str, Any]
) -> dict[str, Any]:
    """Use structured evidence, preserving the original findings and exit status."""
    identity = details["device_identity"]
    observations = details["sensor_observations"]
    build = details["firmware_build"].get("last_build_event") or {}
    findings = details["findings"]
    failed = [f for f in findings if f["severity"] == "fail"]
    codes = {f["code"] for f in findings}
    ids = set(identity.get("serial_log_device_ids", []))
    if (
        identity.get("conflicts")
        or identity.get("usb_device_id") != expected_mac
        or ids - {expected_mac}
        or "SENSOR_OBSERVATION_IDENTITY_CONFLICT" in codes
        or build.get("model") not in (None, model)
        or any(
            s["model"] != model or s["device_id"].upper() != expected_mac
            for s in observations.get("sensors", [])
        )
    ):
        return decision(mode, "HOLD", "IDENTITY_CONFLICT", "Check slot, MAC and model")

    # Probe-only firmware cannot establish a failed measurement rate for
    # that channel. Keep the technical verdict and every independent failure.
    probe_mismatch = "SENSOR_ACTIVITY_ONLY_NOT_ENABLED" in codes
    if probe_mismatch:
        unsupported = (
            ("SENSOR_NOISE_RATE", "SENSOR_NOISE_GAP")
            if model == "urban"
            else ("SENSOR_CADENCE_BME680_GAS_", "SENSOR_CADENCE_BME680_VOC_")
        )
        failed = [f for f in failed if not f["code"].startswith(unsupported)]

    # A damaged frame cannot erase an independent device failure.
    for f in failed:
        if confirmed_failure(f) or f["code"] in {
            "SENSOR_READ_UNRECOVERED",
            "SENSOR_METRIC_UNRECOVERED",
        }:
            action = "Isolate device and inspect the failure"
            if f["code"] in {
                "SENSOR_ERROR_BUDGET",
                "SENSOR_READ_UNRECOVERED",
                "SENSOR_METRIC_UNRECOVERED",
            }:
                reasons = {
                    reason
                    for sensor in observations.get("acceptance", {}).get("sensors", [])
                    for reason in sensor.get("failure_reasons", [])
                }
                if reasons == {"missing_debug_metric"}:
                    action = (
                        "Check missing firmware debug metrics and repeat the capture"
                    )
                elif reasons == {"invalid_numeric"}:
                    action = "Check sensor values and firmware debug fields"
            return decision(mode, "FAIL", f["code"], action)
    if probe_mismatch and not any(f["rule"] == "sensor_cadence" for f in failed):
        return decision(
            mode,
            "HOLD",
            "SENSOR_ACTIVITY_ONLY_NOT_ENABLED",
            "Check profile and firmware. Only activity probes are available",
        )
    if details.get("capture_interrupted"):
        return decision(
            mode, "RETEST", "serial_capture_failed", "Check USB and repeat this slot"
        )

    if not build and not observations.get("selected") and details["serial_lines_read"]:
        return decision(
            mode,
            "HOLD",
            "PROFILE_UNCONFIRMED",
            "Request BUILD and verify debug firmware",
        )
    for f in findings:
        code = f["code"]
        if (
            f["rule"] == "serial_silence"
            or code.startswith("SENSOR_OBSERVATION_")
            or code
            in {"LOG_CONTRACT_HEALTH_MISSING", "LOG_CONTRACT_SENSOR_SAMPLES_MISSING"}
        ):
            return decision(
                mode, "RETEST", code, "Check USB and capture a fresh window"
            )
    if observations.get("missed_snapshots"):
        return decision(
            mode, "RETEST", "SNAPSHOT_GAP", "Check USB and repeat this slot"
        )
    if (
        not ids
        or not build.get("model")
        or build.get("profile") != "debug"
        or commit_id(build.get("commit")) is None
    ):
        return decision(
            mode, "HOLD", "BUILD_OR_ID_MISSING", "Confirm MAC and request debug BUILD"
        )
    gas = details.get("measurement_coverage", {}).get("gas_readings", {})
    # A late first calculation is distinct from losing an established series.
    deferred = set()
    initial_wait = gas.get("initial_wait") and not gas["unavailable"]
    if model == "insight" and initial_wait:
        deferred = {
            f"SENSOR_CADENCE_BME680_{row['metric'].upper()}_FAIL"
            for row in details.get("sensor_cadence", {}).get("findings", [])
            if row["sensor"] == "BME680"
            and row["metric"] in VOC_ESTIMATES
            and row["status"] == "fail"
            and row["max_gap_seconds"] < row["fail_after_seconds"]
        }
    for f in failed:
        if f["code"] in deferred:
            continue
        if f["rule"] == "sensor_cadence" or f["code"] == "SENSOR_NOISE_GAP":
            return decision(
                mode, "FAIL", f["code"], "Inspect sensor timing and recovery"
            )
    if deferred:
        return decision(
            mode,
            "HOLD",
            "VOC_INITIAL_WAIT",
            "Check BME680 warmup or cooling and repeat with fresh VOC calculations",
        )
    if failed:
        first = failed[0]
        if first["rule"] == "sensor_presence" or first["code"] in {
            "SENSOR_ACTIVITY_MISSING",
            "SENSOR_ACTIVITY_UNCONFIRMED",
        }:
            return decision(
                mode,
                "RETEST",
                first["code"],
                "Check sensor activity and repeat this slot",
            )
        return decision(
            mode,
            "HOLD",
            first["code"],
            _upload_action(details, first)
            or "Review the failed check and its prerequisites",
        )
    sd = details.get("sd_diagnostics", {})
    if sd.get("reported_write_failures"):
        return decision(
            mode,
            "HOLD",
            "SD_WRITE_FAILURE_REPORTED",
            "Check SD write failure counters and verify the affected files",
        )
    if sd.get("command_errors"):
        return decision(
            mode, "HOLD", "SD_COMMAND_ERROR", "Check card and verify file contents"
        )
    for reason in (
        "EPD_RETRY_TIMEOUT",
        "EPD_STUCK",
        "BUSY_TIMEOUT",
        "EPD_RETRY_BUSY_RELEASED",
    ):
        code = f"SUBSYSTEM_DISPLAY_{reason}_WARN"
        if code in codes:
            return decision(
                mode,
                "HOLD",
                code,
                "Full refresh retry timed out. Inspect display and repeat the check"
                if reason == "EPD_RETRY_TIMEOUT"
                else "Visually check display refresh after BUSY timeout",
            )
    if observations.get("activity_only"):
        probe = observations.get("gas_probe")
        if probe and probe["status"] in {"invalid", "stale", "valid_after_error"}:
            return decision(
                mode,
                "HOLD",
                "GAS_PROBE_REVIEW",
                "Inspect BME680 gas resistance, heater and validity flags",
            )
        return decision(
            mode,
            "HOLD",
            "SENSOR_ACTIVITY_ONLY",
            "Verify full measurements before release",
        )
    incident = None
    if mode == "production" and details.get("measurement_coverage", {}).get("recovery"):
        incident = _single_recovered_cycle(details)
        if incident is None:
            return decision(
                mode,
                "HOLD",
                "SENSOR_RECOVERY_REVIEW",
                "Check every failed cycle, recovery evidence and independent findings",
            )
    if not incident and (findings or details["verdict"] != "PASS_CANDIDATE"):
        for f in findings:
            if f["rule"] == "sensor_cadence" or f["code"] in {
                "SENSOR_NOISE_COVERAGE",
                "SENSOR_ERROR_COVERAGE",
            }:
                return decision(
                    mode, "RETEST", f["code"], "Repeat with a longer capture window"
                )
        # No warnings have been approved for automatic acceptance.
        return decision(
            mode,
            "HOLD",
            findings[0]["code"] if findings else "REVIEW",
            _upload_action(details, findings[0] if findings else {})
            or "Review remaining findings",
        )
    sound = details.get("measurement_coverage", {}).get("sound")
    if sound is not None and sound["status"] != "observed":
        if sound["status"] == "incomplete":
            return decision(
                mode,
                "RETEST",
                "SOUND_INCOMPLETE",
                "Check debug interval levels, timing and USB. Repeat the sound check",
            )
        return decision(
            mode,
            "HOLD",
            "SOUND_RESPONSE_UNCONFIRMED",
            "Check background, speaker and microphone opening. Repeat the sound check",
        )
    if model == "insight" and gas.get("valid", 0) < 3:
        return decision(
            mode,
            "HOLD",
            "GAS_EVIDENCE_INCOMPLETE",
            "Verify the driver, heater flags and three fresh gas readings",
        )
    if (
        model == "insight"
        and gas.get("updated", 0) < 3
        and not (mode in {"quick", "production"} and initial_wait)
    ):
        return decision(
            mode,
            "HOLD",
            "GAS_EVIDENCE_INCOMPLETE",
            "Check debug gas flags and capture at least three fresh VOC calculations",
        )
    if mode == "production":
        if build.get("channel") not in {"stable", "testing"}:
            return decision(
                mode,
                "HOLD",
                "BUILD_CHANNEL_UNCONFIRMED",
                "Confirm stable or testing debug BUILD",
            )
        if details.get("startup", {}).get("status") != "power_on":
            return decision(
                mode,
                "RETEST",
                "POWER_ON_UNCONFIRMED",
                "Capture BOOT and HEALTH from a fresh power-on",
            )
    if incident:
        result = decision(
            mode,
            "RETEST",
            "SENSOR_RECOVERY_RETEST",
            f"{incident['sensor']} cycle {incident['cycle_seq']} recovered. "
            "Repeat production for 90 min on this unit from power-on",
        )
        result["sensor_incident"] = incident
        return result
    return decision(
        mode,
        "PASS",
        "CAPTURE_COMPLETE",
        "Run production before release"
        if mode == "quick"
        else "Proceed to separate final checks",
    )
