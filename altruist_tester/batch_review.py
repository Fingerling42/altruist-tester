"""Offline comparisons of a completed batch. No change to device verdicts."""

import json
import math
import re
from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from heapq import merge
from pathlib import Path
from statistics import median

from altruist_tester.artifacts import format_timestamp, load_summary, safe_artifact_name
from altruist_tester.config import parse_mac
from altruist_tester.history import build_commit
from altruist_tester.rules.defaults import normalise_metric_value


def read_batch(batch_dir: Path) -> tuple[dict[str, Path], dict[str, dict]]:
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
    return workers, {entry["slot"]: entry for entry in summary["devices"]}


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


# Use physical sensor names. Different sensors on the same board measure
# different locations. VOC estimates and acoustic levels need separate stimuli.
_ENVIRONMENT = {
    "urban": {"BME280": ("temperature", "humidity", "pressure"), "SDS": ("P1", "P2")},
    "insight": {
        "BME680": ("temperature", "humidity", "pressure"),
        "SCD4x": ("temperature", "humidity", "co2"),
    },
}


def _peer_samples(folder, identity, metrics, start, end):
    path = folder / "samples.jsonl"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or linked samples in {folder}")
    values = defaultdict(deque)
    last_seq = {}
    with path.open(encoding="utf-8") as samples:
        for index, line in enumerate(samples, 1):
            row = json.loads(line)
            key = row["sensor"], row["metric"]
            if key not in metrics or row["source"] != "serial_observation_v2":
                continue
            obs = row["observation"]
            at = datetime.fromisoformat(obs["measured_ts"])
            value = row["value"]
            if (
                obs["state"] != "ok"
                or (obs["device_id"].upper(), obs["boot_id"]) != identity
                or type(obs["seq"]) is not int
                or obs["seq"] <= last_seq.get(key, 0)
                or type(value) not in (int, float)
                or not math.isfinite(value)
                or not isinstance(row["unit"], str)
                or not row["unit"]
            ):
                raise ValueError(f"Inconsistent measurement in {folder} line {index}")
            last_seq[key] = obs["seq"]
            if start <= at < end:
                normalized = normalise_metric_value(row["metric"], value, row["unit"])
                unit = "hPa" if normalized != value else row["unit"]
                series = values[key, unit]
                if series and series[-1][0] >= at:
                    raise ValueError(f"Unordered measurement in {folder} line {index}")
                series.append((at, normalized))
    return values


def _matched_lines(series, settings, targets) -> Iterator[str]:
    """Consume each time-ordered sensor series once after reporting its median."""
    if len(series) < 3:
        yield "  Matched comparison unavailable: select at least three devices"
        return
    if not all(series.values()):
        yield "  Matched comparison unavailable: missing readings"
        return
    if len(targets) != 1 or not all(isinstance(t, str) and t.strip() for t in targets):
        yield "  Matched comparison unavailable: missing or mixed BUILD targets"
        return
    interval = (settings[0] or {}).get("measurement_interval_ms")
    if (
        type(interval) is not int
        or interval <= 0
        or any(s != settings[0] for s in settings)
    ):
        yield "  Matched comparison unavailable: missing or mixed sensor settings"
        return

    offsets = {slot: [] for slot in series}
    half_period = timedelta(milliseconds=interval) / 2
    consistent = set(series)
    count = 0
    widest = 0
    while all(series.values()):
        times = {slot: rows[0][0] for slot, rows in series.items()}
        earliest = min(times, key=times.get)
        spread = max(times.values()) - times[earliest]
        # A stale reading cannot match this group or any later one.
        if spread > timedelta(seconds=60) or spread >= half_period:
            series[earliest].popleft()
            continue
        widest = max(widest, spread.total_seconds())
        count += 1
        values = {slot: rows.popleft()[1] for slot, rows in series.items()}
        center = median(values.values())
        for slot, value in values.items():
            offsets[slot].append(value - center)
        distance = max(abs(v - center) for v in values.values())
        farthest = [
            s
            for s, v in values.items()
            if math.isclose(abs(v - center), distance, abs_tol=1e-9)
        ]
        consistent.intersection_update(farthest if len(farthest) == 1 else [])

    if not count:
        yield "  Matched rounds=0 (no shared readings within the time limit)"
        return
    yield f"  Matched rounds={count}, max spread={widest:g}s"
    for slot, deltas in offsets.items():
        yield (
            f"    {slot} matched delta={median(deltas):+g} "
            f"above={sum(d > 0 for d in deltas)} below={sum(d < 0 for d in deltas)}"
        )
    if count >= 3 and consistent:
        slot = consistent.pop()
        deltas = offsets[slot]
        if min(deltas) > 0 or max(deltas) < 0:
            side = "above" if deltas[0] > 0 else "below"
            yield (
                f"  {slot} farthest {side} in all {count} rounds. "
                "Swap positions to check whether the difference follows the unit."
            )


