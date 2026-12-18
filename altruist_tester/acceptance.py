"""Operator actions for one capture. Shipping requires separate final checks."""

from typing import Any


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
            return decision(
                mode, "FAIL", f["code"], "Isolate device and inspect the failure"
            )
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
        or build.get("commit") in (None, "", "unknown")
    ):
        return decision(
            mode, "HOLD", "BUILD_OR_ID_MISSING", "Confirm MAC and request debug BUILD"
        )
    for f in failed:
        if f["rule"] == "sensor_cadence" or f["code"] == "SENSOR_NOISE_GAP":
            return decision(
                mode, "FAIL", f["code"], "Inspect sensor timing and recovery"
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
            mode, "HOLD", first["code"], "Review the failed check and its prerequisites"
        )
    if details.get("sd_diagnostics", {}).get("command_errors"):
        return decision(
            mode, "HOLD", "SD_COMMAND_ERROR", "Check card and verify file contents"
        )
    if "SUBSYSTEM_DISPLAY_EPD_STUCK_WARN" in codes:
        return decision(
            mode,
            "HOLD",
            "SUBSYSTEM_DISPLAY_EPD_STUCK_WARN",
            "Visually check display refresh after BUSY timeout",
        )
    if observations.get("activity_only"):
        gas = observations.get("gas_probe")
        if gas and gas["status"] in {"invalid", "stale", "valid_after_error"}:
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
    for f in findings:
        if f["rule"] == "sensor_cadence" or f["code"] in {
            "SENSOR_NOISE_COVERAGE",
            "SENSOR_ERROR_COVERAGE",
        }:
            return decision(
                mode, "RETEST", f["code"], "Repeat with a longer capture window"
            )
    if findings or details["verdict"] != "PASS_CANDIDATE":
        # No warnings have been approved for automatic acceptance.
        return decision(
            mode,
            "HOLD",
            findings[0]["code"] if findings else "REVIEW",
            "Review remaining findings",
        )
    return decision(
        mode,
        "PASS",
        "CAPTURE_COMPLETE",
        "Run production before release"
        if mode == "quick"
        else "Proceed to separate final checks",
    )
