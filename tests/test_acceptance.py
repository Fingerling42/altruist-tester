import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import serial
from typer.testing import CliRunner

from altruist_tester.acceptance import assess_capture, startup_evidence
from altruist_tester.cli import app
from altruist_tester.config import ConfigError, capture_window, load_batch_config
from altruist_tester.parsers.upload_events import parse_upload_event
from altruist_tester.ports import SerialPortInfo
from altruist_tester.rules.uploads import MapCheck, check_upload_health
from altruist_tester.serial_logger import SerialLogStats
from altruist_tester.sound import SoundCheck
from altruist_tester.uploads import UploadStats
from tests.cli_helpers import (
    patch_batch_worker_processes,
    plain_output,
    worker_arg,
)

MAC = "010203040506"
PROFILE = Path("configs/urban-activity.example.toml").resolve()


@pytest.mark.parametrize(
    "mode,default,low,high",
    [
        ("quick", 960, 600, 960),
        ("production", 5400, 3600, 5400),
        ("soak", 86400, 86400, 259200),
    ],
)
def test_capture_window(mode, default, low, high):
    assert capture_window(mode, None)[1] == default
    for value in (low, high):
        assert capture_window(mode, str(value))[1] == value
    for value in (low - 1, high + 1):
        with pytest.raises(ConfigError):
            capture_window(mode, str(value))


def capture(*findings):
    return dict(
        device_identity={"usb_device_id": MAC, "serial_log_device_ids": [MAC]},
        firmware_build={
            "last_build_event": {
                "model": "urban",
                "profile": "debug",
                "channel": "stable",
                "commit": "abcdef0",
            }
        },
        serial_lines_read=50,
        startup={
            "status": "power_on",
            "boot": 9,
            "first_uptime_sec": 65,
            "reset_code": 1,
            "reset_reason": "power_on_reset",
        },
        sensor_observations={
            "selected": True,
            "sensors": [{"model": "urban", "device_id": MAC}],
        },
        findings=[dict(severity=s, rule=r, code=c) for s, r, c in findings],
        verdict="FAIL"
        if any(f[0] == "fail" for f in findings)
        else "WARN"
        if findings
        else "PASS_CANDIDATE",
    )


DAMAGE = ("fail", "sensor_observations", "SENSOR_OBSERVATION_INVALID_JSON")
BUDGET = ("fail", "sensor_observations", "SENSOR_ERROR_BUDGET")
CADENCE = ("fail", "sensor_cadence", "SENSOR_CADENCE_BME280_TEMPERATURE_FAIL")


@pytest.mark.parametrize(
    "findings,expected",
    [
        ([], "PASS"),
        ([DAMAGE, CADENCE], "RETEST"),
        ([DAMAGE, BUDGET, CADENCE], "FAIL"),
        ([DAMAGE, ("fail", "keyword_alerts", "PANIC")], "FAIL"),
        ([("fail", "sensor_observations", "SENSOR_OBSERVATION_REBOOT")], "FAIL"),
        ([("fail", "subsystem_health", "SUBSYSTEM_SD_MOUNT_FAILED_FAIL")], "FAIL"),
        (
            [("fail", "subsystem_health", "SUBSYSTEM_SD_CSV_READBACK_FAILED_FAIL")],
            "FAIL",
        ),
        ([CADENCE], "FAIL"),
        ([("warn", "sensor_cadence", "SENSOR_CADENCE_SCD4X_CO2_WARN")], "RETEST"),
        ([("warn", "unknown", "NEW_RULE")], "HOLD"),
        ([("fail", "upload_health", "UPLOAD_NOT_OBSERVED")], "HOLD"),
    ],
)
def test_action_keeps_technical_evidence(findings, expected):
    details = capture(*findings)
    original = json.dumps(details)
    result = assess_capture("production", "urban", MAC, details)
    assert result["decision"] == expected
    assert result["shipment_authorized"] is False
    assert json.dumps(details) == original


@pytest.mark.parametrize("mode", ["quick", "production", "soak"])
def test_mode_never_approves_shipment_or_incomplete_activity(mode):
    details = capture()
    assert not assess_capture(mode, "urban", MAC, details)["shipment_authorized"]
    details["sensor_observations"]["activity_only"] = ["ICS43434.main"]
    assert assess_capture(mode, "urban", MAC, details)["decision"] == "HOLD"
    details["sensor_observations"]["missed_snapshots"] = 1
    assert assess_capture(mode, "urban", MAC, details)["decision"] == "RETEST"


@pytest.mark.parametrize(
    "model,dependent,independent",
    [
        ("urban", ("SENSOR_NOISE_RATE", "SENSOR_NOISE_GAP"), CADENCE),
        (
            "insight",
            (
                "SENSOR_CADENCE_BME680_GAS_RESISTANCE_FAIL",
                "SENSOR_CADENCE_BME680_VOC_PPB_FAIL",
            ),
            ("fail", "sensor_cadence", "SENSOR_CADENCE_BME680_TEMPERATURE_FAIL"),
        ),
    ],
)
def test_probe_only_build_cannot_prove_measurement_failure(
    model, dependent, independent
):
    mismatch = ("fail", "sensor_observations", "SENSOR_ACTIVITY_ONLY_NOT_ENABLED")
    rule = "sensor_observations" if model == "urban" else "sensor_cadence"
    details = capture(
        ("fail", "sensor_presence", "SENSOR_PRESENCE_FAIL"),
        *(("fail", rule, code) for code in dependent),
        mismatch,
    )
    details["firmware_build"]["last_build_event"]["model"] = model
    details["sensor_observations"]["sensors"][0]["model"] = model
    result = assess_capture("production", model, MAC, details)
    assert (result["decision"], result["reason"]) == ("HOLD", mismatch[2])
    assert details["verdict"] == "FAIL"
    details["findings"].append(
        dict(zip(("severity", "rule", "code"), independent, strict=True))
    )
    assert assess_capture("production", model, MAC, details)["reason"] == independent[2]


