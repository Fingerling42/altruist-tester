"""Offline comparisons of a completed batch. No change to device verdicts."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from heapq import merge
from pathlib import Path

from altruist_tester.artifacts import format_timestamp, load_summary, safe_artifact_name


def worker_dirs(batch_dir: Path) -> dict[str, Path]:
    """Use only the actual batch tree, never arbitrary paths stored in a summary."""
    path = batch_dir / "batch_summary.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or linked batch summary")
    summary = load_summary(path)
    if not summary.get("finished_at") or not summary.get("devices"):
        raise ValueError("Select a finished batch with device entries")
    workers = {}
    seen = set()
    for entry in summary["devices"]:
        slot = entry["slot"]
        folder = batch_dir / "devices" / safe_artifact_name(slot)
        if folder in seen or folder.is_symlink() or folder.parent.is_symlink():
            raise ValueError(f"Ambiguous directory for {slot}")
        seen.add(folder)
        runs = [p for p in folder.iterdir() if p.is_dir() and not p.is_symlink()]
        if len(runs) != 1:
            raise ValueError(f"Expected one worker run for {slot}")
        workers[slot] = runs[0]
    return workers


def _issues(slot: str, folder: Path) -> Iterator[tuple]:
    path = folder / "events.jsonl"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or linked events for {slot}")
    previous = None
    snapshots = {}
    with path.open(encoding="utf-8") as events:
        for index, line in enumerate(events, 1):
            try:
                event = json.loads(line)
                tag = event["type"]
                host = None
                if tag == "upload_event" and event["status"] == "failure":
                    fields = event["raw_fields"]
                    if fields.get("stage") == "health":
                        continue
                    code = fields.get("code", "")
                    if not re.fullmatch(r"-?[0-9]{1,10}", code):
                        continue
                    if event["channel"] == "connectivity":
                        route = fields.get("route")
                        if route not in ("legacy", "cps", "shared"):
                            route = "unclassified"
                        host = event.get("target")
                        key = f"Map {route} code={code}"
                    elif event["channel"] == "datalog":
                        key = f"datalog code={code}"
                    else:
                        continue
                elif tag == "run_failed" and event["reason"] in (
                    "serial_open_failed",
                    "serial_capture_failed",
                    "missing_serial_port",
                ):
                    key = event["reason"]
                elif tag == "serial_line_too_long":
                    key = tag
                elif tag == "sensor_observation":
                    if event.get("invalid_reason"):
                        key = "invalid UART snapshot"
                    else:
                        sensor = (event["boot_id"], event["sensor"])
                        seq = event["snapshot_seq"]
                        old = snapshots.get(sensor)
                        snapshots[sensor] = seq
                        if old is None or seq <= old + 1:
                            continue
                        key = "UART snapshot gap"
                else:
                    continue
                timestamp = datetime.fromisoformat(event["ts"])
                if timestamp.utcoffset() is None or (previous and previous > timestamp):
                    raise ValueError("unordered timestamps")
                timestamp = timestamp.astimezone(UTC)
                previous = timestamp
                yield timestamp, slot, key, host
            except (
                TypeError,
                ValueError,
                KeyError,
                AttributeError,
                RecursionError,
            ) as exc:
                raise ValueError(
                    f"Invalid event or clock at {slot} line {index}"
                ) from exc


def timing_lines(workers: dict[str, Path]) -> Iterator[str]:
    """The nearest cross-slot pair for each signal must be adjacent in time."""
    last, closest = {}, {}
    streams = (_issues(slot, folder) for slot, folder in workers.items())
    for ts, slot, key, host in merge(*streams, key=lambda e: e[0]):
        prior = last.get(key)
        last[key] = (ts, slot, host)
        if not prior or prior[1] == slot:
            continue
        delta = (ts - prior[0]).total_seconds()
        if key in closest and delta >= closest[key][0]:
            continue
        match = ""
        if key.startswith("Map "):
            relation = (
                "unknown"
                if not host or not prior[2]
                else "same"
                if host == prior[2]
                else "different"
            )
            match = f" host={relation}"
        closest[key] = (
            delta,
            f"{key}{match}: {prior[1]} {format_timestamp(prior[0])} / "
            f"{slot} {format_timestamp(ts)} (delta {delta:g}s)",
        )
    if not closest:
        yield "No comparable cross-slot failures or UART gaps recorded."
    for _, line in sorted(closest.values()):
        yield line
