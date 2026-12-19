import json

import pytest
from typer.testing import CliRunner

from altruist_tester.cli import app
from altruist_tester.ports import SerialPortInfo
from tests.cli_helpers import (
    patch_batch_worker_processes,
    plain_output,
    worker_arg,
    write_fake_worker_summary,
)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, list | tuple):
        return f"[{', '.join(_toml_value(item) for item in value)}]"
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _write_batch_config(
    path,
    *,
    batch: dict[str, object],
    devices: list[dict[str, object]],
) -> None:
    lines = ["[batch]"]
    lines.extend(f"{key} = {_toml_value(value)}" for key, value in batch.items())
    for device in devices:
        lines.extend(("", "[[devices]]"))
        lines.extend(f"{key} = {_toml_value(value)}" for key, value in device.items())
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    "broken,returncode",
    [
        ({"status": "running"}, 0),
        ({"status": "running", "verdict": "PASS_CANDIDATE"}, 0),
        ({"status": "completed", "verdict": "unexpected"}, 0),
        ({"status": "completed", "verdict": "WARN"}, 2),
    ],
)
def test_incomplete_worker_fails_batch_and_counts_once(
    monkeypatch, tmp_path, broken, returncode
):
    profile = tmp_path / "profile.toml"
    profile.touch()
    output = tmp_path / "runs"
    cfg = tmp_path / "batch.toml"
    _write_batch_config(
        cfg,
        batch={"duration": "1s", "device_config": profile, "output_dir": output},
        devices=[
            {"slot": "left", "port": "/dev/test1"},
            {"slot": "right", "port": "/dev/test2"},
        ],
    )
    patch_batch_worker_processes(
        monkeypatch,
        returncodes_by_port={"/dev/test1": returncode},
        summaries_by_port={"/dev/test1": broken},
    )
    result = CliRunner().invoke(app, ["batch", "--config", str(cfg)])
    batch = next(output.iterdir())
    summary = json.loads((batch / "batch_summary.json").read_text())
    assert summary["verdict"] == "FAIL"
    assert summary["devices_passed"] == summary["devices_failed"] == 1
    assert summary["devices_warned"] == 0
    assert result.exit_code == 2, result.output
    if not returncode:
        assert "Incomplete worker summary" in (batch / "batch_report.txt").read_text()


@pytest.mark.parametrize("preview", [True, False])
def test_batch_rejects_colliding_slot_directories_before_creating_artifacts(
    monkeypatch, tmp_path, preview
):
    profile = tmp_path / "profile.toml"
    profile.touch()
    output = tmp_path / "runs"
    cfg = tmp_path / "batch.toml"
    _write_batch_config(
        cfg,
        batch={"duration": "1s", "device_config": profile, "output_dir": output},
        devices=[
            {"slot": "rack / 1", "port": "/dev/test1"},
            {"slot": "rack-1", "port": "/dev/test2"},
        ],
    )
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])
    result = CliRunner().invoke(
        app, ["batch", "--config", str(cfg)] + (["--dry-run"] if preview else [])
    )
    assert result.exit_code == 2, result.output
    assert "Duplicate device slot directory" in plain_output(result)
    assert not output.exists() and not started