@pytest.mark.parametrize(
    "reason",
    ["epd_stuck", "busy_timeout", "epd_retry_timeout", "epd_retry_busy_released"],
)
def test_display_timeout_needs_visual_check_even_on_activity_profile(reason):
    code = f"SUBSYSTEM_DISPLAY_{reason.upper()}_WARN"
    details = capture(("warn", "subsystem_health", code))
    details["sensor_observations"]["activity_only"] = ["BME680.gas"]
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    result = assess_capture("quick", "insight", MAC, details)
    assert (result["decision"], result["reason"]) == ("HOLD", code)
    assert "display" in result["action"]


def test_failed_display_retry_remains_visible_after_later_release():
    from altruist_tester.parsers.subsystem_events import parse_subsystem_event
    from altruist_tester.rules.engine import _collect_subsystem_findings
    from altruist_tester.rules.subsystems import check_subsystem_health

    records = []
    for reason in (
        "busy_timeout",
        "epd_stuck",
        "busy_timeout",
        "epd_retry_timeout",
        "busy_timeout",
        "epd_stuck",
        "epd_retry_busy_released",
    ):
        level = "event" if reason == "epd_retry_busy_released" else "error"
        line = f"[SUBSYSTEM] {level} subsystem=display reason={reason}"
        records.append(parse_subsystem_event(line).as_event_payload())
    report = check_subsystem_health(tuple(records))
    assert report.status == "warn"
    findings = _collect_subsystem_findings(report)
    details = capture(*[(f.severity, f.rule, f.code) for f in findings])
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    result = assess_capture("production", "insight", MAC, details)
    assert result["decision"] == "HOLD"
    assert result["reason"] == "SUBSYSTEM_DISPLAY_EPD_RETRY_TIMEOUT_WARN"
    assert "retry" in result["action"]


@pytest.mark.parametrize(
    "status", ["observed", "valid_after_error", "invalid", "stale"]
)
def test_gas_physical_evidence_does_not_authorize_voc(status):
    details = capture()
    details["sensor_observations"]["activity_only"] = ["BME680.gas"]
    details["sensor_observations"]["gas_probe"] = {"status": status}
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    result = assess_capture("production", "insight", MAC, details)
    assert result["decision"] == "HOLD"
    assert result["reason"] == (
        "SENSOR_ACTIVITY_ONLY" if status == "observed" else "GAS_PROBE_REVIEW"
    )


@pytest.mark.parametrize(
    "reasons,hint",
    [
        (["missing_debug_metric"], "missing firmware debug metrics"),
        (["invalid_numeric"], "sensor values and firmware debug fields"),
        (["scd4x_read_timeout"], "Isolate device"),
        (["missing_debug_metric", "scd4x_read_timeout"], "Isolate device"),
    ],
)
def test_sensor_budget_preserves_failure_and_distinguishes_debug_data(reasons, hint):
    details = capture(BUDGET)
    details["sensor_observations"]["acceptance"] = {
        "sensors": [{"sensor": "SCD4x", "failure_reasons": reasons}]
    }
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    result = assess_capture("quick", "insight", MAC, details)
    assert result["decision"] == "FAIL" and result["reason"] == "SENSOR_ERROR_BUDGET"
    assert hint in result["action"]


@pytest.mark.parametrize("mode", ["quick", "production"])
@pytest.mark.parametrize("cycles", [None, 0, 2, 3])
def test_insight_pass_requires_confirmed_gas_cycles(mode, cycles):
    details = capture()
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    if cycles is not None:
        details["measurement_coverage"] = {
            "gas_readings": {"valid": cycles, "updated": cycles}
        }
    result = assess_capture(mode, "insight", MAC, details)
    assert result["decision"] == ("PASS" if cycles == 3 else "HOLD")
    assert not result["shipment_authorized"]


@pytest.mark.parametrize(
    "mode,decision", [("production", "PASS"), ("soak", "HOLD"), ("quick", "PASS")]
)
def test_initial_voc_wait_requires_valid_gas_and_does_not_pass_soak(mode, decision):
    details = capture()
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    gas = dict(
        valid=18, updated=0, warming=17, cooling=1, initial_wait=18, unavailable=0
    )
    details["measurement_coverage"] = {"gas_readings": gas}
    action = assess_capture(mode, "insight", MAC, details)
    assert action["decision"] == decision
    assert not action["shipment_authorized"]
    details["startup"]["status"] = "reset"
    if mode == "production":
        assert (
            assess_capture(mode, "insight", MAC, details)["reason"]
            == "POWER_ON_UNCONFIRMED"
        )
    details["startup"]["status"] = "power_on"
    gas["unavailable"] = 1
    assert assess_capture(mode, "insight", MAC, details)["decision"] == "HOLD"
    gas.update(unavailable=0, initial_wait=0)
    assert assess_capture(mode, "insight", MAC, details)["decision"] == "HOLD"
    gas.update(initial_wait=2, valid=2)
    assert assess_capture(mode, "insight", MAC, details)["decision"] == "HOLD"


@pytest.mark.parametrize(
    "case",
    ["initial", "subsequent", "physical", "gap", "budget", "resistance", "spikes"],
)
@pytest.mark.parametrize("mode", ["quick", "production"])
def test_deferred_first_voc_estimate_does_not_hide_device_failures(case, mode):
    reasons = [("fail", "sensor_cadence", "SENSOR_CADENCE_BME680_VOC_PPB_FAIL")]
    if case == "budget":
        reasons.append(BUDGET)
    elif case in {"resistance", "spikes"}:
        metric = "GAS_RESISTANCE" if case == "resistance" else "VOC_SPIKES_TODAY"
        reasons.append(
            ("fail", "sensor_cadence", f"SENSOR_CADENCE_BME680_{metric}_FAIL")
        )
    details = capture(*reasons)
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    details["firmware_build"]["last_build_event"]["model"] = "insight"
    details["measurement_coverage"] = {
        "gas_readings": {
            "updated": 3,
            "initial_wait": int(case != "subsequent"),
            "unavailable": int(case == "physical"),
        }
    }
    details["sensor_cadence"] = {
        "findings": [
            dict(
                sensor="BME680",
                metric="voc_ppb",
                status="fail",
                max_gap_seconds=900 if case == "gap" else 300,
                fail_after_seconds=900,
            )
        ]
    }
    result = assess_capture(mode, "insight", MAC, details)
    assert result["decision"] == ("HOLD" if case == "initial" else "FAIL")
    if case == "initial":
        assert result["reason"] == "VOC_INITIAL_WAIT"
    assert details["verdict"] == "FAIL"


