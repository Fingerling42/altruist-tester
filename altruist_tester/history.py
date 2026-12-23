"""Read the top-level acceptance results without following artifact paths."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from altruist_tester.artifacts import load_summary
from altruist_tester.config import (
    ACCEPTANCE_WINDOWS,
    BATCH_DEVICE_MODELS,
    PRODUCTION_REPEAT_SECONDS,
    parse_mac,
)
from altruist_tester.parsers.build_events import commit_id


def build_commit(summary: dict) -> str:
    """Expose the reported revision only, without raw BUILD fields."""
    build = summary.get("firmware_build")
    event = build.get("last_build_event") if isinstance(build, dict) else None
    commit = (
        event.get("commit")
        if isinstance(event, dict)
        else summary.get("firmware_commit")
    )
    return commit_id(commit) or "unknown"


def _attempt(summary: dict, device: dict, path: Path) -> dict:
    mode = summary["mode"]
    expected = parse_mac(device["expected_mac"])
    batch = "batch_id" in summary
    identity = device if batch else device.get("device_identity") or {}
    observed = identity.get("device_id")
    if observed is not None:
        observed = parse_mac(observed)
    conflicts = identity.get("identity_conflicts" if batch else "conflicts")
    conflict = bool(conflicts or (observed and observed != expected))
    if conflicts and not observed:
        # A conflicting USB/UART pair intentionally has no resolved device_id.
        others = {parse_mac(item["device_id"]) for item in conflicts} - {expected}
        if len(others) == 1:
            observed = others.pop()
    model = device["model" if batch else "device_model"]
    slot = device["slot"] if batch else "-"
    if (
        model not in BATCH_DEVICE_MODELS
        or not isinstance(slot, str)
        or not slot.strip()
        or device.get("verdict") not in (None, "FAIL", "WARN", "PASS_CANDIDATE")
    ):
        raise ValueError("invalid device summary")
    choice = device.get("acceptance") or {}
    action = choice.get("decision")
    reason = choice.get("reason")
    if not summary.get("finished_at"):
        action, reason = "INCOMPLETE", "NO_FINAL_SUMMARY"
    elif (
        choice.get("mode") != mode
        or choice.get("shipment_authorized") is not False
        or action not in ("PASS", "RETEST", "HOLD", "FAIL")
        or not isinstance(reason, str)
        or not re.fullmatch(r"[a-zA-Z0-9_]+", reason)
        or (
            action == "PASS"
            and (
                observed != expected
                or conflict
                or device.get("verdict") != "PASS_CANDIDATE"
                or device.get("status") != "completed"
            )
        )
    ):
        raise ValueError("invalid acceptance decision")
    previous = device.get("previous_batch") or summary.get("previous_batch")
    path_id = identity.get("by_path")
    port = (
        re.fullmatch(r"/dev/serial/by-path/([A-Za-z0-9_:.-]+)", path_id)
        if isinstance(path_id, str)
        else None
    )
    return dict(
        path=path,
        usb_path=port[1] if port else None,
        batch_id=summary.get("batch_id"),
        commit=build_commit(device),
        started=summary["started_at"],
        mode=mode,
        model=model,
        slot=slot,
        expected=expected,
        observed=observed,
        conflict=conflict,
        decision=action,
        reason=reason,
        verdict=device.get("verdict") or "-",
        duration=summary["duration_sec"],
        previous=Path(previous).name if previous else None,
    )


def read_attempts(root: Path) -> tuple[list[dict], list[Path]]:
    """One result per slot or standalone run. Never count the nested workers twice."""
    attempts, unreadable = [], []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        batch = folder / "batch_summary.json"
        path = batch if batch.exists() else folder / "summary.json"
        if not path.exists() and not re.match(
            r"^(batch_)?\d{4}-\d{2}-\d{2}T", folder.name
        ):
            continue
        try:
            if path.is_symlink():
                raise ValueError("unexpected link")
            summary = load_summary(path)
            if "mode" not in summary:
                continue
            started = datetime.fromisoformat(summary["started_at"])
            _, minimum, maximum = ACCEPTANCE_WINDOWS[summary["mode"]]
            if (
                started.utcoffset() is None
                or (
                    summary.get("finished_at")
                    and datetime.fromisoformat(summary["finished_at"]) < started
                )
                or type(summary["duration_sec"]) is not int
                or not minimum <= summary["duration_sec"] <= maximum
                or (path == batch) != ("batch_id" in summary)
                or (path == batch and not isinstance(summary["batch_id"], str))
            ):
                raise ValueError("invalid acceptance summary")
            devices = summary["devices"] if path == batch else [summary]
            if (
                not isinstance(devices, list)
                or not devices
                or len(devices) != summary.get("devices_total", len(devices))
            ):
                raise ValueError("missing devices")
            for device in devices:
                try:
                    attempts.append(_attempt(summary, device, path))
                except (KeyError, ValueError, TypeError, AttributeError):
                    if path not in unreadable:
                        unreadable.append(path)
        except (OSError, KeyError, ValueError, TypeError, RecursionError):
            unreadable.append(path)
    attempts.sort(key=lambda row: datetime.fromisoformat(row["started"]))
    return attempts, unreadable


def _counts(values) -> str:
    return ", ".join(f"{key}={count}" for key, count in sorted(Counter(values).items()))


def quality_lines(attempts: list[dict]) -> Iterator[str]:
    """Keep first recorded results and explicit repeat outcomes separate."""
    groups = defaultdict(list)
    brownouts = defaultdict(set)
    for row in attempts:
        if (
            row["usb_path"]
            and row["observed"]
            and not row["conflict"]
            and row["decision"] == "FAIL"
            and row["reason"] == "BROWNOUT"
        ):
            brownouts[row["usb_path"]].add(row["observed"])
        groups[row["mode"], row["model"]].append(row)
    for port, units in sorted(brownouts.items()):
        if len(units) >= 2:
            yield (
                f"Check power and cable: BROWNOUT on USB {port} across {len(units)} "
                "confirmed devices. Verify the same stand was used."
            )
    for (mode, model), rows in sorted(groups.items()):
        first = {}
        previous = {}
        repeats = []
        builds = defaultdict(list)
        ports = defaultdict(list)
        for row in rows:
            mac = row["expected"]
            result = "CONFLICT" if row["conflict"] else row["decision"]
            first.setdefault(mac, "UNKNOWN" if row["previous"] else result)
            builds[row["commit"]].append(result)
            ports[row["usb_path"]].append((mac, result))
            key = row["slot"], mac, row["duration"]
            if row["previous"]:
                prior = previous.get((row["previous"], key), "UNKNOWN")
                repeats.append(f"{prior}->{result}")
            if row["batch_id"]:
                # Recovery repeats take 90 min even after a shorter production.
                if mode == "production" and row["reason"] == "SENSOR_RECOVERY_RETEST":
                    key = row["slot"], mac, PRODUCTION_REPEAT_SECONDS
                previous[row["batch_id"], key] = result
        passed = sum(outcome == "PASS" for outcome in first.values())
        yield (
            f"{mode} {model} | expected MACs={len(first)} | "
            f"first PASS={passed}/{len(first)} ({passed / len(first):.1%}) | "
            f"first results: {_counts(first.values())}"
        )
        minutes = sum(r["duration"] for r in rows) / 60
        yield (
            f"  attempts={len(rows)}, planned slot minutes={minutes:g}, "
            f"unconfirmed ID={sum(not r['observed'] for r in rows)}"
        )
        for commit, outcomes in sorted(builds.items()):
            yield f"  BUILD {commit}: {_counts(outcomes)}"
        unknown = ports.pop(None, [])
        for port, observations in sorted(ports.items()):
            macs = {mac for mac, _ in observations}
            yield (
                f"  USB {port} (expected MACs={len(macs)}): "
                f"{_counts(result for _, result in observations)}"
            )
        if unknown:
            yield f"  USB path unknown={len(unknown)}"
        if repeats:
            yield f"  linked repeats: {_counts(repeats)}"