def test_batch_dry_run_prints_planned_device_runs(monkeypatch, tmp_path):
    urban_profile = tmp_path / "urban.toml"
    insight_profile = tmp_path / "insight.toml"
    urban_profile.touch()
    insight_profile.touch()
    urban_port = tmp_path / "ttyACM0"
    urban_port.touch()
    insight_port = tmp_path / "ttyACM1"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={"duration": "24h", "baud": 9600, "output_dir": "batch-runs"},
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": urban_port,
                "config": "urban.toml",
            },
            {
                "slot": "slot-02",
                "model": "insight",
                "port": insight_port,
                "config": "insight.toml",
            },
        ],
    )
    monkeypatch.setattr(
        "altruist_tester.cli.list_serial_ports",
        lambda: [
            SerialPortInfo(
                device=str(urban_port),
                description="USB JTAG/serial debug unit",
                manufacturer="Espressif",
                serial_number="58:8C:81:40:B8:EC",
            )
        ],
    )

    result = CliRunner().invoke(
        app,
        ["batch", "--config", str(batch_config), "--dry-run"],
    )

    assert result.exit_code == 0
    output = plain_output(result)
    assert "Batch dry-run" in output
    assert "- duration: 24h (86400s)" in output
    assert "- baud: 9600" in output
    assert "- output_dir: batch-runs" in output
    assert "slot-01" in output
    assert "model: urban" in output
    assert f"port: {urban_port}" in output
    assert "port_exists: yes" in output
    assert f"config: {urban_profile}" in output
    assert "device_id=588C8140B8EC" in output
    assert "mac=58:8C:81:40:B8:EC" in output
    assert "slot-02" in output
    assert "model: insight" in output
    assert f"port: {insight_port}" in output
    assert "port_exists: no" in output
    assert f"config: {insight_profile}" in output


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("with_first_mac", [False, True])
def test_batch_require_expected_mac_rejects_missing_slots_before_side_effects(
    monkeypatch, tmp_path, dry_run, with_first_mac
):
    profile = tmp_path / "profile.toml"
    profile.touch()
    output_dir = tmp_path / "runs"
    config = tmp_path / "batch.toml"
    devices = [
        {"slot": slot, "port": f"/dev/nonexistent-{slot}"}
        for slot in ("third", "first", "second")
    ]
    if with_first_mac:
        devices[0]["expected_mac"] = "AA:BB:CC:DD:EE:FF"
    _write_batch_config(
        config,
        batch={"duration": "1s", "device_config": profile, "output_dir": output_dir},
        devices=devices,
    )
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)

    def unexpected_ports():
        pytest.fail("Missing expected MACs must fail before USB discovery")

    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", unexpected_ports)
    args = ["batch", "--config", str(config), "--require-expected-mac"]
    if dry_run:
        args.append("--dry-run")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2
    output = " ".join(plain_output(result).replace("│", " ").split())
    missing = "first, second" if with_first_mac else "third, first, second"
    assert f"Missing expected_mac for slots: {missing}." in output
    assert "--require-expected-mac" in output
    assert started == []
    assert not output_dir.exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_batch_require_expected_mac_accepts_complete_batch(
    monkeypatch, tmp_path, dry_run
):
    profile = tmp_path / "profile.toml"
    profile.touch()
    output_dir = tmp_path / "runs"
    config = tmp_path / "batch.toml"
    macs = ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"]
    _write_batch_config(
        config,
        batch={"duration": "1s", "device_config": profile, "output_dir": output_dir},
        devices=[
            {"slot": f"slot-{i}", "port": f"/dev/nonexistent-{i}", "expected_mac": mac}
            for i, mac in enumerate(macs)
        ],
    )
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])
    args = ["batch", "--config", str(config), "--require-expected-mac"]
    if dry_run:
        args.append("--dry-run")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    if dry_run:
        assert started == []
        assert not output_dir.exists()
        for mac in macs:
            assert f"expected_mac: {mac}" in plain_output(result)
    else:
        assert [worker_arg(worker.args, "--expected-mac") for worker in started] == macs
        assert output_dir.exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_batch_require_expected_mac_rejects_explicit_ports(
    monkeypatch, tmp_path, dry_run
):
    profile = tmp_path / "profile.toml"
    profile.touch()
    output_dir = tmp_path / "runs"
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)
    args = [
        "batch",
        "--port",
        "/dev/nonexistent-one",
        "--port",
        "/dev/nonexistent-two",
        "--duration",
        "1s",
        "--device-config",
        str(profile),
        "--output-dir",
        str(output_dir),
        "--require-expected-mac",
    ]
    if dry_run:
        args.append("--dry-run")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2
    output = " ".join(plain_output(result).replace("│", " ").split())
    assert "Missing expected_mac for slots: device-01, device-02." in output
    assert "Use a TOML batch config" in output
    assert started == []
    assert not output_dir.exists()