def test_sd_write_counter_alone_holds_without_hiding_subsystem_failure():
    details = capture()
    details["sd_diagnostics"] = {"reported_write_failures": 1}
    action = assess_capture("quick", "urban", MAC, details)
    assert (action["decision"], action["reason"]) == (
        "HOLD",
        "SD_WRITE_FAILURE_REPORTED",
    )
    for reason in ("CSV_HEADER_READ_FAILED", "CSV_REOPEN_FAILED"):
        details = capture(("fail", "subsystem_health", f"SUBSYSTEM_SD_{reason}_FAIL"))
        details["sd_diagnostics"] = {"reported_write_failures": 1}
        assert assess_capture("quick", "urban", MAC, details)["decision"] == "FAIL"


def test_sd_command_warning_needs_review_even_after_csv_write():
    details = capture()
    details["sd_diagnostics"] = {"command_errors": 1, "csv_writes": 1}
    assert assess_capture("production", "urban", MAC, details)["decision"] == "HOLD"


def test_binding_and_late_build():
    details = capture()
    assert (
        assess_capture("production", "urban", "FFFFFFFFFFFF", details)["decision"]
        == "HOLD"
    )
    assert assess_capture("production", "insight", MAC, details)["decision"] == "HOLD"
    build = details["firmware_build"].pop("last_build_event")
    assert assess_capture("production", "urban", MAC, details)["decision"] == "HOLD"
    details["firmware_build"]["last_build_event"] = build
    assert assess_capture("production", "urban", MAC, details)["decision"] == "PASS"
    details["sensor_observations"]["sensors"][0]["model"] = "insight"
    assert assess_capture("production", "urban", MAC, details)["decision"] == "HOLD"


@pytest.mark.parametrize(
    "case,status",
    [
        ("ok", "power_on"),
        ("usb", "reset"),
        ("no_boot", "boot_missing"),
        ("no_health", "incomplete"),
        ("missing_reason", "incomplete"),
        ("different_boot", "conflict"),
        ("different_code", "conflict"),
        ("two_boots", "conflict"),
        ("impossible_time", "conflict"),
        ("late", "late"),
    ],
)
def test_production_correlates_boot_and_health_even_with_repeated_build(case, status):
    details = capture()
    build = details["firmware_build"]["last_build_event"]
    build["channel"] = "testing"
    boot = dict(
        boot=9, reset_reason="power_on_reset", reset_code=1, ts="2026-01-01T00:00:05Z"
    )
    if case == "usb":
        boot.update(reset_reason="usb_reset_flash_boot", reset_code=11)
    health = dict(boot, ts="2026-01-01T00:01:05Z", uptime_sec=65)
    if case == "different_boot":
        health["boot"] = 10
    elif case == "different_code":
        health["reset_code"] = 4
    elif case == "missing_reason":
        health.pop("reset_reason")
    elif case == "impossible_time":
        health["uptime_sec"] = 59
    elif case == "late":
        health["uptime_sec"] = 665
    stats = SerialLogStats(
        lines_read=12,
        bytes_read=555,
        capture_started_at="2026-01-01T00:00:00Z",
        boot_event_records=()
        if case == "no_boot"
        else (boot, boot)
        if case == "two_boots"
        else (boot,),
        dev_metrics_records=() if case == "no_health" else (health,),
        build_event_records=(build, build),
    )
    details["startup"] = startup_evidence(stats, 600)
    assert details["startup"]["status"] == status
    result = assess_capture("production", "urban", MAC, details)
    assert result["decision"] == ("PASS" if case == "ok" else "RETEST")
    assert assess_capture("quick", "urban", MAC, details)["decision"] == "PASS"
    details["findings"] = capture(BUDGET)["findings"]
    assert assess_capture("production", "urban", MAC, details)["decision"] == "FAIL"


@pytest.mark.parametrize("commit", [None, "unknown", "bad!sha", "123", "a" * 41])
def test_unidentified_build_never_passes_or_clears_a_device_failure(commit):
    from altruist_tester.history import build_commit

    details = capture()
    details["firmware_build"]["last_build_event"]["commit"] = commit
    assert build_commit(details) == "unknown"
    for mode in ("quick", "production", "soak"):
        result = assess_capture(mode, "urban", MAC, details)
        assert (result["decision"], result["reason"]) == ("HOLD", "BUILD_OR_ID_MISSING")
    details["findings"] = capture(BUDGET)["findings"]
    assert assess_capture("production", "urban", MAC, details)["decision"] == "FAIL"


def test_health_clock_discrepancies_stay_separate_from_uptime_and_boot():
    from altruist_tester.artifacts import _startup_line

    records = (
        dict(boot=1, ts="2026-01-01T02:00:15.800+02:00", unix_s=1767225600),
        dict(boot=1, ts="2026-01-01T00:01:00Z", unix_s=None),
        dict(boot=1, ts="2026-01-01T00:02:00Z", unix_s=1767225721),
        dict(boot=1, ts="2026-01-01T00:03:00Z", unix_s=1767225780),
    )
    stats = SerialLogStats(lines_read=4, bytes_read=500, dev_metrics_records=records)
    result = startup_evidence(stats, 600)
    assert result["status"] == "boot_missing"
    assert result["host_minus_device_s"] == dict(
        count=3, first=15, last=0, min=-1, max=15
    )
    assert "range=-1..15 (3 HEALTH)" in _startup_line(result)
    records[-1]["boot"] = 2
    assert "host_minus_device_s" not in startup_evidence(stats, 600)


def test_production_requires_known_channel_even_for_debug():
    details = capture()
    details["firmware_build"]["last_build_event"].pop("channel")
    assert (
        assess_capture("production", "urban", MAC, details)["reason"]
        == "BUILD_CHANNEL_UNCONFIRMED"
    )


