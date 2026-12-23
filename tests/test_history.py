import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from altruist_tester.artifacts import create_run_artifacts
from altruist_tester.cli import app
from altruist_tester.history import read_attempts

MAC = "010203040506"
OTHER = "0123456789AB"


def save(root, directory="a", *, slot=None, mac=MAC, **extra):
    device = dict(
        expected_mac=mac,
        status="completed",
        verdict="PASS_CANDIDATE",
        acceptance=dict(
            mode="production",
            decision="PASS",
            reason="CAPTURE_COMPLETE",
            shipment_authorized=False,
        ),
    )
    summary = dict(
        mode="production",
        duration_sec=5400,
        started_at="2026-12-01T10:00:00Z",
        finished_at="2026-12-01T11:30:00Z",
    )
    if slot:
        device.update(slot=slot, device_id=mac, model="urban")
        summary.update(batch_id=directory, devices=[device])
    else:
        device.update(device_identity=dict(device_id=mac), device_model="urban")
        summary.update(device)
    summary.update(extra)
    path = root / directory / ("batch_summary.json" if slot else "summary.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary))
    return path


def history(root, mac=MAC):
    return CliRunner().invoke(app, ["history", "--runs-dir", str(root), "--mac", mac])


def test_lookup_orders_attempts_once_and_preserves_previous_failure(tmp_path):
    prior = save(
        tmp_path,
        "z",
        started_at="2026-12-01T08:00:00Z",
        verdict="FAIL",
        acceptance=dict(
            mode="production",
            decision="FAIL",
            reason="PANIC",
            shipment_authorized=False,
        ),
        message="private diagnostic",
    )
    before = prior.read_bytes()
    save(tmp_path, "a", slot="left", previous_batch="/old/path/z")
    save(tmp_path, "a/devices/left/worker")
    save(tmp_path, "next", mac=OTHER)
    result = history(tmp_path, "01:02:03:04:05:06")
    assert result.exit_code == 0, result.output
    assert result.output.index("FAIL [PANIC]") < result.output.index(
        "PASS [CAPTURE_COMPLETE]"
    )
    assert result.output.count("technical=") == 2
    assert "previous=z" in result.output and "batch_summary.json" in result.output
    assert "private diagnostic" not in result.output
    assert prior.read_bytes() == before
    assert history(tmp_path, "0506").exit_code == 2
    assert "No matching" in history(tmp_path, "123456789abc").output


def test_batch_uart_conflict_is_searchable_by_both_macs(tmp_path):
    p = save(tmp_path, slot="left")
    data = json.loads(p.read_bytes())
    device = data["devices"][0]
    device.update(
        status="failed",
        verdict=None,
        device_id=None,
        identity_conflicts=[
            dict(source="usb", device_id=MAC),
            dict(source="serial_log", device_id=OTHER),
        ],
    )
    device["acceptance"].update(decision="HOLD", reason="identity_mismatch")
    p.write_text(json.dumps(data))
    for mac in (MAC, OTHER):
        result = history(tmp_path, mac)
        assert result.exit_code == 0
        assert "HOLD [identity_mismatch]" in result.output
        assert f"IDENTITY CONFLICT expected={MAC} observed={OTHER}" in result.output


def test_running_and_conflicting_attempts_never_supply_pass(tmp_path):
    run = create_run_artifacts(
        tmp_path,
        port=Path("/dev/fake"),
        baud=115200,
        duration_input="90m",
        duration_seconds=5400,
        mode="production",
        device_model="urban",
        expected_mac=MAC,
    )
    assert "INCOMPLETE" in history(tmp_path).output
    assert run.summary_json.is_file()
    save(
        tmp_path,
        device_identity={"device_id": OTHER},
        acceptance=dict(
            mode="production",
            decision="HOLD",
            reason="IDENTITY_CONFLICT",
            shipment_authorized=False,
        ),
    )
    for mac in (MAC, OTHER):
        result = history(tmp_path, mac)
        assert result.exit_code == 0 and "IDENTITY CONFLICT" in result.output
        assert "PASS [" not in result.output


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"device_identity": {"device_id": OTHER}},
        {"acceptance": {"decision": "PASS"}},
        {"device_model": []},
        {"started_at": "invalid"},
    ],
)
def test_bad_files_preserve_known_attempts_and_signal_incomplete(tmp_path, bad):
    save(tmp_path, "a", slot="slot\x1b[2J")
    path = save(tmp_path, "b", **bad)
    if not bad:
        path.write_text("{")
    result = history(tmp_path)
    assert result.exit_code == 2, result.output
    assert "Incomplete history" in result.output and "slot [2J" in result.output
    assert result.output.count("PASS [") == 1


def test_history_skips_nonmode_and_reports_lost_summary(tmp_path):
    (tmp_path / "batch_2026-12-01T00-00-00Z").mkdir()
    path = save(tmp_path, "legacy")
    path.write_text('{"status":"completed"}')
    rows, errors = read_attempts(tmp_path)
    assert not rows and len(errors) == 1 and "batch_" in str(errors[0])