def peer_lines(
    workers: dict[str, Path], slots: dict[str, dict], peers: list[str], warmup: int
) -> Iterator[str]:
    if (
        len(set(peers)) != len(peers)
        or len(peers) < 2
        or not workers.keys() >= set(peers)
    ):
        raise ValueError("Select at least two distinct existing slots")
    identities = {}
    models = set()
    revisions = set()
    targets = set()
    settings = {}
    starts, ends = [], []
    for slot in peers:
        folder = workers[slot]
        path = folder / "summary.json"
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or linked summary for {slot}")
        run = load_summary(path)
        device = run["device_identity"]
        mac = parse_mac(device["usb_device_id"])
        observations = run["sensor_observations"]
        model = run["device_model"]
        build = run["firmware_build"]["last_build_event"]
        sensors = observations["sensors"]
        entry = slots[slot]
        if (
            device.get("conflicts")
            or entry.get("identity_conflicts")
            or entry["device_id"] != mac
            or entry.get("expected_mac", mac) != mac
            or entry["model"] != model
            or mac != device["device_id"]
            or run.get("expected_mac", mac) != mac
            or build["profile"] != "debug"
            or build["model"] != model
            or build_commit(run) == "unknown"
            or observations["issues"].get("reboot")
            or observations["issues"].get("identity_conflict")
            or not sensors
            or len({s["boot_id"] for s in sensors}) != 1
            or any(
                s["model"] != model or s["device_id"].upper() != mac for s in sensors
            )
        ):
            raise ValueError(f"Check identity, BUILD and boot for {slot}")
        identities[slot] = mac, sensors[0]["boot_id"]
        models.add(model)
        revisions.add(build_commit(run))
        targets.add(build.get("target"))
        settings[slot] = {s["sensor"]: s.get("settings") for s in sensors}
        started = datetime.fromisoformat(run["serial_capture_started_at"])
        starts.append(started + timedelta(seconds=warmup))
        ends.append(
            min(
                datetime.fromisoformat(run["finished_at"]),
                started + timedelta(seconds=run["duration_sec"]),
            )
        )
        yield (
            f"  {slot} {mac} {run['verdict']}: "
            f"missed={observations['missed_snapshots']} "
            f"issues={sum(observations['issues'].values())}"
        )
    if (
        len(models) != 1
        or len(revisions) != 1
        or len({mac for mac, _ in identities.values()}) != len(peers)
    ):
        raise ValueError("Use distinct devices of one model and firmware commit")
    start, end = max(starts), min(ends)
    if start >= end or start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("No common measurement window after warmup")
    model = models.pop()
    yield (
        f"{model} BUILD {revisions.pop()} | {format_timestamp(start.astimezone(UTC))} "
        f"to {format_timestamp(end.astimezone(UTC))} | descriptive medians only"
    )
    metrics = [(s, m) for s, names in _ENVIRONMENT[model].items() for m in names]
    rows = {
        s: _peer_samples(workers[s], identities[s], metrics, start, end) for s in peers
    }
    for key in metrics:
        label = ".".join(key)
        units = {unit for row in rows.values() for series, unit in row if series == key}
        if len(units) != 1:
            yield f"{label}: no comparable data (absent or mixed units)"
            continue
        unit = units.pop()
        series = {slot: row[key, unit] for slot, row in rows.items()}
        centers = {s: median(v for _, v in rows) for s, rows in series.items() if rows}
        center = median(centers.values()) if len(centers) >= 2 else None
        reference = f"{center:g}" if center is not None else "unavailable"
        yield (
            f"{label} [{unit}] median={reference}, devices={len(centers)}/{len(peers)}"
        )
        for slot, values in series.items():
            if not values:
                yield f"  {slot} missing"
                continue
            delta = f"{centers[slot] - center:+g}" if center is not None else "n/a"
            yield f"  {slot} n={len(values)} median={centers[slot]:g} delta={delta}"
        yield from _matched_lines(
            series, [settings[s].get(key[0]) for s in peers], targets
        )