def test_mode_requires_complete_preflight(tmp_path):
    p = tmp_path / "batch.toml"
    base = f"""[batch]
mode = "quick"
[[devices]]
slot = "test"
port = "/dev/test"
config = "{PROFILE}"
model = "urban"
expected_mac = "{MAC}"
"""
    p.write_text(base)
    assert load_batch_config(p).duration_seconds == 960
    with pytest.raises(ConfigError, match="conflicts"):
        load_batch_config(p, mode="production")
    for invalid in [
        base.split("expected_mac")[0],
        base.replace('"urban"', '"insight"'),
        base.replace('"quick"', '"foo"'),
        base.replace('"quick"', "[1]"),
    ]:
        p.write_text(invalid)
        with pytest.raises(ConfigError):
            load_batch_config(p)


@pytest.mark.parametrize(
    "case,action",
    [
        ("release", "HOLD"),
        ("wrong_usb", "HOLD"),
        ("unknown_usb", "HOLD"),
        ("changed_usb", "HOLD"),
        ("damaged_build", "HOLD"),
        ("wrong_uart", "HOLD"),
        ("disconnect", "RETEST"),
        ("panic", "FAIL"),
        ("mismatch", "HOLD"),
    ],
)
def test_run_errors_preserve_exit_and_give_action(monkeypatch, tmp_path, case, action):
    port = tmp_path / f"usb-{MAC}-if00"
    port.touch()
    output = tmp_path / "runs"
    other = "112233445566"
    info = SerialPortInfo(
        device=str(port),
        serial_number={"unknown_usb": None, "wrong_usb": other}.get(case, MAC),
    )
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [info])
    build = (
        b"[BUILD] profile=release model=urban\n"
        if case == "release"
        else b"[BUILD] profile=debug model=insight\n"
        if case == "mismatch"
        else b"[BUILD] profile=debug model=urban\n"
    )
    lines = [build]
    if case == "damaged_build":
        lines += [
            b"[SUBSYSTEM] error subsystem=sd reason=mount_failed\n",
            b"[BUILD] version=R-test[DEBUG] Starting refresh cycle\n",
            b"[SUBSYSTEM] error subsystem=sd reason=mount_failed\n",
        ]
    if case == "wrong_uart":
        lines.append(b"ChipId: 11:22:33:44:55:66\n")
    if case in {"panic", "mismatch"}:
        lines.append(b"Kernel panic\n")
    stream = iter(lines)

    class Reader:
        def __init__(self, *args, **kwargs):
            assert case not in ("wrong_usb", "unknown_usb")
            if case == "changed_usb":
                monkeypatch.setattr(
                    "altruist_tester.cli.list_serial_ports",
                    lambda: [SerialPortInfo(device=str(port), serial_number=other)],
                )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def readline(self, size):
            line = next(stream, None)
            if line is None:
                assert case != "release", "release should stop at BUILD"
                raise serial.SerialException("test disconnect")
            return line

    monkeypatch.setattr("altruist_tester.cli.serial.Serial", Reader)
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--mode",
            "quick",
            "--expected-mac",
            MAC,
            "--device-model",
            "urban",
            "--config",
            str(PROFILE),
            "--output-dir",
            str(output),
        ],
    )
    assert result.exit_code == 2, result.output
    run = next(output.iterdir())
    summary = json.loads((run / "summary.json").read_text())
    assert summary["acceptance"]["decision"] == action
    assert "verdict" not in summary
    if case not in ("wrong_usb", "unknown_usb", "changed_usb"):
        assert (run / "serial.log").read_bytes() == b"".join(lines)
    if case == "unknown_usb":
        assert summary["device_identity"]["device_id"] is None
    if case in ("wrong_usb", "changed_usb", "wrong_uart"):
        if case == "wrong_uart":
            assert summary["device_identity"]["conflicts"]
        else:
            assert summary["device_identity"]["device_id"] == other
        for mac in (MAC, other):
            found = CliRunner().invoke(
                app, ["history", "--runs-dir", str(output), "--mac", mac]
            )
            assert found.exit_code == 0
            assert f"IDENTITY CONFLICT expected={MAC} observed={other}" in found.output
    if case in {"panic", "disconnect", "mismatch"}:
        assert summary["capture_interrupted"]
        assert [f["code"] for f in summary["findings"]] == (
            [] if case == "disconnect" else ["PANIC"]
        )
    if case == "damaged_build":
        assert summary["acceptance"]["reason"] == "BUILD_DAMAGED"
        assert summary["observed_errors"] == {"sd/mount_failed": 2}
        assert summary["sd_diagnostics"]["errors"] == 2
        assert "sd/mount_failed x2" in (run / "report.txt").read_text()
        assert "Conflicting" not in result.output
    if case == "panic":
        assert summary["acceptance"]["reason"] == "PANIC"
    assert summary["mode"] == "quick" and summary["duration_sec"] == 960
    assert action in result.output and action in (run / "report.txt").read_text()


@pytest.mark.parametrize("wait", [False, True])
def test_missing_named_port_keeps_attempt_without_guessing_mac(
    tmp_path, monkeypatch, wait
):
    clock = [0.0]
    monkeypatch.setattr("altruist_tester.cli.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "altruist_tester.cli.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])
    output = tmp_path / "runs"
    args = [
        "run",
        "--port",
        str(tmp_path / f"usb-{MAC}-if00"),
        "--mode",
        "quick",
        "--expected-mac",
        MAC,
        "--device-model",
        "urban",
        "--config",
        str(PROFILE),
        "--output-dir",
        str(output),
    ]
    if wait:
        args.extend(["--wait-port", "--wait-port-timeout", "1s"])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output
    run = next(output.iterdir())
    summary = json.loads((run / "summary.json").read_text())
    assert summary["expected_mac"] == MAC and summary["status"] == "failed"
    assert summary["device_identity"]["device_id"] is None
    assert summary["acceptance"]["reason"] == "missing_serial_port"
    assert summary["upload_health"]["map_check"] == {
        "route": "legacy",
        "mode": "optional",
        "status": "not_evaluated",
        "reason": "missing_serial_port",
    }
    assert "verdict" not in summary and not (run / "serial.log").read_bytes()
    assert ("did not appear" in summary["message"]) == wait
    assert result.output.count("did not appear") == int(wait)
    history = CliRunner().invoke(
        app, ["history", "--runs-dir", str(output), "--mac", MAC]
    )
    assert history.exit_code == 0
    assert (
        "RETEST [missing_serial_port]" in history.output
        and "ID unconfirmed" in history.output
    )