def test_batch_explicit_ports_dry_run_generates_device_slots(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    first_port = tmp_path / "ttyACM0"
    first_port.touch()
    second_port = tmp_path / "ttyACM1"
    monkeypatch.setattr("altruist_tester.cli.list_serial_ports", lambda: [])

    result = CliRunner().invoke(
        app,
        [
            "batch",
            "--port",
            first_port,
            "--port",
            second_port,
            "--duration",
            "10s",
            "--device-config",
            str(profile),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0
    output = plain_output(result)
    assert "Batch dry-run" in output
    assert "- duration: 10s (10s)" in output
    assert "- default_config:" in output
    assert "device-01" in output
    assert "device-02" in output
    assert f"port: {first_port}" in output
    assert f"port: {second_port}" in output
    assert "port_exists: yes" in output
    assert "port_exists: no" in output
    assert f"config: {profile}" in output


def test_batch_explicit_ports_run_uses_shared_device_config(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    first_port = "/dev/serial/by-path/first"
    second_port = "/dev/serial/by-path/second"
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)

    result = CliRunner().invoke(
        app,
        [
            "batch",
            "--port",
            first_port,
            "--port",
            second_port,
            "--duration",
            "10s",
            "--device-config",
            str(profile),
            "--output-dir",
            str(output_dir),
        ],
    )

    assert result.exit_code == 0
    assert len(started) == 2
    assert started[0].args[started[0].args.index("--port") + 1] == first_port
    assert started[1].args[started[1].args.index("--port") + 1] == second_port
    assert started[0].args[started[0].args.index("--config") + 1] == str(profile)
    assert started[1].args[started[1].args.index("--config") + 1] == str(profile)
    assert started[0].args[started[0].args.index("--duration") + 1] == "10s"

    batch_dir = next(output_dir.iterdir())
    assert (batch_dir / "devices" / "device-01").exists()
    assert (batch_dir / "devices" / "device-02").exists()
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["devices"][0]["slot"] == "device-01"
    assert summary["devices"][1]["slot"] == "device-02"


def test_batch_explicit_ports_requires_duration(tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()

    result = CliRunner().invoke(
        app,
        [
            "batch",
            "--port",
            "/dev/serial/by-path/first",
            "--device-config",
            str(profile),
            "--dry-run",
        ],
    )

    assert result.exit_code == 2
    assert "Specify --duration" in plain_output(result)


def test_batch_rejects_config_mixed_with_explicit_ports(tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={"duration": "1h", "device_config": profile},
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/slot-01",
            }
        ],
    )

    result = CliRunner().invoke(
        app,
        [
            "batch",
            "--config",
            str(batch_config),
            "--port",
            "/dev/serial/by-path/other",
            "--dry-run",
        ],
    )

    assert result.exit_code == 2
    assert "Use either --config or explicit --port mode" in plain_output(result)


def test_batch_runs_workers_as_subprocesses(monkeypatch, tmp_path):
    urban_profile = tmp_path / "urban.toml"
    insight_profile = tmp_path / "insight.toml"
    urban_profile.touch()
    insight_profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={"duration": "24h", "baud": 9600, "output_dir": output_dir},
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/urban",
                "config": "urban.toml",
            },
            {
                "slot": "slot-02",
                "model": "insight",
                "port": "/dev/serial/by-path/insight",
                "config": "insight.toml",
                "expected_sensors": ["scd41"],
                "expected_metrics": ["co2"],
            },
        ],
    )
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 0
    assert len(started) == 2
    assert "Started batch" in result.output
    assert "Batch completed: 2/2 workers succeeded." in result.output

    urban_command = started[0].args
    insight_command = started[1].args
    assert urban_command[1:5] == ["-u", "-m", "altruist_tester.cli", "run"]
    assert urban_command[urban_command.index("--port") + 1] == (
        "/dev/serial/by-path/urban"
    )
    assert urban_command[urban_command.index("--duration") + 1] == "24h"
    assert urban_command[urban_command.index("--baud") + 1] == "9600"
    assert urban_command[urban_command.index("--config") + 1] == str(urban_profile)
    assert urban_command[urban_command.index("--device-model") + 1] == "urban"
    assert insight_command[insight_command.index("--config") + 1] == str(
        insight_profile
    )
    assert insight_command[insight_command.index("--device-model") + 1] == "insight"
    assert "--expect-sensor" in insight_command
    assert insight_command[insight_command.index("--expect-sensor") + 1] == "scd41"
    assert "--expect-metric" in insight_command
    assert insight_command[insight_command.index("--expect-metric") + 1] == "co2"

    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["workers"][0]["returncode"] == 0
    assert summary["workers"][0]["status"] == "completed"
    assert summary["workers"][1]["returncode"] == 0
    assert (batch_dir / "devices" / "slot-01" / "worker.stdout.log").read_text() == (
        "worker stdout\n"
    )
    assert (batch_dir / "devices" / "slot-02" / "worker.stderr.log").read_text() == (
        "worker stderr\n"
    )


def test_batch_passes_wait_port_to_workers(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "24h",
            "device_config": profile,
            "output_dir": output_dir,
            "wait_port": True,
            "wait_port_timeout": "5m",
        },
        devices=[
            {"slot": "slot-01", "port": "/dev/serial/by-path/urban"},
            {"slot": "slot-02", "port": "/dev/serial/by-path/insight"},
        ],
    )
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 0
    assert len(started) == 2
    for process in started:
        assert "--wait-port" in process.args
        assert process.args[process.args.index("--wait-port-timeout") + 1] == "5m"


