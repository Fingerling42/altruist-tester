import json

import pytest
from typer.testing import CliRunner

from altruist_tester.cli import app
from altruist_tester.parsers.upload_events import parse_upload_event
from altruist_tester.ports import SerialPortInfo
from altruist_tester.serial_logger import DevMetricsSummary, SerialLogStats
from tests.cli_helpers import (
    patch_cli_capture,
    plain_output,
    release_log_stats,
    series_with_metrics,
    uart_cadence_report,
)
from tests.helpers import sample_record, sample_series, uart_snapshot


@pytest.mark.parametrize(
    "route,mode,code,status",
    [
        ("cps", "required", 0, "confirmed"),
        ("legacy", "required", 1, "unconfirmed"),
        ("legacy", "optional", 0, "unconfirmed"),
    ],
)
def test_map_route_from_profile_to_run_report(
    monkeypatch, tmp_path, route, mode, code, status
):
    port = tmp_path / "uart"
    port.touch()
    config = tmp_path / "unit.toml"
    config.write_text(f'[uploads]\nroute="{route}"\nmode="{mode}"')
    stats = release_log_stats()
    for line in (
        "[CONNECTIVITY] attempt channel=sensors-connectivity seq=1 route=cps",
        "[CONNECTIVITY] success channel=sensors-connectivity seq=1 route=cps code=202",
        "[DATALOG] failed reason=rpc_error code=1010",
    ):
        stats.upload_stats.append(parse_upload_event(line))
    patch_cli_capture(monkeypatch, stats)
    output = tmp_path / "runs"
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "60s",
            "--config",
            str(config),
            "--output-dir",
            str(output),
        ],
    )
    assert result.exit_code == code, result.output
    run = next(output.iterdir())
    summary = json.loads((run / "summary.json").read_text())
    check = summary["upload_health"]["map_check"]
    assert (check["route"], check["mode"], check["status"]) == (route, mode, status)
    assert summary["map_sends"]["routes"]["cps"]["accepted"] == 1
    assert bool(
        [f for f in summary["findings"] if f["rule"] == "upload_health"]
    ) == bool(code)
    report = (run / "report.txt").read_text()
    assert f"Map check: {route} {mode} {status}" in report
    assert "RPC 1010 x1" in report


def test_run_rejects_missing_serial_port(tmp_path):
    output_dir = tmp_path / "runs"

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            "/dev/not-real",
            "--duration",
            "5s",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 2
    assert "Serial port does not exist: /dev/not-real" in plain_output(result)
    run_dirs = list(output_dir.iterdir())
    assert len(run_dirs) == 1

    run_dir = run_dirs[0]
    assert (run_dir / "serial.log").exists()
    assert (run_dir / "events.jsonl").exists()
    assert (run_dir / "samples.jsonl").exists()
    assert (run_dir / "summary.json").exists()
    assert (run_dir / "report.txt").exists()
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["message"] == "Serial port does not exist: /dev/not-real"


def test_run_rejects_invalid_duration_before_opening_port():
    result = CliRunner().invoke(
        app,
        ["run", "--port", "/dev/not-real", "--duration", "nope"],
    )

    assert result.exit_code == 2
    assert "Duration must be a positive integer" in plain_output(result)


def test_run_requires_port_or_auto():
    result = CliRunner().invoke(app, ["run", "--duration", "5s"])

    assert result.exit_code == 2
    assert "Specify --port or --auto" in plain_output(result)


def test_run_rejects_port_with_auto(tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()

    result = CliRunner().invoke(
        app,
        ["run", "--port", str(port), "--auto", "--duration", "5s"],
    )

    assert result.exit_code == 2
    assert "Use either --port or --auto" in plain_output(result)


def test_run_rejects_unknown_device_model(tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--device-model",
            "unknown",
        ],
    )

    assert result.exit_code == 2
    assert "Device model must be one of" in plain_output(result)


def test_run_auto_rejects_missing_detected_ports(monkeypatch):
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])

    result = CliRunner().invoke(app, ["run", "--auto", "--duration", "5s"])

    assert result.exit_code == 2
    assert "No serial ports found" in plain_output(result)