@pytest.mark.parametrize("severity", ["fail", "warn"])
@pytest.mark.parametrize("channel", ["connectivity", "datalog", "both"])
def test_upload_hold_identifies_affected_channels_without_echoing_responses(
    severity, channel
):
    details = capture((severity, "upload_health", "UPLOAD_TOO_FEW_SUCCESSES"))
    details["upload_health"] = {
        "channels": {
            name: dict(
                status=severity if channel in (name, "both") else "ok",
                successes=0,
                attempts=8 if name == "datalog" else 0,
                failure_reasons={"private response": 1},
            )
            for name in ("connectivity", "datalog")
        }
    }
    result = assess_capture("production", "urban", MAC, details)
    assert result["decision"] == "HOLD"
    assert result["reason"] == "UPLOAD_TOO_FEW_SUCCESSES"
    action = result["action"]
    assert ("datalog" in action and "0/8" in action) == (channel != "connectivity")
    assert ("Map routes" in action and "no attempts" in action) == (
        channel != "datalog"
    )
    assert "private" not in action


@pytest.mark.parametrize("model", ["urban", "insight"])
@pytest.mark.parametrize(
    "route,mode,expected",
    [
        ("legacy", "required", "PASS"),
        ("cps", "required", "HOLD"),
        ("cps", "optional", "PASS"),
    ],
)
def test_route_action_with_datalog_rpc_and_independent_findings(
    model, route, mode, expected
):
    stats = UploadStats()
    for line in (
        "[DATALOG] failed reason=rpc_error code=1010",
        "[CONNECTIVITY] attempt channel=sensors-connectivity seq=1 route=legacy",
        "[CONNECTIVITY] failed channel=sensors-connectivity seq=1 route=legacy "
        "final=1 reason=http_error code=500",
    ):
        stats.append(parse_upload_event(line))
    report = check_upload_health(stats, map_check=MapCheck(route, mode))
    for extra, action in [((), expected), ((BUDGET,), "FAIL")]:
        findings = [(f.status, "upload_health", f.code) for f in report.findings]
        details = capture(*findings, *extra)
        details["firmware_build"]["last_build_event"]["model"] = model
        details["sensor_observations"]["sensors"][0]["model"] = model
        details["measurement_coverage"] = {"gas_readings": {"valid": 3, "updated": 3}}
        details["upload_health"] = report.as_dict()
        choice = assess_capture("production", model, MAC, details)
        assert choice["decision"] == action
        if action == "HOLD":
            assert choice["reason"] == "CPS_ACCEPTANCE_MISSING"
            assert "CPS" in choice["action"]
        if action == "FAIL":
            assert choice["reason"] == "SENSOR_ERROR_BUDGET"


@pytest.mark.parametrize(
    "status,expected",
    [
        ("observed", "PASS"),
        ("incomplete", "RETEST"),
        ("weak_response", "HOLD"),
        ("background_changed", "HOLD"),
    ],
)
def test_sound_never_overrides_failure(status, expected):
    for findings in [(), (BUDGET,)]:
        details = capture(*findings)
        details["measurement_coverage"] = {"sound": {"status": status}}
        result = assess_capture("production", "urban", MAC, details)
        assert result["decision"] == ("FAIL" if findings else expected)
        assert result["shipment_authorized"] is False


@pytest.mark.parametrize("rise", ["0", "-1", "nan", "inf", "10"])
def test_sound_requires_positive_rise_and_full_urban_profile(rise):
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            "/dev/missing",
            "--expected-mac",
            MAC,
            "--device-model",
            "urban",
            "--mode",
            "production",
            "--config",
            str(PROFILE),
            "--sound-rise-db",
            rise,
        ],
    )
    assert result.exit_code == 2
    assert ("full Urban" if rise == "10" else "positive finite") in result.output


def test_shared_sound_is_checked_per_urban_and_skips_insight(monkeypatch, tmp_path):
    now = datetime(2026, 12, 19, tzinfo=UTC)
    monkeypatch.setattr("altruist_tester.cli.utc_now", lambda: now)
    check = SoundCheck(now + timedelta(minutes=6), 10)
    output = tmp_path / "runs"
    cfg = tmp_path / "batch.toml"
    parts = [f'[batch]\nmode = "production"\noutput_dir = "{output}"']
    summaries = {}
    for slot, model in enumerate(["urban", "urban", "insight"]):
        mac = f"01020304050{slot}"
        port = f"/dev/slot{slot}"
        profile = PROFILE.with_name(f"{model}.example.toml")
        parts.append(f"""[[devices]]
slot = "slot{slot}"
port = "{port}"
expected_mac = "{mac}"
model = "{model}"
config = "{profile}"
""")
        details = capture()
        details["status"] = "completed"
        details["device_identity"] = dict(
            device_id=mac, usb_device_id=mac, serial_log_device_ids=[mac]
        )
        details["sensor_observations"]["sensors"] = [dict(model=model, device_id=mac)]
        details["firmware_build"]["last_build_event"]["model"] = model
        if slot == 0:
            check.levels = dict(before=[40] * 3, during=[52] * 3, after=[41] * 3)
            details["measurement_coverage"] = {"sound": check.report()}
        if model == "insight":
            details["measurement_coverage"] = {
                "gas_readings": dict(
                    valid=3,
                    updated=3,
                    warming=0,
                    cooling=0,
                    unavailable=0,
                    initial_wait=0,
                )
            }
        details["acceptance"] = assess_capture("production", model, mac, details)
        summaries[port] = details
    cfg.write_text("\n".join(parts))
    started = []
    patch_batch_worker_processes(
        monkeypatch, started=started, summaries_by_port=summaries
    )
    args = ["batch", "--config", str(cfg), "--sound-rise-db", "10"]
    preview = CliRunner().invoke(app, [*args, "--dry-run"])
    assert preview.exit_code == 0 and check.start.isoformat() in preview.output
    for start in (
        "invalid",
        "2026-12-19T00:10:00",
        now.isoformat(),
        (now + timedelta(minutes=85)).isoformat(),
    ):
        bad = CliRunner().invoke(app, [*args, "--sound-start", start, "--dry-run"])
        assert bad.exit_code == 2
        assert "--sound-start" in plain_output(bad)
    assert not started
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output
    for worker in started[:2]:
        assert worker_arg(worker.args, "--sound-start") == check.start.isoformat()
        assert worker_arg(worker.args, "--sound-rise-db") == "10.0"
    assert "--sound-start" not in started[2].args
    batch = next(output.iterdir())
    summary = json.loads((batch / "batch_summary.json").read_text())
    assert summary["sound"] == check.schedule()
    assert summary["acceptance_counts"] == {"PASS": 2, "RETEST": 1}
    assert summary["devices"][1]["acceptance"]["reason"] == "INCOMPLETE_WORKER"
    assert (
        "during: 3 intervals, median 52.00 dBA"
        in (batch / "batch_report.txt").read_text()
    )