def test_batch_cli_wait_port_overrides_config(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "24h",
            "device_config": profile,
            "output_dir": output_dir,
        },
        devices=[{"slot": "slot-01", "port": "/dev/serial/by-path/urban"}],
    )
    started = []
    patch_batch_worker_processes(monkeypatch, started=started)

    result = CliRunner().invoke(
        app,
        [
            "batch",
            "--config",
            str(batch_config),
            "--wait-port",
            "--wait-port-timeout",
            "10m",
        ],
    )

    assert result.exit_code == 0
    assert len(started) == 1
    command = started[0].args
    assert "--wait-port" in command
    assert command[command.index("--wait-port-timeout") + 1] == "10m"


def test_batch_prints_live_progress_while_workers_run(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/slot-01",
            },
            {
                "slot": "slot-02",
                "model": "urban",
                "port": "/dev/serial/by-path/slot-02",
            },
        ],
    )

    class FakeProcess:
        def __init__(self, args, stdout, stderr, text):
            self.args = list(args)
            self.poll_count = 0
            self.summary_written = False
            stdout.write("worker stdout\n")
            stderr.write("worker stderr\n")

        def poll(self):
            self.poll_count += 1
            if self.poll_count == 1:
                return None
            if not self.summary_written:
                write_fake_worker_summary(self.args)
                self.summary_written = True
            return 0

    monkeypatch.setattr("altruist_tester.cli.subprocess.Popen", FakeProcess)
    monkeypatch.setattr("altruist_tester.cli.time.sleep", lambda seconds: None)

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 0
    output = plain_output(result)
    assert "Batch elapsed=00:00 | capture per slot=1:00:00" in output
    assert "running=2 completed=0 failed=0" in output
    assert "Slots: slot-01=running slot-02=running" in output
    assert "running=0 completed=2 failed=0" in output
    assert "Slots: slot-01=completed slot-02=completed" in output


@pytest.mark.parametrize(
    ("complete_on_poll", "stubborn"), [(1, False), (2, False), (2, True)]
)
def test_batch_interrupt_terminates_workers_and_writes_summary(
    monkeypatch, tmp_path, complete_on_poll, stubborn
):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/completes",
            },
            {
                "slot": "slot-02",
                "model": "urban",
                "port": "/dev/serial/by-path/running",
            },
        ],
    )
    processes = []

    class FakeProcess:
        def __init__(self, args, stdout, stderr, text):
            self.args = list(args)
            self.port = args[args.index("--port") + 1]
            self.returncode = None
            self.polls = 0
            self.summary_written = False
            self.terminated = False
            self.killed = False
            stdout.write("worker stdout\n")
            stderr.write("worker stderr\n")
            processes.append(self)

        def poll(self):
            self.polls += 1
            if (
                self.port == "/dev/serial/by-path/completes"
                and self.polls >= complete_on_poll
            ):
                if not self.summary_written:
                    write_fake_worker_summary(self.args)
                    self.summary_written = True
                self.returncode = 0
            return self.returncode

        def terminate(self):
            self.terminated = True
            if not stubborn:
                self.returncode = -15

        def kill(self):
            self.killed = True

        def wait(self, timeout):
            assert self.killed and timeout == 0
            self.returncode = -9
            return self.returncode

    sleep_calls = {"count": 0}

    def fake_sleep(seconds):
        if sleep_calls["count"] == 0:
            sleep_calls["count"] += 1
            raise KeyboardInterrupt
        sleep_calls["count"] += 1

    monkeypatch.setattr("altruist_tester.cli.subprocess.Popen", FakeProcess)
    monkeypatch.setattr("altruist_tester.cli.time.sleep", fake_sleep)

    if stubborn:
        monkeypatch.setattr("altruist_tester.cli.BATCH_TERMINATE_GRACE_SECONDS", 0)
    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 130
    assert "Batch interrupted: 1/2 workers completed before shutdown." in result.output
    assert processes[0].terminated is False
    assert processes[1].terminated is True
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "interrupted"
    assert summary["message"] == (
        "Batch interrupted: 1/2 workers completed before shutdown."
    )
    assert summary["workers"][0]["slot"] == "slot-01"
    assert summary["workers"][0]["status"] == "completed"
    assert summary["workers"][1]["slot"] == "slot-02"
    assert summary["workers"][1]["status"] == "interrupted"
    assert summary["workers"][1]["failure_kind"] == "interrupted"
    assert summary["workers"][1]["returncode"] == (-9 if stubborn else -15)
    assert summary["device_results"][0]["slot"] == "slot-01"
    assert summary["device_results"][0]["verdict"] == "PASS_CANDIDATE"
    assert summary["device_results"][1]["slot"] == "slot-02"
    assert summary["device_results"][1]["summary_error"] == "summary.json not found"
    assert (batch_dir / "batch_report.txt").exists()