def test_undecided_batch_requires_explicit_mac(tmp_path):
    p = save(tmp_path, "batch_1", slot="urban-010203040506", finished_at=None)
    data = json.loads(p.read_bytes())
    del data["devices"][0]["expected_mac"]
    p.write_text(json.dumps(data))
    result = history(tmp_path)
    assert result.exit_code == 2 and "Incomplete history" in result.output
    assert "technical=" not in result.output


def test_unreadable_slot_does_not_hide_other_failures(tmp_path):
    p = save(tmp_path, slot="a")
    data = json.loads(p.read_bytes())
    data["devices"].append(None)
    p.write_text(json.dumps(data))
    rows, errors = read_attempts(tmp_path)
    assert [r["expected"] for r in rows] == [MAC] and errors == [p]


def test_counts_keep_first_result_and_link_only_matching_retry(tmp_path):
    p = save(tmp_path, "original", slot="west")
    data = json.loads(p.read_bytes())
    device = data["devices"][0]
    device.update(verdict="FAIL", firmware_commit="123abcd")
    device["acceptance"].update(decision="RETEST", reason="SNAPSHOT_GAP")
    p.write_text(json.dumps(data))
    save(
        tmp_path,
        "repeat",
        slot="west",
        previous_batch="/path/original",
        started_at="2026-12-02T10:00:00Z",
        finished_at="2026-12-02T11:30:00Z",
    )
    save(
        tmp_path,
        "another",
        mac=OTHER,
        firmware_build={"last_build_event": {"commit": "123abcd"}},
    )
    result = CliRunner().invoke(app, ["history", "--runs-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "first PASS=1/2 (50.0%)" in result.output
    assert "attempts=3, planned slot minutes=270" in result.output
    assert "linked repeats: RETEST->PASS=1" in result.output
    assert "BUILD 123abcd: PASS=1, RETEST=1" in result.output
    assert MAC not in result.output


def test_missing_original_is_not_a_first_pass_or_a_proven_retest(tmp_path):
    save(tmp_path, "repeat", slot="west", previous_batch="/path/absent")
    save(tmp_path, "open", mac=OTHER, finished_at=None)
    save(tmp_path, "other-model", device_model="insight")
    result = CliRunner().invoke(app, ["history", "--runs-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "production urban | expected MACs=2 | first PASS=0/2" in result.output
    assert "INCOMPLETE=1, UNKNOWN=1" in result.output
    assert "linked repeats: UNKNOWN->PASS=1" in result.output
    assert "production insight | expected MACs=1 | first PASS=1/1" in result.output


def test_history_groups_stand_paths_across_units_but_not_tty_names(tmp_path):
    port = "/dev/serial/by-path/pci-0000:00:14.0-usb-0:1.2:1.0"
    save(tmp_path, "original", device_identity=dict(device_id=MAC, by_path=port))
    p = save(tmp_path, "batch", slot="west", mac=OTHER)
    data = json.loads(p.read_bytes())
    device = data["devices"][0]
    device.update(by_path=port, verdict="FAIL")
    device["acceptance"].update(decision="RETEST", reason="SNAPSHOT_GAP")
    p.write_text(json.dumps(data))
    for i, bad in enumerate(("/dev/ttyACM0", port + "/bad", port + "\x1b[2J", None)):
        save(tmp_path, f"next{i}", device_identity=dict(device_id=MAC, by_path=bad))

    result = CliRunner().invoke(app, ["history", "--runs-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (
        "USB pci-0000:00:14.0-usb-0:1.2:1.0 (expected MACs=2): PASS=1, RETEST=1"
        in result.output
    )
    assert "USB path unknown=4" in result.output
    for output in (result.output, history(tmp_path).output):
        assert "ttyACM" not in output and "/bad" not in output and "[2J" not in output
    assert "USB=pci-0000:00:14.0-usb-0:1.2:1.0" in history(tmp_path, OTHER).output


def test_brownout_history_requires_distinct_confirmed_devices(tmp_path):
    def record(name, mac, observed):
        save(
            tmp_path,
            name,
            mac=mac,
            verdict="FAIL",
            status="failed",
            device_identity=dict(
                device_id=observed, by_path="/dev/serial/by-path/pci-0:1.1"
            ),
            acceptance=dict(
                mode="production",
                decision="FAIL",
                reason="BROWNOUT",
                shipment_authorized=False,
            ),
        )

    args = ["history", "--runs-dir", str(tmp_path)]
    record("one", MAC, MAC)
    record("again", MAC, MAC)
    record("unknown", OTHER, None)
    record("conflict", MAC, OTHER)
    assert "Check power" not in CliRunner().invoke(app, args).output
    record("two", OTHER, OTHER)
    result = CliRunner().invoke(app, args)
    assert "BROWNOUT on USB pci-0:1.1 across 2 confirmed devices" in result.output