def test_mode_from_generator_to_batch_worker_and_report(monkeypatch, tmp_path):
    config = tmp_path / "batch.toml"
    output = tmp_path / "runs"
    port = "/dev/ttyACM0"
    monkeypatch.setattr(
        "altruist_tester.cli.list_serial_ports",
        lambda: [SerialPortInfo(device=port, serial_number=MAC)],
    )
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "batch-generate",
            "--output",
            str(config),
            "--output-dir",
            str(output),
            "--mode",
            "production",
            "--urban-mac",
            MAC,
            "--urban-profile",
            str(PROFILE),
        ],
    )
    assert result.exit_code == 0, result.output
    cfg = load_batch_config(config)
    assert cfg.mode == "production" and cfg.duration_seconds == 5400
    preview = runner.invoke(app, ["batch", "--config", str(config), "--dry-run"])
    assert preview.exit_code == 0 and "Map check: legacy optional" in preview.output
    started = []
    details = capture(DAMAGE)
    details["acceptance"] = assess_capture("production", "urban", MAC, details)
    patch_batch_worker_processes(
        monkeypatch,
        started=started,
        returncodes_by_port={port: 1},
        summaries_by_port={port: details},
    )
    result = runner.invoke(app, ["batch", "--config", str(config)])
    assert result.exit_code == 1, result.output
    assert worker_arg(started[0].args, "--mode") == "production"
    batch = next(output.iterdir())
    summary = json.loads((batch / "batch_summary.json").read_text())
    assert summary["mode"] == "production" and summary["verdict"] == "FAIL"
    assert summary["devices"][0]["acceptance"] == details["acceptance"]
    assert summary["devices"][0]["startup"] == details["startup"]
    assert summary["devices"][0]["firmware_commit"] == "abcdef0"
    assert "Startup: power_on, BOOT 9" in (batch / "batch_report.txt").read_text()
    assert summary["acceptance_counts"] == {"RETEST": 1}
    assert (
        "RETEST" in result.output
        and "RETEST" in (batch / "batch_report.txt").read_text()
    )


@pytest.mark.parametrize("case", ["missing", "unknown_revision", "conflict"])
def test_batch_blocks_inconsistent_worker_pass(tmp_path, monkeypatch, case):
    cfg = tmp_path / "batch.toml"
    output = tmp_path / "runs"
    cfg.write_text(f"""[batch]
mode = "quick"
output_dir = "{output}"
[[devices]]
slot = "left"
port = "/dev/left"
expected_mac = "{MAC}"
model = "urban"
config = "{PROFILE}"
""")
    details = capture()
    details["status"] = "completed"
    details["device_identity"]["device_id"] = MAC
    if case != "missing":
        details["acceptance"] = assess_capture("quick", "urban", MAC, details)
    if case == "unknown_revision":
        del details["firmware_build"]
    if case == "conflict":
        details["device_identity"]["conflicts"] = [{"source": "usb", "device_id": MAC}]
    patch_batch_worker_processes(monkeypatch, summaries_by_port={"/dev/left": details})
    result = CliRunner().invoke(app, ["batch", "--config", str(cfg)])
    batch = next(output.iterdir())
    summary = json.loads((batch / "batch_summary.json").read_text())
    assert result.exit_code == 2, result.output
    action = "HOLD" if case == "conflict" else "RETEST"
    assert summary["acceptance_counts"] == {action: 1}
    assert summary["devices_failed"] == 1
    assert f"- left {MAC} ERROR" in (batch / "batch_report.txt").read_text()