def test_batch_returns_failure_when_any_worker_fails(monkeypatch, tmp_path):
    urban_profile = tmp_path / "urban.toml"
    insight_profile = tmp_path / "insight.toml"
    urban_profile.touch()
    insight_profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={"duration": "1h", "output_dir": output_dir},
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/urban",
                "config": "urban.toml",
            },
            {
                "slot": "slot-02",
                "model": "insight",
                "port": "/dev/serial/by-path/insight",
                "config": "insight.toml",
            },
        ],
    )
    returncodes = {
        "/dev/serial/by-path/urban": 0,
        "/dev/serial/by-path/insight": 1,
    }
    patch_batch_worker_processes(
        monkeypatch,
        returncodes_by_port=returncodes,
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 1
    assert "Batch completed: 1/2 workers succeeded." in result.output
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["workers"][0]["returncode"] == 0
    assert summary["workers"][1]["returncode"] == 1
    assert summary["workers"][1]["status"] == "failed"
    assert summary["workers"][1]["failure_kind"] == "health_check_failed"


def test_batch_collects_per_device_summary_results(monkeypatch, tmp_path):
    urban_profile = tmp_path / "urban.toml"
    insight_profile = tmp_path / "insight.toml"
    urban_profile.touch()
    insight_profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={"duration": "1h", "output_dir": output_dir},
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/urban",
                "config": "urban.toml",
            },
            {
                "slot": "slot-02",
                "model": "insight",
                "port": "/dev/serial/by-path/insight",
                "config": "insight.toml",
            },
        ],
    )

    patch_batch_worker_processes(
        monkeypatch,
        summaries_by_port={
            "/dev/serial/by-path/urban": {
                "status": "completed",
                "verdict": "PASS_CANDIDATE",
                "device_identity": {
                    "device_id": "588C8140B8EC",
                    "mac": "58:8C:81:40:B8:EC",
                    "usb_serial": "58:8C:81:40:B8:EC",
                    "by_id": "/dev/serial/by-id/usb-Espressif_588C8140B8EC",
                    "by_path": "/dev/serial/by-path/urban",
                },
                "findings": [],
                "rules": {"failed_checks": []},
                "upload_health": {"status": "ok"},
                "sensor_presence": {"status": "ok"},
            },
            "/dev/serial/by-path/insight": {
                "status": "failed",
                "verdict": "FAIL",
                "device_identity": {
                    "device_id": None,
                    "mac": "10:51:DB:01:0C:70",
                    "usb_serial": "10:51:DB:01:0C:70",
                    "by_id": "/dev/serial/by-id/usb-Espressif_1051DB010C70",
                    "by_path": "/dev/serial/by-path/insight",
                    "conflicts": [
                        {"source": "serial_log", "device_id": "AABBCCDDEEFF"},
                        {"source": "usb", "device_id": "1051DB010C70"},
                    ],
                },
                "findings": [
                    {
                        "severity": "fail",
                        "code": "MISSING_SENSOR_METRIC",
                        "message": "Missing expected sensor metrics: co2",
                    }
                ],
                "rules": {"failed_checks": ["sensor_presence"]},
                "upload_health": {"status": "warn"},
                "sensor_presence": {"status": "fail"},
            },
        },
        reports_by_port={
            "/dev/serial/by-path/urban": "device report\n",
            "/dev/serial/by-path/insight": "device report\n",
        },
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 1
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["verdict"] == "FAIL"
    assert summary["devices_total"] == 2
    assert summary["devices_passed"] == 1
    assert summary["devices_warned"] == 0
    assert summary["devices_failed"] == 1
    assert summary["devices"][0]["slot"] == "slot-01"
    assert summary["devices"][0]["device_id"] == "588C8140B8EC"
    assert summary["devices"][0]["usb_serial"] == "58:8C:81:40:B8:EC"
    assert summary["devices"][0]["by_id"].endswith("usb-Espressif_588C8140B8EC")
    assert summary["devices"][0]["by_path"] == "/dev/serial/by-path/urban"
    assert summary["devices"][0]["identity_conflicts"] == []
    assert summary["devices"][0]["verdict"] == "PASS_CANDIDATE"
    assert summary["devices"][1]["slot"] == "slot-02"
    assert summary["devices"][1]["device_id"] is None
    assert summary["devices"][1]["mac"] == "10:51:DB:01:0C:70"
    assert summary["devices"][1]["usb_serial"] == "10:51:DB:01:0C:70"
    assert summary["devices"][1]["by_id"].endswith("usb-Espressif_1051DB010C70")
    assert summary["devices"][1]["by_path"] == "/dev/serial/by-path/insight"
    assert summary["devices"][1]["identity_conflicts"] == [
        {"source": "serial_log", "device_id": "AABBCCDDEEFF"},
        {"source": "usb", "device_id": "1051DB010C70"},
    ]
    assert summary["devices"][1]["verdict"] == "FAIL"
    assert summary["devices"][1]["report_txt"].endswith("/report.txt")
    assert summary["devices"][1]["finding_messages"] == [
        "MISSING_SENSOR_METRIC: Missing expected sensor metrics: co2"
    ]
    assert len(summary["device_results"]) == 2
    assert summary["device_results"][0]["slot"] == "slot-01"
    assert summary["device_results"][0]["model"] == "urban"
    assert summary["device_results"][0]["verdict"] == "PASS_CANDIDATE"
    assert summary["device_results"][0]["device_identity"]["device_id"] == (
        "588C8140B8EC"
    )
    assert summary["device_results"][0]["findings_count"] == 0
    assert summary["device_results"][1]["slot"] == "slot-02"
    assert summary["device_results"][1]["model"] == "insight"
    assert summary["device_results"][1]["verdict"] == "FAIL"
    assert summary["device_results"][1]["failed_checks"] == ["sensor_presence"]
    assert summary["device_results"][1]["report_txt"].endswith("/report.txt")
    assert summary["device_results"][1]["upload_health"]["status"] == "warn"
    assert summary["device_results"][1]["sensor_presence"]["status"] == "fail"
    report = (batch_dir / "batch_report.txt").read_text()
    assert "Verdict: FAIL" in report
    assert "Devices: 2 total, 1 pass, 0 warn, 1 fail" in report
    assert "- slot-01 588C8140B8EC PASS_CANDIDATE (urban, 0 findings)" in report
    assert "- slot-02 10:51:DB:01:0C:70 FAIL (insight, 1 findings)" in report
    assert "usb serial: 58:8C:81:40:B8:EC" in report
    assert "by-id: /dev/serial/by-id/usb-Espressif_588C8140B8EC" in report
    assert "by-path: /dev/serial/by-path/insight" in report
    assert "identity warning: conflicting identity sources" in report
    assert "serial_log: AABBCCDDEEFF" in report
    assert "failed checks: sensor_presence" in report
    assert "report:" in report
    assert "MISSING_SENSOR_METRIC: Missing expected sensor metrics: co2" in report


def test_batch_summary_verdict_warns_without_failures(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/pass",
            },
            {
                "slot": "slot-02",
                "model": "urban",
                "port": "/dev/serial/by-path/warn",
            },
        ],
    )
    patch_batch_worker_processes(
        monkeypatch,
        summaries_by_port={
            "/dev/serial/by-path/warn": {
                "status": "completed",
                "verdict": "WARN",
                "device_identity": {},
                "findings": [{"severity": "warn"}],
                "rules": {"failed_checks": []},
            },
        },
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 0
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["verdict"] == "WARN"
    assert summary["devices_total"] == 2
    assert summary["devices_passed"] == 1
    assert summary["devices_warned"] == 1
    assert summary["devices_failed"] == 0


def test_batch_report_lists_all_device_findings(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/failing",
            }
        ],
    )

    findings = [
        {
            "severity": "fail",
            "code": f"CHECK_{index}",
            "message": f"Finding {index}",
        }
        for index in range(1, 6)
    ]
    patch_batch_worker_processes(
        monkeypatch,
        summaries_by_port={
            "/dev/serial/by-path/failing": {
                "status": "failed",
                "verdict": "FAIL",
                "device_identity": {},
                "findings": findings,
                "sd_diagnostics": {
                    "mounts": 0,
                    "remount_attempts": 0,
                    "csv_writes": 2,
                    "csv_verified": {"SCD4x": 2},
                    "errors": 0,
                    "last_csv_line": 12,
                    "last_error_line": None,
                    "last_error_reason": None,
                },
                "sensor_observations": {
                    "snapshot_counts": {
                        "SDS": {"first_seq": 2, "received": 15, "missed": 1}
                    }
                },
                "map_sends": {
                    "routes": {
                        "legacy": {
                            "attempt": 2,
                            "failure": 0,
                            "success": 2,
                            "http": {"200": 2},
                            "valid_attempts": 2,
                            "accepted": 2,
                            "success_rate": 1.0,
                            "pending": 0,
                            "unpaired": 0,
                            "ambiguous": 0,
                            "targets": ["test"],
                            "reasons": {},
                        }
                    },
                    "successes": 2,
                    "fallback_successes": 0,
                    "failures": 0,
                    "incomplete": 0,
                    "unclassified_events": 0,
                },
                "upload_health": {
                    "map_check": {
                        "route": "cps",
                        "mode": "optional",
                        "status": "unconfirmed",
                        "reason": "CPS_ACCEPTANCE_MISSING",
                        "evidence": "accepted",
                        "count": 0,
                    },
                    "channels": {
                        "datalog": {
                            "attempts": 1,
                            "failures": 1,
                            "successes": 0,
                            "rpc_codes": {"1010": 1},
                            "last_reason": "unverified response",
                        }
                    },
                },
                "measurement_coverage": {
                    "slow": {"SDS.P1": {"fresh": 17, "nominal": 18, "percent": 94.4}},
                    "recovery": {
                        "SDS.main": {
                            "failed": 1,
                            "reasons": ["timeout"],
                            "last_failed_ms": 923456,
                            "missing_reasons": 0,
                            "recovered_ms": 1223456,
                            "timely_streak": 3,
                        }
                    },
                    "microphone": {
                        "blocks": 750,
                        "windows": 1,
                        "min_rate_hz": 2.5,
                        "failed": 0,
                    },
                },
                "rules": {"failed_checks": ["sensor_presence"]},
            },
        },
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 1
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["devices"][0]["findings_count"] == 5
    assert summary["devices"][0]["finding_messages"] == [
        f"CHECK_{index}: Finding {index}" for index in range(1, 6)
    ]
    report = (batch_dir / "batch_report.txt").read_text()
    assert summary["devices"][0]["sd_diagnostics"]["last_csv_line"] == 12
    assert (
        "SD UART: mounts=0, remount attempts=0, CSV writes=2, subsystem errors=0"
        in report
    )
    assert "Last SD subsystem error" not in report
    assert "SD CSV readback verified: SCD4x=2" in report
    assert summary["devices"][0]["snapshot_counts"]["SDS"]["missed"] == 1
    assert "SDS UART snapshots: 15 received, 1 missed, first seq 2" in report
    assert "17/18 (94.4%) fresh per metric" in report
    assert "Map legacy: 2 attempts, 2 successes" in report
    assert "Matched HTTP successes: 2/2 (100.0%)" in report
    assert "Map check: cps optional unconfirmed" in report
    assert summary["devices"][0]["map_check"]["reason"] == "CPS_ACCEPTANCE_MISSING"
    assert (
        summary["device_results"][0]["upload_health"]["map_check"]
        == summary["devices"][0]["map_check"]
    )
    assert "Datalog: 1 attempts, 0 successes, 1 failures" in report
    assert "RPC 1010 x1" in report and "unverified response" not in report
    assert summary["devices"][0]["datalog"] == {
        "attempts": 1,
        "successes": 0,
        "failures": 1,
        "rpc_codes": {"1010": 1},
    }
    assert "SDS.main: 1 failed cycle(s) (timeout, 0 unseen)" in report
    assert "recovery at 1223456 ms, 3 consecutive timely readings" in report
    assert "750 good blocks, 0 failed, 1 full windows, min rate 2.50 Hz" in report
    assert summary["devices"][0]["measurement_coverage"]["microphone"]["blocks"] == 750
    for index in range(1, 6):
        assert f"CHECK_{index}: Finding {index}" in report


def test_batch_warns_when_device_identity_is_missing(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/urban",
            }
        ],
    )
    patch_batch_worker_processes(
        monkeypatch,
        summaries_by_port={
            "/dev/serial/by-path/urban": {
                "status": "completed",
                "verdict": "PASS_CANDIDATE",
                "findings": [],
                "rules": {"failed_checks": []},
            },
        },
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 0
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "completed"
    assert summary["verdict"] == "PASS_CANDIDATE"
    assert summary["devices_failed"] == 0
    assert summary["devices"][0]["slot"] == "slot-01"
    assert summary["devices"][0]["device_id"] is None
    assert summary["devices"][0]["mac"] is None
    assert summary["devices"][0]["usb_serial"] is None
    assert summary["devices"][0]["by_id"] is None
    assert summary["devices"][0]["by_path"] is None
    assert summary["devices"][0]["identity_conflicts"] == []
    report = (batch_dir / "batch_report.txt").read_text()
    assert "- slot-01 unknown-device PASS_CANDIDATE (urban, 0 findings)" in report
    assert "identity warning: identity was not resolved" in report


def test_batch_marks_worker_exit_2_as_infrastructure_failure(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/missing",
            },
            {
                "slot": "slot-02",
                "model": "urban",
                "port": "/dev/serial/by-path/working",
            },
        ],
    )
    returncodes = {
        "/dev/serial/by-path/missing": 2,
        "/dev/serial/by-path/working": 0,
    }
    patch_batch_worker_processes(
        monkeypatch,
        returncodes_by_port=returncodes,
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 2
    assert "slot-01 finished with exit code 2." in result.output
    assert "slot-02 finished with exit code 0." in result.output
    assert "Batch completed: 1/2 workers succeeded." in result.output
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["workers"][0]["slot"] == "slot-01"
    assert summary["workers"][0]["returncode"] == 2
    assert summary["workers"][0]["failure_kind"] == "infrastructure_or_config_failed"
    assert summary["workers"][1]["slot"] == "slot-02"
    assert summary["workers"][1]["returncode"] == 0
    assert summary["verdict"] == "FAIL"
    assert summary["devices_failed"] == 1


def test_batch_records_worker_start_failure_and_continues(monkeypatch, tmp_path):
    profile = tmp_path / "urban.toml"
    profile.touch()
    output_dir = tmp_path / "batch-runs"
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={
            "duration": "1h",
            "output_dir": output_dir,
            "device_config": "urban.toml",
        },
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/start-fails",
            },
            {
                "slot": "slot-02",
                "model": "urban",
                "port": "/dev/serial/by-path/working",
            },
        ],
    )
    patch_batch_worker_processes(
        monkeypatch,
        start_failures_by_port={
            "/dev/serial/by-path/start-fails": "cannot exec worker",
        },
    )

    result = CliRunner().invoke(app, ["batch", "--config", str(batch_config)])

    assert result.exit_code == 2
    assert "slot-01 could not start: cannot exec worker" in result.output
    assert "slot-02 finished with exit code 0." in result.output
    batch_dir = next(output_dir.iterdir())
    summary = json.loads((batch_dir / "batch_summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["workers"][0]["slot"] == "slot-01"
    assert summary["workers"][0]["returncode"] is None
    assert summary["workers"][0]["failure_kind"] == "worker_start_failed"
    assert summary["workers"][0]["error"] == "cannot exec worker"
    assert summary["workers"][1]["slot"] == "slot-02"
    assert summary["workers"][1]["returncode"] == 0
    assert summary["verdict"] == "FAIL"
    assert summary["devices_failed"] == 1
    stderr_log = batch_dir / "devices" / "slot-01" / "worker.stderr.log"
    assert stderr_log.read_text() == "Could not start worker: cannot exec worker\n"


def test_batch_dry_run_rejects_invalid_config(tmp_path):
    batch_config = tmp_path / "batch.toml"
    _write_batch_config(
        batch_config,
        batch={"duration": "1h"},
        devices=[
            {
                "slot": "slot-01",
                "model": "urban",
                "port": "/dev/serial/by-path/slot-01",
            }
        ],
    )

    result = CliRunner().invoke(
        app,
        ["batch", "--config", str(batch_config), "--dry-run"],
    )

    assert result.exit_code == 2
    assert "devices[0].config is required" in plain_output(result)


def test_batch_unsuitable_firmware_isolated_from_debug_slot(monkeypatch, tmp_path):
    output_dir = tmp_path / "runs"
    profile = tmp_path / "profile.toml"
    profile.touch()
    config = tmp_path / "batch.toml"
    _write_batch_config(
        config,
        batch={"duration": "5s", "output_dir": output_dir},
        devices=[
            {
                "slot": "release",
                "model": "urban",
                "port": "/dev/release",
                "config": profile,
            },
            {
                "slot": "debug",
                "model": "insight",
                "port": "/dev/debug",
                "config": profile,
            },
        ],
    )
    started = []
    patch_batch_worker_processes(
        monkeypatch,
        started=started,
        returncodes_by_port={"/dev/release": 2},
        summaries_by_port={
            "/dev/release": {
                "status": "failed",
                "message": "Firmware profile release: sensor health was not evaluated",
            },
        },
    )
    result = CliRunner().invoke(app, ["batch", "--config", str(config)])
    assert result.exit_code == 2
    assert len(started) == 2
    summary = json.loads(
        (next(output_dir.iterdir()) / "batch_summary.json").read_text()
    )
    release, debug = summary["devices"]
    assert release["worker_returncode"] == 2
    assert release["verdict"] is None
    assert "not evaluated" in release["worker_error"]
    assert debug["worker_returncode"] == 0
    assert debug["verdict"] == "PASS_CANDIDATE"