def test_run_auto_rejects_multiple_detected_ports(monkeypatch):
    monkeypatch.setattr(
        "altruist_tester.cli.list_serial_ports",
        lambda: [
            SerialPortInfo(device="/dev/ttyACM0", description="first"),
            SerialPortInfo(device="/dev/ttyUSB0", description="second"),
        ],
    )

    result = CliRunner().invoke(app, ["run", "--auto", "--duration", "5s"])

    assert result.exit_code == 2
    output = plain_output(result)
    assert "Multiple serial ports found" in output
    assert "/dev/ttyACM0" in output
    assert "/dev/ttyUSB0" in output


def test_run_wait_port_waits_for_explicit_port(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    output_dir = tmp_path / "runs"
    opened = {}
    sleep_calls = {"count": 0}
    stats = release_log_stats(lines_read=1, bytes_read=10)
    patch_cli_capture(monkeypatch, stats, opened=opened)

    def fake_sleep(seconds):
        sleep_calls["count"] += 1
        port.touch()

    monkeypatch.setattr("altruist_tester.cli.time.sleep", fake_sleep)
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--wait-port",
            "--wait-port-timeout",
            "5s",
            "--duration",
            "5s",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    assert sleep_calls["count"] == 1
    assert opened["path"] == str(port)
    assert f"Serial port appeared: {port}" in result.output


def test_run_auto_wait_port_waits_for_single_detected_port(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    output_dir = tmp_path / "runs"
    opened = {}
    sleep_calls = {"count": 0}
    patch_cli_capture(
        monkeypatch,
        release_log_stats(lines_read=1, bytes_read=10),
        opened=opened,
    )

    def fake_sleep(seconds):
        sleep_calls["count"] += 1
        port.touch()

    def fake_ports():
        if port.exists():
            return [SerialPortInfo(device=str(port), description="waited port")]
        return []

    monkeypatch.setattr("altruist_tester.cli.time.sleep", fake_sleep)
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", fake_ports)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--auto",
            "--wait-port",
            "--wait-port-timeout",
            "5s",
            "--duration",
            "5s",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    assert sleep_calls["count"] == 1
    assert opened["path"] == str(port)
    assert f"Serial port appeared: {port}" in result.output


def test_run_accepts_valid_options(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"
    opened = {}
    captured = {}
    monkeypatch.setattr(
        "altruist_tester.cli.list_serial_ports",
        lambda: [
            SerialPortInfo(
                device=str(port),
                description="USB JTAG/serial debug unit",
                manufacturer="Espressif",
                serial_number="10:51:DB:01:0C:70",
            )
        ],
    )

    def capture_hook(
        serial_port,
        artifacts,
        duration_seconds,
        **kwargs,
    ):
        captured["serial_port"] = serial_port
        captured["duration_seconds"] = duration_seconds
        # The fake capture function bypasses the raw logger, so write one raw
        # line here to verify report generation sees serial.log content.
        artifacts.serial_log.write_bytes(b"hello from device\n")

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(
            lines_read=1,
            bytes_read=18,
            dev_metrics=DevMetricsSummary(
                count=1,
                first_seen="2026-06-05T12:00:00.000Z",
                last_seen="2026-06-05T12:00:00.000Z",
                max_boot=7,
                min_uptime_sec=121,
                max_uptime_sec=121,
                max_errors={"wifi": 0, "sensor": 0, "sd": 0},
            ),
            sensor_samples_count=2,
            sensor_observations=uart_cadence_report(0),
            sensor_series=series_with_metrics("temperature", "humidity"),
            serial_device_ids=("1051DB010C70",),
        ),
        opened=opened,
        capture_hook=capture_hook,
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "10m",
            "--baud",
            "9600",
            "--device-model",
            "Urban",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    assert opened == {"path": str(port), "baudrate": 9600, "timeout": 1}
    assert captured["duration_seconds"] == 600
    assert f"Captured serial output for 600s on {port} at 9600 baud" in result.output
    assert "Artifacts were written under" in result.output
    run_dirs = list(output_dir.iterdir())
    assert len(run_dirs) == 1

    run_dir = run_dirs[0]
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["device_model"] == "urban"
    assert summary["port"] == str(port)
    assert summary["baud"] == 9600
    assert summary["duration"] == "10m"
    assert summary["duration_sec"] == 600
    assert summary["device_identity"]["device_id"] == "1051DB010C70"
    assert summary["device_identity"]["mac"] == "10:51:DB:01:0C:70"
    assert summary["device_identity"]["sources"] == {
        "serial_log": "1051DB010C70",
        "usb": "1051DB010C70",
    }
    assert summary["verdict"] == "WARN"
    assert summary["metrics_seen"] is True
    assert summary["samples_seen"] is True
    assert summary["findings"]
    assert summary["serial_lines_read"] == 1
    assert summary["serial_bytes_read"] == 18
    assert summary["dev_metrics_seen"] is True
    assert summary["dev_metrics_count"] == 1
    assert summary["first_dev_metrics_at"] == "2026-06-05T12:00:00.000Z"
    assert summary["last_dev_metrics_at"] == "2026-06-05T12:00:00.000Z"
    assert summary["max_boot"] == 7
    assert summary["min_uptime_sec"] == 121
    assert summary["max_uptime_sec"] == 121
    assert summary["max_errors"] == {"wifi": 0, "sensor": 0, "sd": 0}
    assert summary["sensor_samples_count"] == 2
    assert summary["rules"]["verdict"] == "WARN"
    assert summary["rules"]["status"] == "warn"
    assert summary["sensor_ranges"]["status"] == "ok"
    assert summary["sensor_ranges"]["checked_samples_count"] == 2
    assert summary["serial_silence"]["status"] == "ok"
    assert summary["sensor_presence"]["status"] == "warn"
    assert summary["sensor_presence"]["observed_metrics"] == [
        "humidity",
        "temperature",
    ]
    assert summary["sensor_flatlines"]["status"] == "warn"
    assert summary["sensor_cadence"]["status"] == "warn"
    assert (run_dir / "serial.log").read_text() == "hello from device\n"
    # The fake capture returns an in-memory sample series; only the real logger
    # owns writing samples.jsonl.
    assert (run_dir / "samples.jsonl").read_text() == ""
    events_text = (run_dir / "events.jsonl").read_text()
    assert "serial_opened" in events_text
    assert "serial_capture_started" in events_text
    assert "serial_capture_completed" in events_text
    assert "device_identity_detected" in events_text
    assert "device_identity_resolved" in events_text
    # Aggregated rule results belong to summary.json/report.txt; events.jsonl is
    # kept for runtime milestones and raw health observations.
    assert "sensor_ranges_checked" not in events_text
    assert "rules_evaluated" not in events_text
    assert "serial_line" not in events_text
    report_text = (run_dir / "report.txt").read_text()
    assert "Captured 1 serial lines" in report_text
    assert "Verdict:" in report_text
    assert "- verdict: WARN" in report_text
    assert "Health:" in report_text
    assert "Sensors:" in report_text
    assert "Device:" in report_text
    assert "- id: 1051DB010C70" in report_text


def test_run_auto_uses_single_detected_port(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"
    opened = {}

    monkeypatch.setattr(
        "altruist_tester.cli.list_serial_ports",
        lambda: [SerialPortInfo(device=str(port), description="only port")],
    )
    patch_cli_capture(
        monkeypatch,
        release_log_stats(lines_read=1, bytes_read=10),
        opened=opened,
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--auto",
            "--duration",
            "5s",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    assert opened["path"] == str(port)
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["port"] == str(port)


def test_run_passes_when_expected_metrics_are_seen(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        release_log_stats(
            sensor_samples_count=4,
            sensor_series=series_with_metrics("temperature", "humidity", "P1", "P2"),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--expect-metric",
            "temperature",
            "--expect-metric",
            "humidity",
            "--expect-metric",
            "pm10",
            "--expect-metric",
            "pm25",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["sensor_presence"]["status"] == "ok"
    assert summary["sensor_presence"]["missing_metrics"] == []


def test_run_passes_when_expected_sensors_are_seen(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        release_log_stats(
            sensor_samples_count=7,
            sensor_series=sample_series(
                sample_record("BME280", "temperature", 24.0, 0),
                sample_record("BME280", "humidity", 45.0, 0),
                sample_record("BME280", "pressure", 1013.25, 0),
                sample_record("SDS", "P1", 10.0, 0),
                sample_record("SDS", "P2", 5.0, 0),
                sample_record("ICS43434", "noiseAvg", 45.0, 0),
                sample_record("ICS43434", "noiseMax", 55.0, 0),
            ),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--expect-sensor",
            "bme280",
            "--expect-sensor",
            "sds",
            "--expect-sensor",
            "ics-43434",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["sensor_presence"]["expected_sensors"] == [
        "bme280",
        "ics43434",
        "sds",
    ]
    assert summary["sensor_presence"]["missing_metrics"] == []


def test_run_uses_expected_sensors_from_config(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"
    config_path = tmp_path / "urban.toml"
    config_path.write_text(
        """
[expect]
sensors = ["bme280", "sds", "ics-43434"]
""",
        encoding="utf-8",
    )

    patch_cli_capture(
        monkeypatch,
        release_log_stats(
            sensor_samples_count=7,
            sensor_series=sample_series(
                sample_record("BME280", "temperature", 24.0, 0),
                sample_record("BME280", "humidity", 45.0, 0),
                sample_record("BME280", "pressure", 1013.25, 0),
                sample_record("SDS", "P1", 10.0, 0),
                sample_record("SDS", "P2", 5.0, 0),
                sample_record("ICS43434", "noiseAvg", 45.0, 0),
                sample_record("ICS43434", "noiseMax", 55.0, 0),
            ),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--config",
            str(config_path),
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["config"] == str(config_path)
    assert summary["sensor_presence"]["expected_sensors"] == [
        "bme280",
        "ics43434",
        "sds",
    ]
    assert summary["sensor_presence"]["missing_metrics"] == []
    assert f"- config: {config_path}" in (run_dir / "report.txt").read_text()


def test_run_rejects_invalid_config_before_creating_artifacts(tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"
    config_path = tmp_path / "profile.toml"
    config_path.write_text(
        """
[serial]
silence_fail_after = "eventually"
""",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--config",
            str(config_path),
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 2
    assert "serial.silence_fail_after" in plain_output(result)
    assert not output_dir.exists()


def test_run_uses_serial_silence_thresholds_from_config(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"
    config_path = tmp_path / "profile.toml"
    config_path.write_text(
        """
[serial]
silence_warn_after = "2s"
silence_fail_after = "4s"
""",
        encoding="utf-8",
    )

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(lines_read=0, bytes_read=0),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--config",
            str(config_path),
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 1
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["serial_silence"]["status"] == "fail"
    assert summary["serial_silence"]["findings"][0]["fail_after_seconds"] == 4


def test_run_rejects_unknown_expected_sensor_before_creating_artifacts(tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--expect-sensor",
            "not-a-sensor",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 2
    assert "Unknown expected sensor 'not-a-sensor'" in plain_output(result)
    assert not output_dir.exists()


def test_run_fails_when_expected_metric_is_missing(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(
            lines_read=2,
            bytes_read=20,
            sensor_samples_count=3,
            sensor_series=series_with_metrics("temperature", "humidity", "P1"),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--expect-metric",
            "temperature",
            "--expect-metric",
            "humidity",
            "--expect-metric",
            "pm10",
            "--expect-metric",
            "pm25",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 1
    assert "Missing expected sensor metrics: pm25" in plain_output(result)
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["sensor_presence"]["status"] == "fail"
    assert summary["sensor_presence"]["missing_metrics"] == ["pm25"]
    assert "run_failed" in (run_dir / "events.jsonl").read_text()


def test_run_fails_when_sensor_values_are_flatlined(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(
            lines_read=2,
            bytes_read=20,
            sensor_samples_count=2,
            sensor_observations={"selected": True},
            sensor_series=sample_series(
                sample_record("SCD4x", "co2", 612.0, 0),
                sample_record("SCD4x", "co2", 612.0, 60 * 60),
            ),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "1h",
            "--expect-metric",
            "co2",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 1
    assert "sensor metric series failed flatline checks" in plain_output(result)
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["sensor_presence"]["status"] == "ok"
    assert summary["sensor_flatlines"]["status"] == "fail"
    assert summary["sensor_flatlines"]["failure_count"] == 1
    # Final rule payloads stay in summary.json to keep events.jsonl compact.
    assert "sensor_flatlines_checked" not in (run_dir / "events.jsonl").read_text()


def test_run_fails_when_sensor_update_cadence_is_too_slow(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(
            lines_read=2,
            bytes_read=20,
            sensor_samples_count=2,
            sensor_observations=uart_cadence_report(0, 25 * 60),
            sensor_series=sample_series(
                sample_record("BME280", "temperature", 24.0, 0),
                sample_record("BME280", "temperature", 24.5, 25 * 60),
            ),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "30m",
            "--expect-metric",
            "temperature",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 1
    assert "UART v2 cadence: 3 failures" in plain_output(result)
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["sensor_presence"]["status"] == "ok"
    assert summary["sensor_flatlines"]["status"] == "ok"
    assert summary["sensor_cadence"]["status"] == "fail"
    assert summary["sensor_cadence"]["failure_count"] == 3
    # Final rule payloads stay in summary.json to keep events.jsonl compact.
    assert "sensor_cadence_checked" not in (run_dir / "events.jsonl").read_text()


def test_run_fails_when_runtime_counters_show_reboot(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(
            lines_read=2,
            bytes_read=20,
            dev_metrics_records=(
                {"boot": 1, "uptime_sec": 20},
                {"boot": 1, "uptime_sec": 5},
            ),
        ),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "30m",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 1
    assert "runtime counter checks failed" in plain_output(result)
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["runtime_counters"]["status"] == "fail"
    assert summary["runtime_counters"]["findings"][0]["code"] == "UPTIME_DECREASED"
    # Final rule payloads stay in summary.json to keep events.jsonl compact.
    assert "runtime_counters_checked" not in (run_dir / "events.jsonl").read_text()


def test_run_fails_when_serial_output_is_silent(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"

    patch_cli_capture(
        monkeypatch,
        SerialLogStats(lines_read=0, bytes_read=0),
    )

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "10m",
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 1
    assert "serial silence checks failed" in plain_output(result)
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["verdict"] == "FAIL"
    assert summary["metrics_seen"] is False
    assert summary["samples_seen"] is False
    assert summary["findings"]
    assert summary["serial_silence"]["status"] == "fail"
    assert summary["serial_silence"]["findings"][0]["code"] == "NO_SERIAL_OUTPUT"
    assert summary["rules"]["verdict"] == "FAIL"
    assert "serial_silence" in summary["rules"]["failed_checks"]
    # Final rule payloads stay in summary.json to keep events.jsonl compact.
    assert "serial_silence_checked" not in (run_dir / "events.jsonl").read_text()


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "[Watchdog] Main loop stall; rebooting",
        "Interrupt wdt timeout on CPU0",
        "[BOOT] reset_reason=interrupt_watchdog_timeout reset_code=5",
        "[LOG] uptime=60 level=error subsystem=system event=watchdog_restart code=4",
        "rst:0x10 (RTCWDT_RTC_RESET)",
        "assert failed: multi_heap_free",
        "Guru Meditation Error: Core 0 panic'ed",
        "Brownout detector was triggered",
    ],
)
def test_epd_and_runtime_alerts_flow_through_capture_summary_and_report(
    monkeypatch, tmp_path, failure
):
    from altruist_tester.serial_logger import capture_raw_serial
    from tests.test_serial_logger import FakeClock, FakeSerial

    port = tmp_path / "ttyACM0"
    port.touch()
    clock = FakeClock()
    lines = [
        b"[DEBUG] [EPD] FULL refresh (watchdog/wake/main) pushed to panel\r\n",
        b"[DEBUG] [EPD] Periodic watchdog: recovering display "
        b"and scheduling FULL refresh\n",
        b"[HEALTH] uptime=60 boot=1 heap=200000 rssi=-50 tx=1 errors=0 "
        b"wifi=1 wifi_errors=0 sensor_errors=0 sd_errors=0 "
        b"reset_reason=power_on_reset\n",
        (json.dumps(uart_snapshot("BME280", {"temperature": 24})) + "\n").encode(),
    ]
    if failure:
        lines.append(f"{failure}\n".encode())
    fake_serial = FakeSerial(lines, clock)

    def capture(_serial, artifacts, duration_seconds, **kwargs):
        return capture_raw_serial(fake_serial, artifacts, duration_seconds, clock=clock)

    patch_cli_capture(monkeypatch, SerialLogStats(lines_read=0, bytes_read=0))
    monkeypatch.setattr("altruist_tester.cli.capture_raw_serial", capture)
    output_dir = tmp_path / "runs"
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--expect-metric",
            "temperature",
            "--output-dir",
            str(output_dir),
        ],
    )
    run_dir = next(output_dir.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    report = (run_dir / "report.txt").read_text()
    events = [
        json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()
    ]
    alerts = [event for event in events if event["type"] == "keyword_alert"]
    assert (run_dir / "serial.log").read_bytes() == b"".join(lines)
    assert summary["sd_diagnostics"] == {}
    assert "SD UART" not in report
    assert summary["keyword_alerts_count"] == len(alerts)
    assert result.exit_code == (1 if failure else 0), plain_output(result)
    if failure:
        assert summary["verdict"] == "FAIL"
        assert summary["rules"]["failed_checks"] == ["keyword_alerts"]
        assert alerts
        assert all(alert["line"] == failure for alert in alerts)
        assert "- verdict: FAIL" in report
        assert all(alert["code"] in report for alert in alerts)
        assert "Serial runtime failure detected:" in report
    else:
        assert summary["keyword_alerts"] == []
        assert not alerts
        assert summary["rules"]["failed_checks"] == []
        assert summary["verdict"] == "WARN"  # No startup BUILD in this capture.
        assert "- verdict: WARN" in report


@pytest.mark.parametrize("later_write", [False, True])
def test_sd_diagnostics_preserve_failure_after_remount(
    monkeypatch, tmp_path, later_write
):
    from altruist_tester.serial_logger import capture_raw_serial
    from tests.test_serial_logger import FakeClock, FakeSerial

    port = tmp_path / "ttyACM0"
    port.touch()
    clock = FakeClock()
    write = (
        b"[DEBUG] [SDCardLogger] Logged to: : /sensors_data/SCD4x/2026-12-15.csv\r\n"
    )
    lines = [
        write,
        b"[SUBSYSTEM] error subsystem=sd reason=mkdir_failed\n",
        write,
        b"[123] [INFO] [SDCardLogger] Remount: : fs_inaccessible\n",
        b"[SUBSYSTEM] error subsystem=sd reason=mount_failed\n",
        b"[234] [INFO] [SDCardLogger] Mounted at Hz : 10000000\n",
        b"[DEBUG] [SDCardLogger] Data: : 12,34\n",
        b"[SD][DEV] csv writes (+) : 1\n",
        b"[898768][W][sd_diskio.cpp:181] sdCommand(): crc error\n",
        b"[898868][W][sd_diskio.cpp:187] sdCommand(): token error [13] 0x31\n",
        b"noise " + write,
        write.rstrip() + b" trailing\n",
    ]
    if later_write:
        lines.append(write)

    def capture(_serial, artifacts, duration_seconds, **kwargs):
        return capture_raw_serial(
            FakeSerial(lines, clock), artifacts, duration_seconds, clock=clock
        )

    patch_cli_capture(monkeypatch, SerialLogStats(lines_read=0, bytes_read=0))
    monkeypatch.setattr("altruist_tester.cli.capture_raw_serial", capture)
    output = tmp_path / "runs"
    result = CliRunner().invoke(
        app,
        ["run", "--port", str(port), "--duration", "5s", "--output-dir", str(output)],
    )
    assert result.exit_code == 1, plain_output(result)
    run = next(output.iterdir())
    summary = json.loads((run / "summary.json").read_text())
    assert summary["subsystem_health"]["failure_count"] == 2
    assert summary["sd_diagnostics"] == {
        "mounts": 1,
        "remount_attempts": 1,
        "csv_writes": 3 if later_write else 2,
        "csv_verified": {},
        "reported_write_failures": 0,
        "errors": 2,
        "last_error_reason": "mount_failed",
        "last_error_line": 5,
        "command_errors": 2,
        "first_command_error_line": 9,
        "last_csv_line": 13 if later_write else 3,
        "csv_after_last_error": later_write,
    }
    events = [
        json.loads(line) for line in (run / "events.jsonl").read_text().splitlines()
    ]
    sd = [e for e in events if e["type"] == "sd_diagnostic"]
    assert [e["line_number"] for e in sd] == (
        [1, 3, 4, 6, 9, 10, 13] if later_write else [1, 3, 4, 6, 9, 10]
    )
    assert sd[0]["sensor"] == "SCD4x" and "/sensors_data" not in json.dumps(sd)
    assert sd[2]["reason"] == "fs_inaccessible"
    assert sd[3]["frequency_hz"] == 10000000
    assert [e["line_number"] for e in events if e["type"] == "subsystem_event"] == [
        2,
        5,
    ]
    report = (run / "report.txt").read_text()
    assert [sd[4]["reason"], sd[5]["reason"]] == ["crc", "token"]
    assert "SD command warnings (CRC/token): 2, first at line 9" in report
    assert "Last SD subsystem error: mount_failed (line 5)" in report
    observed = "observed" if later_write else "not observed"
    assert f"CSV write after error: {observed}" in report
    assert "SD CSV readback unconfirmed" in report


@pytest.mark.parametrize("fault", [None, "malformed", "mismatch"])
def test_sd_readback_verified_events_are_evidence_only(tmp_path, fault):
    from altruist_tester.rules.subsystems import check_subsystem_health
    from altruist_tester.serial_logger import capture_raw_serial
    from tests.test_serial_logger import FakeClock, FakeSerial, _create_artifacts

    clock = FakeClock()
    verified = b"[SUBSYSTEM] event subsystem=sd reason=csv_verified sensor="
    lines = [verified + b"SCD4x\r\n"]
    if fault == "mismatch":
        lines.append(
            b"[SUBSYSTEM] error subsystem=sd reason=csv_readback_failed sensor=SCD4x\n"
        )
    elif fault == "malformed":
        lines.append(verified + b"bad/path extra=1\n")
    lines += [verified + b"SCD4x\n", verified + b"BME680\n"]
    artifacts = _create_artifacts(tmp_path, duration_input="5s", duration_seconds=5)
    stats = capture_raw_serial(FakeSerial(lines, clock), artifacts, 5, clock=clock)
    assert stats.sd_diagnostics["csv_verified"] == {"SCD4x": 2, "BME680": 1}
    assert stats.sd_diagnostics["csv_writes"] == 0
    assert len(stats.subsystem_event_records) == len(lines)
    report = check_subsystem_health(stats.subsystem_event_records)
    assert report.status == {None: "ok", "malformed": "warn", "mismatch": "fail"}[fault]
    assert len(report.findings) == int(fault is not None)
    if fault == "mismatch":
        assert stats.sd_diagnostics["last_error_reason"] == "csv_readback_failed"


def test_sd_failure_delta_preserves_separate_sensor_evidence(tmp_path):
    from altruist_tester.artifacts import _sd_lines
    from altruist_tester.serial_logger import capture_raw_serial
    from tests.test_serial_logger import FakeClock, FakeSerial, _create_artifacts

    clock = FakeClock()
    lines = [
        b"[64175] [INFO] [SD][DEV] csv write fails (+): 1\n",
        b"[SUBSYSTEM] error subsystem=sd reason=csv_reopen_failed sensor=SCD4x\n",
        b"[124183] [INFO] [SD][DEV] csv write fails (+): 2\n",
        b"[SUBSYSTEM] event subsystem=sd reason=csv_verified sensor=altruist_urban\n",
        b"[SUBSYSTEM] event subsystem=sd reason=csv_verified sensor=SCD4x\n",
    ]
    artifacts = _create_artifacts(tmp_path)
    stats = capture_raw_serial(FakeSerial(lines, clock), artifacts, 5, clock=clock)
    sd = stats.sd_diagnostics
    assert sd["reported_write_failures"] == 3 and sd["errors"] == 1
    report = list(_sd_lines(sd, "insight"))
    assert "SD local CSV readback unconfirmed: BME680" in report
    assert any("failure deltas total: 3" in text for text in report)
    assert not list(_sd_lines({}, "urban"))
    assert list(_sd_lines({}, "insight")) == [
        "SD local CSV readback unconfirmed: BME680, SCD4x"
    ]


def test_run_rejects_foreign_metrics_as_physical_bme680(monkeypatch, tmp_path):
    port = tmp_path / "ttyACM0"
    port.touch()
    output_dir = tmp_path / "runs"
    patch_cli_capture(
        monkeypatch,
        release_log_stats(
            sensor_samples_count=4,
            sensor_series=sample_series(
                sample_record("SCD4x", "temperature", 24.0, 0),
                sample_record("SCD4x", "humidity", 45.0, 0),
                sample_record("SCD4x", "co2", 600.0, 0),
                sample_record("altruist_urban", "pressure", 1013.25, 0),
            ),
        ),
    )
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--port",
            str(port),
            "--duration",
            "5s",
            "--expect-sensor",
            "bme680",
            "--output-dir",
            str(output_dir),
        ],
    )
    assert result.exit_code == 1
    (run_dir,) = output_dir.iterdir()
    summary = json.loads((run_dir / "summary.json").read_text())
    presence = summary["sensor_presence"]
    assert presence["status"] == "fail"
    assert presence["missing_metrics"] == []
    assert presence["missing_sensor_metrics"] == [
        {"sensor": "bme680", "metric": metric}
        for metric in ("humidity", "pressure", "temperature")
    ]
    assert "ambiguous_metrics" not in presence
    report = (run_dir / "report.txt").read_text()
    for metric in ("humidity", "pressure", "temperature"):
        assert f"bme680.{metric}" in report
