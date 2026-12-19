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