@pytest.mark.parametrize(
    "case,decision,reason",
    [
        ("clean", "PASS", "SENSOR_RECOVERY_CLEARED"),
        ("short", "HOLD", "SENSOR_RETEST_INCOMPLETE"),
        ("same", "FAIL", "SENSOR_FAILURE_REPEATED"),
        ("different", "HOLD", "MULTIPLE_SENSOR_INCIDENTS"),
        ("prior_fail", "HOLD", "PRIOR_BLOCKER"),
        ("prior_hold", "HOLD", "PRIOR_BLOCKER"),
        ("prior_fail_then_gap", "HOLD", "PRIOR_BLOCKER"),
        ("prior_hold_then_missing", "HOLD", "PRIOR_BLOCKER"),
        ("recovery_then_gap", "HOLD", "PRIOR_BLOCKER"),
        ("independent", "FAIL", "PANIC"),
    ],
)
def test_linked_sensor_repeat(tmp_path, monkeypatch, case, decision, reason):
    cfg = tmp_path / "batch.toml"
    output = tmp_path / "runs"
    cfg.write_text(f"""[batch]
mode = "production"
duration = "90m"
output_dir = "{output}"
[[devices]]
slot = "left"
port = "/dev/left"
expected_mac = "{MAC}"
model = "urban"
config = "{PROFILE.with_name("urban.example.toml")}"
""")
    prior = output / "original"
    prior.mkdir(parents=True)
    report = prior / "batch_summary.json"
    incident = dict(
        sensor="BME280",
        channels=["main"],
        at_ms=301000,
        cycle_seq=2,
        seq=1,
        reason="read_failed",
    )
    recovery = dict(
        failed=1,
        last_failed_ms=301000,
        missing_reasons=0,
        recovered_ms=601000,
        timely_streak=3,
        reasons=["read_failed"],
    )
    choice = dict(
        decision="RETEST",
        reason="SENSOR_RECOVERY_RETEST",
        mode="production",
        action="Repeat",
        sensor_incident=incident,
        shipment_authorized=False,
    )
    case, _, interruption = case.partition("_then_")
    if case in ("prior_fail", "prior_hold"):
        choice.update(decision=case[6:].upper(), reason="UNRELATED")
    device = dict(
        slot="left",
        model="urban",
        expected_mac=MAC,
        device_id=MAC,
        identity_conflicts=[],
        status="completed",
        verdict="WARN",
        worker_returncode=0,
        acceptance=choice,
        startup=dict(status="power_on"),
        capture_elapsed_seconds=5400,
        measurement_coverage=dict(recovery={"BME280.main": recovery}),
    )
    report.write_text(
        json.dumps(
            dict(
                batch_id="original",
                mode="production",
                duration_sec=3600 if case == "clean" else 5400,
                started_at="2026-01-01T00:00:00Z",
                finished_at="2026-01-01T01:30:00Z",
                devices=[device],
            )
        )
    )
    original = report.read_bytes()
    healthy = capture()
    healthy.update(
        status="completed", capture_elapsed_seconds=5399 if case == "short" else 5400
    )
    healthy["device_identity"]["device_id"] = MAC
    healthy["acceptance"] = assess_capture("production", "urban", MAC, healthy)
    if case in ("same", "different"):
        channel = "BME280.main" if case == "same" else "SDS.main"
        healthy.update(
            verdict="WARN",
            measurement_coverage=dict(recovery={channel: recovery}),
            acceptance=choice,
        )
    if case == "independent":
        healthy["acceptance"].update(decision="FAIL", reason="PANIC")
        healthy["verdict"] = "FAIL"
    started = []
    patch_batch_worker_processes(
        monkeypatch,
        started=started,
        summaries_by_port={"/dev/left": healthy},
        returncodes_by_port={"/dev/left": int(case == "independent")},
    )
    runner = CliRunner()
    args = [
        "batch",
        "--config",
        str(cfg),
        "--previous-batch",
        str(prior),
        "--retry-slot",
        "left",
    ]
    if case == "clean":
        config = cfg.read_text()
        for bad in (config.replace("90m", "60m"), config.replace(MAC, "010203040507")):
            cfg.write_text(bad)
            assert runner.invoke(app, args).exit_code == 2
        cfg.write_text(config)
        for invalid in (
            {"device_id": None},
            {"capture_elapsed_seconds": 3599},
            {"acceptance": {**choice, "reason": ""}},
            {"acceptance": {**choice, "sensor_incident": {**incident, "cycle_seq": 0}}},
            {"map_check": {"route": "cps", "mode": "required"}},
            {
                "measurement_coverage": {
                    "recovery": {"BME280.main": {**recovery, "timely_streak": 2}}
                }
            },
            {
                "measurement_coverage": {
                    **device["measurement_coverage"],
                    "sound": {"status": "observed", "min_rise_db": 10},
                }
            },
        ):
            previous = json.loads(original)
            previous["devices"][0].update(invalid)
            report.write_text(json.dumps(previous))
            assert runner.invoke(app, args).exit_code == 2
        report.write_bytes(original)
        assert not started
    if interruption:
        interrupted = capture(DAMAGE)
        interrupted["acceptance"] = assess_capture(
            "production", "urban", MAC, interrupted
        )
        missing = interruption == "missing"
        with monkeypatch.context() as patch:
            patch_batch_worker_processes(
                patch,
                summaries_by_port={} if missing else {"/dev/left": interrupted},
                returncodes_by_port={"/dev/left": 2 if missing else 1},
            )
            middle = runner.invoke(app, args)
        assert middle.exit_code == (2 if missing else 1), middle.output
        (retry,) = set(output.iterdir()) - {prior}
        summary = json.loads((retry / "batch_summary.json").read_text())
        assert summary["acceptance_counts"] == {"HOLD": 1}
        if case == "recovery":
            assert "SENSOR_RETEST_INCOMPLETE" in middle.output
        args[args.index(str(prior))] = str(retry)
    before = set(output.iterdir())
    result = runner.invoke(app, args)
    assert result.exit_code == int(case == "independent"), result.output
    (batch,) = set(output.iterdir()) - before
    summary = json.loads((batch / "batch_summary.json").read_text())
    assert summary["acceptance_counts"] == {decision: 1}
    assert summary["devices"][0]["acceptance"]["reason"] == reason
    assert summary["devices"][0]["acceptance"]["shipment_authorized"] is False
    assert (
        reason in result.output and reason in (batch / "batch_report.txt").read_text()
    )
    assert report.read_bytes() == original
    history = runner.invoke(app, ["history", "--runs-dir", str(output), "--mac", MAC])
    assert reason in history.output
    if case == "clean":
        quality = runner.invoke(app, ["history", "--runs-dir", str(output)])
        assert "linked repeats: RETEST->PASS=1" in quality.output


