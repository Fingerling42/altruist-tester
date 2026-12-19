"""Read the top-level acceptance results without following artifact paths."""

import re
from datetime import datetime
from pathlib import Path

from altruist_tester.artifacts import load_summary
from altruist_tester.config import ACCEPTANCE_WINDOWS, BATCH_DEVICE_MODELS, parse_mac


def _attempt(summary: dict, device: dict, path: Path) -> dict:
    mode = summary["mode"]
    expected = parse_mac(device["expected_mac"])
    batch = "batch_id" in summary
    identity = device if batch else device.get("device_identity") or {}
    observed = identity.get("device_id")
    if observed is not None:
        observed = parse_mac(observed)
    conflict = bool(
        identity.get("identity_conflicts" if batch else "conflicts")
        or (observed and observed != expected)
    )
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
    return dict(
        path=path,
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
        previous=Path(summary["previous_batch"]).name
        if summary.get("previous_batch")
        else None,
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
