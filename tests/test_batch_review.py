import json

import pytest
from typer.testing import CliRunner

from altruist_tester.cli import app


def batch(root, rows):
    summary = dict(finished_at="2026-12-19T02:00:00Z", devices=[])
    for slot, events in rows.items():
        path = root / "devices" / slot / "run"
        path.mkdir(parents=True)
        summary["devices"].append(dict(slot=slot, run_dir="/invalid/stored/path"))
        (path / "events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events)
        )
    (root / "batch_summary.json").write_text(json.dumps(summary))


def failed(sec, host="private-host", route="legacy", channel="connectivity", **fields):
    return dict(
        type="upload_event",
        channel=channel,
        status="failure",
        target=host,
        raw_fields={"route": route, "code": "500", **fields},
        ts=f"2026-12-19T00:00:{sec:06.3f}Z",
    )


def review(root):
    return CliRunner().invoke(app, ["batch-review", str(root)])


def test_closest_receipt_uses_distinct_slots_same_route_and_code(tmp_path):
    batch(
        tmp_path,
        {
            "one": [
                failed(1),
                failed(1.5),
                failed(2, stage="health"),
                failed(9, route="cps"),
            ],
            "two": [
                failed(2.155, "another-host"),
                failed(9.001),
                failed(10, code="401"),
            ],
            "three": [failed(10, channel="datalog")],
        },
    )
    result = review(tmp_path)
    assert result.exit_code == 0, result.output
    assert "Map legacy code=500 host=different" in result.output
    assert "delta 0.655s" in result.output
    assert "private-host" not in result.output and "another-host" not in result.output
    assert "401" not in result.output and "cps" not in result.output


def test_separate_uart_gaps_boot_boundaries_and_capture_loss(tmp_path):
    def snap(sec, seq, boot="1"):
        return dict(
            type="sensor_observation",
            sensor="SDS",
            boot_id=boot,
            snapshot_seq=seq,
            ts=f"2026-12-19T00:00:0{sec}Z",
        )

    lost = dict(
        type="run_failed", reason="serial_capture_failed", ts="2026-12-19T00:00:08Z"
    )
    batch(
        tmp_path,
        {
            "a": [snap(1, 1), snap(2, 5), lost],
            "b": [snap(1, 1), snap(2, 3, "2"), snap(4, 6, "2"), lost],
        },
    )
    result = review(tmp_path)
    assert result.exit_code == 0, result.output
    assert "UART snapshot gap" in result.output and "delta 2s" in result.output
    assert "serial_capture_failed" in result.output and "delta 0s" in result.output


@pytest.mark.parametrize(
    "issue", ["reverse", "truncated", "missing", "unfinished", "duplicate"]
)
def test_review_does_not_claim_negative_evidence_on_read_failure(tmp_path, issue):
    batch(tmp_path, {"one": [failed(1)], "two": [failed(2)]})
    path = tmp_path / "devices" / "two" / "run" / "events.jsonl"
    if issue == "truncated":
        path.write_text("{")
    elif issue == "reverse":
        path.write_text(path.read_text() + json.dumps(failed(1)))
    elif issue == "unfinished":
        (tmp_path / "batch_summary.json").write_text("{}")
    elif issue == "duplicate":
        (path.parent.parent / "extra").mkdir()
    else:
        path.unlink()
    result = review(tmp_path)
    assert result.exit_code == 2, result.output
    assert "No comparable" not in result.output


def make_peers(root):
    batch(root, {"one": [], "two": [], "three": []})
    path = root / "batch_summary.json"
    data = json.loads(path.read_text())
    for i, entry in enumerate(data["devices"]):
        mac = f"01020304050{i}"
        entry.update(device_id=mac, model="urban", expected_mac=mac)
        folder = root / "devices" / entry["slot"] / "run"
        summary = dict(
            device_identity=dict(usb_device_id=mac, device_id=mac),
            device_model="urban",
            firmware_build={
                "last_build_event": dict(
                    model="urban", profile="debug", commit="1234567"
                )
            },
            sensor_observations=dict(
                issues={},
                missed_snapshots=0,
                sensors=[dict(boot_id="boot", model="urban", device_id=mac)],
            ),
            serial_capture_started_at=f"2026-12-19T00:0{i}:00Z",
            duration_sec=5400,
            finished_at="2026-12-19T01:30:01Z",
            verdict="WARN",
        )
        (folder / "summary.json").write_text(json.dumps(summary))
        with (folder / "samples.jsonl").open("w") as out:
            for seq, value in enumerate(
                [[99999, 100100, 100300, 100500], [99999, 101000], [99999]][i], 1
            ):
                row = dict(
                    sensor="BME280",
                    metric="pressure",
                    source="serial_observation_v2",
                    unit="hPa" if i == 0 else "Pa",
                    value=value,
                    observation=dict(
                        state="ok",
                        seq=seq,
                        device_id=mac,
                        boot_id="boot",
                        measured_ts=f"2026-12-19T00:3{seq}:00Z",
                    ),
                )
                out.write(json.dumps(row) + "\n")
    path.write_text(json.dumps(data))


def peers(root, *names, warmup="30m"):
    args = ["batch-review", str(root), "--warmup", warmup]
    for name in names:
        args += ["--peer", name]
    return CliRunner().invoke(app, args)


def test_peer_median_uses_common_window_each_slot_once_and_hpa(tmp_path):
    make_peers(tmp_path)
    result = peers(tmp_path, "one", "two", "three")
    assert result.exit_code == 0, result.output
    assert "BME280.pressure [hPa] median=1006.5, devices=2/3" in result.output
    assert "one n=3 median=1003 delta=-3.5" in result.output
    assert "two n=1 median=1010 delta=+3.5" in result.output
    assert "three missing" in result.output
    assert "BME280.temperature: no comparable data" in result.output
    assert "median=" not in review(tmp_path).output


@pytest.mark.parametrize(
    "case",
    [
        "model",
        "clock",
        "identity",
        "boot",
        "sample",
        "commit",
        "duplicate",
        "single",
        "unknown",
        "window",
    ],
)
def test_peer_comparison_rejects_mismatched_evidence(tmp_path, case):
    make_peers(tmp_path)
    folder = tmp_path / "devices" / "one" / "run"
    path = folder / "summary.json"
    data = json.loads(path.read_text())
    if case == "model":
        data["device_model"] = "insight"
    if case == "clock":
        data["serial_capture_started_at"] = "invalid"
    if case == "identity":
        data["device_identity"]["usb_device_id"] = "010203040501"
    if case == "boot":
        data["sensor_observations"]["issues"] = {"reboot": 1}
    if case == "sample":
        samples = folder / "samples.jsonl"
        samples.write_bytes(samples.read_bytes() * 2)
    if case == "commit":
        data["firmware_build"]["last_build_event"]["commit"] = "1234568"
    path.write_text(json.dumps(data))
    names = {
        "duplicate": ["one", "one"],
        "unknown": ["one", "absent"],
        "single": ["one"],
    }.get(case, ["one", "two"])
    result = peers(tmp_path, *names, warmup="90m" if case == "window" else "30m")
    assert result.exit_code == 2, result.output
    assert "median=" not in result.output