def test_repeat_runs_one_fresh_slot_and_preserves_prior_report(tmp_path, monkeypatch):
    cfg = tmp_path / "pair.toml"
    output = tmp_path / "runs"
    cfg.write_text(f"""[batch]
mode = "quick"
duration = "10m"
output_dir = "{output}"
[[devices]]
slot = "left"
port = "/dev/left"
expected_mac = "{MAC}"
model = "urban"
config = "{PROFILE}"
[[devices]]
slot = "right"
port = "/dev/right"
expected_mac = "010203040507"
model = "urban"
config = "{PROFILE}"
""")
    started = []
    healthy = capture()
    healthy["status"] = "completed"
    healthy["device_identity"]["device_id"] = MAC
    healthy["acceptance"] = assess_capture("quick", "urban", MAC, healthy)
    patch_batch_worker_processes(
        monkeypatch,
        started=started,
        summaries_by_port={"/dev/left": healthy},
        start_failures_by_port={"/dev/right": "not available"},
    )
    runner = CliRunner()
    command = ["batch", "--config", str(cfg)]
    assert runner.invoke(app, command).exit_code == 2
    batch = next(output.iterdir())
    before = (batch / "batch_summary.json").read_bytes()
    assert json.loads(before)["acceptance_counts"] == {"PASS": 1, "RETEST": 1}
    started.clear()
    link = ["--previous-batch", str(batch)]
    slot = ["--retry-slot", "right"]
    for flags in (link, slot, link + ["--retry-slot", "other"]):
        assert runner.invoke(app, command + flags).exit_code == 2
    args = command + link + slot
    original = cfg.read_text()
    for old, new in (("010203040507", "010203040508"), ("10m", "11m")):
        cfg.write_text(original.replace(old, new))
        assert runner.invoke(app, args).exit_code == 2
    cfg.write_text(original)
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])
    preview = runner.invoke(app, args + ["--dry-run"])
    assert preview.exit_code == 0 and "/dev/left" not in preview.output
    assert not started and list(output.iterdir()) == [batch]
    patch_batch_worker_processes(
        monkeypatch,
        started=started,
        summaries_by_port={"/dev/right": {"acceptance": {}}},
        returncodes_by_port={"/dev/right": 2},
    )
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and len(started) == 1
    assert worker_arg(started[0].args, "--port") == "/dev/right"
    assert worker_arg(started[0].args, "--duration") == "10m"
    (retry,) = set(output.iterdir()) - {batch}
    summary = json.loads((retry / "batch_summary.json").read_bytes())
    assert summary["previous_batch"] == str(batch)
    assert summary["acceptance_counts"] == {"RETEST": 1}
    history = runner.invoke(
        app, ["history", "--runs-dir", str(output), "--mac", "010203040507"]
    )
    assert history.exit_code == 0, history.output
    assert "RETEST [INCOMPLETE_WORKER]" in history.output
    assert f"previous={batch.name}" in history.output
    assert str(batch) in (retry / "batch_report.txt").read_text()
    assert (batch / "batch_summary.json").read_bytes() == before


def test_interrupted_batch_lists_unstarted_slots(tmp_path, monkeypatch):
    cfg = tmp_path / "batch.toml"
    output = tmp_path / "runs"
    cfg.write_text(f"""[batch]
mode = "quick"
output_dir = "{output}"
[[devices]]
slot = "left"
port = "/dev/left"
expected_mac = "{MAC}"
model = "urban"
config = "{PROFILE}"
""")

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr("altruist_tester.cli._start_batch_worker", interrupt)
    result = CliRunner().invoke(app, ["batch", "--config", str(cfg)])
    assert result.exit_code == 130
    summary = json.loads(next(output.glob("*/batch_summary.json")).read_bytes())
    assert summary["devices"][0]["slot"] == "left"
    assert summary["acceptance_counts"] == {"RETEST": 1}


def test_mixed_batch_links_only_named_slots(tmp_path, monkeypatch):
    cfg = tmp_path / "batch.toml"
    output = tmp_path / "runs"
    text = f'[batch]\nmode = "production"\noutput_dir = "{output}"\n'
    workers = {}
    for i, slot in enumerate(("first", "second", "fresh")):
        mac = f"01020304050{i}"
        text += f"""[[devices]]
slot = "{slot}"
model = "urban"
port = "/dev/{slot}"
expected_mac = "{mac}"
config = "{PROFILE.with_name("urban.example.toml")}"
"""
        worker = capture()
        worker["status"] = "completed"
        worker["device_identity"]["device_id"] = mac
        worker["device_identity"].update(usb_device_id=mac, serial_log_device_ids=[mac])
        worker["sensor_observations"]["sensors"][0]["device_id"] = mac
        worker["acceptance"] = assess_capture("production", "urban", mac, worker)
        workers[f"/dev/{slot}"] = worker
        if slot == "fresh":
            continue
        prior = output / f"old-{slot}"
        prior.mkdir(parents=True)
        text += f'previous_batch = "runs/{prior.name}"\n'
        device = dict(
            slot=slot,
            model="urban",
            expected_mac=mac,
            device_id=mac,
            acceptance={
                **worker["acceptance"],
                "decision": "FAIL" if i == 0 else "RETEST",
                "reason": "PANIC" if i == 0 else "POWER_ON_UNCONFIRMED",
            },
        )
        (prior / "batch_summary.json").write_text(
            json.dumps(
                dict(
                    batch_id=prior.name,
                    started_at="2026-01-01T00:00:00Z",
                    finished_at="2026-01-01T01:30:00Z",
                    mode="production",
                    duration_sec=5400,
                    devices=[device],
                )
            )
        )
    started = []
    patch_batch_worker_processes(
        monkeypatch, started=started, summaries_by_port=workers
    )
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])
    runner = CliRunner()
    args = ["batch", "--config", str(cfg)]
    for bad in [
        text.replace("old-second", "old-first"),
        text.replace("old-second", "missing"),
        text.replace("runs/old-second", ""),
        text.replace("[batch]", '[batch]\nprevious_batch = "old-second"'),
        text.replace('mode = "production"', 'duration = "90m"'),
        text.replace("010203040501", "010203040509"),
    ]:
        cfg.write_text(bad)
        assert runner.invoke(app, args).exit_code == 2
    cfg.write_text(text)
    assert (
        runner.invoke(
            app,
            args
            + ["--previous-batch", str(output / "old-first"), "--retry-slot", "first"],
        ).exit_code
        == 2
    )
    preview = runner.invoke(app, args + ["--dry-run"])
    assert preview.exit_code == 0 and preview.output.count("Previous batch:") == 2
    assert not started
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert len(started) == 3
    (batch,) = output.glob("batch_*")
    data = json.loads((batch / "batch_summary.json").read_text())
    assert "previous_batch" not in data
    assert data["acceptance_counts"] == {"PASS": 2, "HOLD": 1}
    for device in data["devices"]:
        slot = device["slot"]
        if slot == "fresh":
            assert (
                "previous_batch" not in device
                and device["acceptance"]["decision"] == "PASS"
            )
        else:
            assert device["previous_batch"] == str(output / f"old-{slot}")
            assert device["acceptance"]["reason"] == (
                "PRIOR_BLOCKER" if slot == "first" else "CAPTURE_COMPLETE"
            )
    history = runner.invoke(app, ["history", "--runs-dir", str(output)])
    assert "FAIL->HOLD=1" in history.output
    assert "RETEST->PASS=1" in history.output
    assert "old-second" in (batch / "batch_report.txt").read_text()
