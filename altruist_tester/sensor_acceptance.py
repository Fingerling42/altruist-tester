"""Capture evidence for UART v2 timing, failure budgets and audio coverage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from altruist_tester.rules.cadence import SensorCadenceFinding, SensorCadenceReport
from altruist_tester.rules.presence import canonical_metric_name
from altruist_tester.sensor_contract import METRICS, VOC_ESTIMATES, metric_channel

DAY_MS = 86400000


def finding(severity: str, code: str, message: str) -> dict:
    return dict(
        severity=severity, code=code, message=message, rule="sensor_observations"
    )


def elapsed(reference: datetime | None, received: str) -> float:
    return (
        max(0, (reference - datetime.fromisoformat(received)).total_seconds())
        if reference
        else 0
    )


@dataclass(slots=True)
class SensorAcceptanceLedger:
    """Retain bounded evidence; recovery never clears a capture finding."""

    activity_only: tuple[str, ...] = ()
    started_at: datetime | None = None
    sensors: dict = field(default_factory=dict)
    findings: dict = field(default_factory=dict)

    def note(self, key: tuple, severity: str, code: str, message: str) -> None:
        previous = self.findings.get(key)
        if previous is None or previous["severity"] != "fail":
            self.findings[key] = finding(severity, code, message)

    def feed(self, snapshot: dict, previous: dict | None, received: datetime) -> None:
        if self.started_at is None:
            self.started_at = received
        sensor, boot = snapshot["sensor"], snapshot["boot_id"]
        now = snapshot["time_ms"]
        key = boot, sensor
        first = key not in self.sensors
        state = self.sensors.setdefault(
            key,
            dict(
                sensor=sensor,
                boot_id=boot,
                baseline_ms=now,
                estimated_start_ms=now
                - max(0, (received - self.started_at).total_seconds()) * 1000,
                baseline_failed={
                    k: c["failed_total"] for k, c in snapshot["channels"].items()
                },
                failure_reasons=[],
                metrics={},
                channels={},
                full_noise_windows=0,
                last_window_seq=0,
            ),
        )
        state["failure_reasons"] = sorted(
            set(state["failure_reasons"])
            | {r["reason"] for r in snapshot["failures"]["recent"]}
            | {
                c["reason"]
                for c in snapshot["channels"].values()
                if c["state"] == "error"
            }
        )
        since_start = max(0, (received - self.started_at).total_seconds())
        # A first receipt only estimates device time at capture start. Failures
        # on/after that boundary are uncertain until a counter baseline exists.
        estimated_start = state["estimated_start_ms"]
        if "gas_reading" in snapshot:
            gas = snapshot["channels"]["gas"]
            last = max(gas["last_ok_ms"] or 0, gas["last_failed_ms"] or 0)
            if last >= estimated_start and (
                not previous or previous["cycle_seq"] < snapshot["cycle_seq"]
            ):
                counts = state.setdefault(
                    "gas_readings",
                    dict(
                        valid=0,
                        updated=0,
                        warming=0,
                        cooling=0,
                        unavailable=0,
                        initial_wait=0,
                    ),
                )
                result = (
                    snapshot["gas_reading"]["voc"]
                    if gas["state"] == "ok"
                    else "unavailable"
                )
                counts[result] += 1
                if gas["state"] == "ok":
                    counts["valid"] += 1
                if result in {"warming", "cooling"} and any(
                    m["metric"] == "voc_ppb" and not m["seq"]
                    for m in snapshot["metrics"]
                ):
                    counts["initial_wait"] += 1
        for name, channel in snapshot["channels"].items():
            if f"{sensor}.{name}" in self.activity_only:
                continue
            ledger = state["channels"].setdefault(
                name,
                dict(
                    capture_failed=0,
                    historical_failed=0,
                    uncertain_failed=0,
                    recent_failure_ms=[],
                    budget_exceeded=False,
                    budget_evidence=None,
                ),
            )
            prefix = f"{sensor}.{name}"
            if first and channel["failed_total"]:
                historical = sum(
                    name in r["channels"] and r["at_ms"] < estimated_start
                    for r in snapshot["failures"]["recent"]
                )
                # An evicted prefix is historical only when even the newest
                # failure predates the estimated capture boundary.
                if channel["last_failed_ms"] < estimated_start:
                    historical = channel["failed_total"]
                ledger["historical_failed"] = historical
                ledger["uncertain_failed"] = channel["failed_total"] - historical
                if historical:
                    self.note(
                        (key, name, "history"),
                        "warn",
                        "SENSOR_ERROR_HISTORY",
                        f"{prefix}: {historical} historical failed cycle(s); "
                        "outside capture budget",
                    )
                if ledger["uncertain_failed"]:
                    self.note(
                        (key, name, "uncertain"),
                        "warn",
                        "SENSOR_ERROR_COVERAGE",
                        f"{prefix}: failure time at capture boundary is uncertain",
                    )
            if previous:
                delta = (
                    channel["failed_total"] - previous["channels"][name]["failed_total"]
                )
                ledger["capture_failed"] += delta
                records = [
                    r
                    for r in snapshot["failures"]["recent"]
                    if r["seq"] >= previous["failures"]["next_seq"]
                    and name in r["channels"]
                ]
                if ledger["capture_failed"]:
                    self._recovery(ledger, name, snapshot, previous, delta, records)
                times = ledger["recent_failure_ms"]
                for record in records:
                    at = record["at_ms"]
                    times[:] = [t for t in times if at - t <= DAY_MS]
                    times.append(at)
                    if len(times) >= 2 and not ledger["budget_exceeded"]:
                        ledger["budget_exceeded"] = True
                        ledger["budget_evidence"] = {"failure_ms": list(times[-2:])}
                    # Two exact times suffice once the sticky failure is known.
                    times[:] = times[-2:]
                if delta > len(records):
                    self.note(
                        (key, name, "eviction"),
                        "warn",
                        "SENSOR_ERROR_COVERAGE",
                        f"{prefix}: {delta - len(records)} failed cycle time(s) "
                        "lost from UART tail",
                    )
                    span = now - previous["time_ms"]
                    # With no pair <=24h, n events span strictly >(n-1)*24h.
                    if (
                        delta >= 2
                        and span <= (delta - 1) * DAY_MS
                        and not ledger["budget_exceeded"]
                    ):
                        ledger["budget_exceeded"] = True
                        ledger["budget_evidence"] = dict(
                            interval_start_ms=previous["time_ms"],
                            interval_end_ms=now,
                            failed_delta=delta,
                        )
            if ledger["budget_exceeded"]:
                self.note(
                    (key, name, "budget"),
                    "fail",
                    "SENSOR_ERROR_BUDGET",
                    f"{prefix}: at least two failed cycles within rolling 24h; "
                    "failure retained",
                )
            elif ledger["capture_failed"] and channel["state"] == "ok":
                self.note(
                    (key, name, "cycles"),
                    "warn",
                    "SENSOR_READ_RECOVERED",
                    f"{prefix}: {ledger['capture_failed']} capture failed cycle(s); "
                    "subsequent success observed",
                )
            # Init failures do not invent measurement cycles, but their observed
            # recovery still cannot erase the diagnostic history.
            if channel["state"] == "error":
                if not any(
                    name in r["channels"]
                    and r["reason"] == channel["reason"]
                    and r["at_ms"] == channel["last_failed_ms"]
                    for r in snapshot["failures"]["recent"]
                ):
                    ledger["unattributed_error"] = True
                self.note(
                    (key, name, "observed_error"),
                    "warn",
                    "SENSOR_READ_ERROR_OBSERVED",
                    f"{prefix}: observed error ({channel['reason']})",
                )
        if sensor == "ICS43434":
            if "ICS43434.main" not in self.activity_only:
                self._noise(snapshot, state, key, first)
        else:
            for item in snapshot["metrics"]:
                if (
                    f"{sensor}.{metric_channel(sensor, item['metric'])}"
                    in self.activity_only
                ):
                    continue
                metric = state["metrics"].setdefault(
                    item["metric"],
                    dict(
                        successes=0,
                        last_seq=0,
                        last_measured_ms=None,
                        first_wait_seconds=None,
                        max_gap_seconds=0,
                        unobserved_intervals=0,
                    ),
                )
                measured = item["measured_ms"]
                channel = snapshot["channels"][metric_channel(sensor, item["metric"])]
                failed_at = channel["last_failed_ms"]
                limit = snapshot["settings"]["measurement_interval_ms"] + 60000
                if measured is not None:
                    age = (now - measured) / 1000
                    metric["max_gap_seconds"] = max(metric["max_gap_seconds"], age)
                    if now - measured >= limit and not (
                        failed_at is not None
                        and measured < failed_at < measured + limit
                        and now - failed_at < limit
                    ):
                        metric["independent_gap"] = True
                if item["seq"] > metric["last_seq"]:
                    old = metric["last_measured_ms"]
                    if old is not None:
                        if item["seq"] == metric["last_seq"] + 1:
                            if measured - old >= limit and not (
                                failed_at is not None
                                and old < failed_at < old + limit
                                and 0 < measured - failed_at < limit
                            ):
                                metric["independent_gap"] = True
                            metric["max_gap_seconds"] = max(
                                metric["max_gap_seconds"], (measured - old) / 1000
                            )
                        else:
                            # Missing UART updates cannot prove a physical
                            # inter-measurement gap, or establish full coverage.
                            metric["unobserved_intervals"] += 1
                    if item["state"] == "ok" and measured >= estimated_start:
                        metric["successes"] += 1
                        if metric["first_wait_seconds"] is None:
                            metric["first_wait_seconds"] = max(
                                0, since_start - (now - measured) / 1000
                            )
                    metric["last_seq"] = item["seq"]
                    metric["last_measured_ms"] = measured
        state["snapshot_ms"] = now
        state["received_ts"] = received.isoformat()
        state["elapsed_seconds"] = since_start

    @staticmethod
    def _recovery(ledger, name, snapshot, previous, delta, records):
        sensor = snapshot["sensor"]
        channel = snapshot["channels"][name]
        prior = previous["channels"][name]
        if delta:
            prior_evidence = ledger.get("recovery", {})
            ledger["recovery"] = {
                "failed": ledger["capture_failed"],
                "last_failed_ms": channel["last_failed_ms"],
                "reasons": sorted(
                    set(prior_evidence.get("reasons", []))
                    | {r["reason"] for r in records}
                ),
                "missing_reasons": prior_evidence.get("missing_reasons", 0)
                + delta
                - len(records),
                "timely_streak": None if sensor == "ICS43434" else 0,
            }
        evidence = ledger["recovery"]
        recovery = channel["last_recovered_ms"]
        evidence["recovered_ms"] = (
            recovery
            if recovery is not None and recovery > channel["last_failed_ms"]
            else None
        )
        if sensor == "ICS43434":
            return
        if channel["state"] != "ok":
            evidence["timely_streak"] = 0
            return
        successes = channel["ok_total"] - prior["ok_total"]
        if not successes:
            return
        measured = channel["last_ok_ms"]
        start = max(prior["last_ok_ms"] or 0, channel["last_failed_ms"])
        limit = snapshot["settings"]["measurement_interval_ms"] + 60000
        # A counter jump alone cannot prove the timing of intermediate readings.
        old = {m["metric"]: m["seq"] for m in previous["metrics"]}
        timely = (
            successes == 1
            and 0 < measured - start < limit
            and snapshot["time_ms"] - measured < limit
            and all(
                m["state"] == "ok"
                and m["measured_ms"] == measured
                and old.get(m["metric"]) == m["seq"] - 1
                for m in snapshot["metrics"]
                if metric_channel(sensor, m["metric"]) == name
                and not ("gas_reading" in snapshot and m["metric"] in VOC_ESTIMATES)
            )
        )
        evidence["timely_streak"] = evidence["timely_streak"] + 1 if timely else 0

    def _noise(self, snapshot: dict, state: dict, key: tuple, first: bool) -> None:
        noise = snapshot["noise"]
        baseline = state["baseline_ms"]
        if first:
            state["baseline_blocks"] = noise["successful_blocks_total"]
            state["min_rate_hz"] = None
        for window in noise["windows"]:
            if window["seq"] <= state["last_window_seq"]:
                continue
            state["last_window_seq"] = window["seq"]
            if window["start_ms"] < baseline:
                continue
            state["full_noise_windows"] += 1
            hz = window["successful_blocks"] / 300
            if state["min_rate_hz"] is None or hz < state["min_rate_hz"]:
                state["min_rate_hz"] = hz
            if hz < 2:
                self.note(
                    (key, "rate"),
                    "fail" if hz < 1 else "warn",
                    "SENSOR_NOISE_RATE",
                    f"ICS43434: complete 300s active window frequency {hz:g} Hz "
                    "(WARN <2, FAIL <1)",
                )
        interval = noise["interval"]
        gap = interval["open_gap_active_ms"]
        if not first and interval["max_gap_end_ms"] > baseline:
            gap = max(gap, interval["max_gap_active_ms"])
        if gap >= 60000:
            self.note(
                (key, "gap"),
                "fail" if gap >= 300000 else "warn",
                "SENSOR_NOISE_GAP",
                f"ICS43434: successful audio block gap {gap / 1000:g}s active "
                "(WARN >=60, FAIL >=300)",
            )

    def as_dict(self) -> dict:
        return dict(
            started_at=self.started_at.isoformat() if self.started_at else None,
            sensors=list(self.sensors.values()),
            findings=list(self.findings.values()),
        )


def acceptance_findings(report: dict, reference_time: datetime | None) -> list[dict]:
    ledger = report.get("acceptance", {})
    findings = list(ledger.get("findings", []))
    evidence = {(s["boot_id"], s["sensor"]): s for s in ledger.get("sensors", [])}
    for metric in report.get("latest", []):
        if metric["state"] == "error":
            findings.append(
                finding(
                    "fail",
                    "SENSOR_METRIC_UNRECOVERED",
                    f"{metric['sensor']}.{metric['metric']}: unrecovered metric error",
                )
            )
    for snapshot in report.get("sensors", []):
        sensor = snapshot["sensor"]
        for name, channel in snapshot["channels"].items():
            if channel["state"] == "error":
                findings.append(
                    finding(
                        "fail",
                        "SENSOR_READ_UNRECOVERED",
                        f"{sensor}.{name}: unrecovered error ({channel['reason']})",
                    )
                )
        if sensor != "ICS43434" or "ICS43434.main" in report.get("activity_only", []):
            continue
        state = evidence.get((snapshot["boot_id"], sensor))
        if state is None:
            continue
        noise = snapshot["noise"]
        tail_ms = elapsed(reference_time, state["received_ts"]) * 1000
        pause = noise["sds_pause"]
        remaining = 0
        if pause["state"] == "active":
            budget = (
                snapshot["settings"]["sds_warmup_ms"]
                + snapshot["settings"]["sds_collect_ms"]
            )
            remaining = max(0, budget - (snapshot["time_ms"] - pause["started_ms"]))
        gap = noise["interval"]["open_gap_active_ms"] + max(0, tail_ms - remaining)
        if gap >= 60000:
            findings.append(
                finding(
                    "fail" if gap >= 300000 else "warn",
                    "SENSOR_NOISE_GAP",
                    f"ICS43434: open audio block gap {gap / 1000:g}s active "
                    "including host tail",
                )
            )
        if not state["full_noise_windows"]:
            current = noise["window_current"]
            hz = (
                current["successful_blocks"] * 1000 / current["active_ms"]
                if current["active_ms"]
                else 0
            )
            findings.append(
                finding(
                    "warn",
                    "SENSOR_NOISE_COVERAGE",
                    "ICS43434: no full 300s active window after baseline; "
                    f"preliminary frequency {hz:g} Hz",
                )
            )
    return findings


def measurement_coverage(report: dict, duration_seconds: int) -> dict:
    """Compare fresh slow readings with nominal periods, independently of verdict."""
    settings = report.get("expected_settings") or {}
    states = {s["sensor"]: s for s in report.get("acceptance", {}).get("sensors", [])}
    if report.get("issues", {}).get("reboot"):
        # A combined percentage would silently stitch two different boots.
        return {"interrupted": True}
    activity = report.get("activity_only", [])
    slow = {}
    for sensor, config in settings.items():
        if sensor == "ICS43434":
            continue
        interval = config["measurement_interval_ms"]
        expected = duration_seconds * 1000 // interval
        metrics = states.get(sensor, {}).get("metrics", {})
        for name in sorted(METRICS[sensor]):
            channel = metric_channel(sensor, name)
            if channel == "gas" and (
                not config["gas_enabled"] or "BME680.gas" in activity
            ):
                continue
            count = metrics.get(name, {}).get("successes", 0)
            slow[f"{sensor}.{name}"] = {
                "fresh": count,
                "nominal": expected,
                "percent": round(100 * count / expected, 1) if expected else None,
            }
    result = {"slow": slow}
    if gas := states.get("BME680", {}).get("gas_readings"):
        result["gas_readings"] = gas
    recovery = {
        f"{sensor}.{name}": channel["recovery"]
        for sensor, state in states.items()
        for name, channel in state["channels"].items()
        if "recovery" in channel
    }
    if recovery:
        result["recovery"] = recovery
    state = states.get("ICS43434")
    if state and "baseline_blocks" in state and "ICS43434.main" not in activity:
        mic = next(s for s in report["sensors"] if s["sensor"] == "ICS43434")
        if "probes" not in mic:
            result["microphone"] = {
                "blocks": mic["noise"]["successful_blocks_total"]
                - state["baseline_blocks"],
                "windows": state["full_noise_windows"],
                "min_rate_hz": state["min_rate_hz"],
                "failed": state["channels"]["main"]["capture_failed"],
            }
    return result


def check_observation_cadence(
    report: dict,
    reference_time: datetime | None,
    *,
    allow_initial_voc_wait: bool = False,
) -> SensorCadenceReport:
    findings = []
    latest = {(m["sensor"], m["metric"]): m for m in report.get("latest", [])}
    states = {
        (s["boot_id"], s["sensor"]): s
        for s in report.get("acceptance", {}).get("sensors", [])
    }
    for snapshot in report.get("sensors", []):
        sensor = snapshot["sensor"]
        if sensor == "ICS43434":
            continue
        state = states.get((snapshot["boot_id"], sensor))
        if state is None:
            continue
        settings = (report.get("expected_settings") or {}).get(
            sensor, snapshot["settings"]
        )
        interval = settings["measurement_interval_ms"] / 1000
        warn, fail = interval + 60, 2 * interval + 300
        tail = elapsed(reference_time, state["received_ts"])
        gas = state.get("gas_readings", {})
        initial_wait = (
            allow_initial_voc_wait
            and sensor == "BME680"
            and gas.get("valid", 0) >= 3
            and gas["initial_wait"] > 0
            and not gas["unavailable"]
        )
        for name, metric in state["metrics"].items():
            item = latest[sensor, name]
            age = item["age_seconds"]
            age = age + tail if age is not None else None
            gap = max(metric["max_gap_seconds"], age or 0)
            first_wait = metric["first_wait_seconds"]
            if first_wait is None:
                first_wait = state["elapsed_seconds"] + tail
            # Only the time before the first estimate is exempt. Once measured,
            # an overdue, cached or skipped estimate still needs investigation.
            defer_first = initial_wait and name in VOC_ESTIMATES
            if gap >= fail or (not defer_first and first_wait >= interval + 300):
                status = "fail"
            elif gap >= warn or metric["unobserved_intervals"]:
                status = "warn"
            elif first_wait >= warn or metric["successes"] < 3:
                status = "initial_wait" if defer_first else "warn"
            else:
                status = "ok"
            message = (
                f"{sensor}/{name}: {metric['successes']} capture measurements; "
                f"first wait {first_wait:g}s (WARN {warn:g}, FAIL {interval + 300:g}); "
                f"max gap/age {gap:g}s (WARN {warn:g}, FAIL {fail:g})"
            )
            if status == "initial_wait":
                message += "; initial VOC wait allowed with verified gas readings"
            elif metric["successes"] < 3:
                message += (
                    "; coverage incomplete: at least three measurements "
                    "required for cadence"
                )
            if metric["unobserved_intervals"]:
                message += (
                    "; coverage incomplete: intermediate measurements not observed"
                )
            findings.append(
                SensorCadenceFinding(
                    status=status,
                    sensor=sensor,
                    metric=name,
                    canonical_metric=canonical_metric_name(name),
                    samples_count=metric["successes"],
                    max_gap_seconds=gap,
                    tail_gap_seconds=age,
                    expected_interval_seconds=interval,
                    warn_after_seconds=warn,
                    fail_after_seconds=fail,
                    message=message,
                )
            )
    warnings = sum(f.status == "warn" for f in findings)
    failures = sum(f.status == "fail" for f in findings)
    return SensorCadenceReport(
        status="fail" if failures else "warn" if warnings else "ok",
        checked_series_count=len(findings),
        warning_count=warnings,
        failure_count=failures,
        findings=tuple(findings),
        message=f"UART v2 cadence: {failures} failures, {warnings} warnings",
    )
