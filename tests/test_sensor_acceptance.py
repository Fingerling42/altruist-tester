"""Acceptance policy scenarios on synthetic UART v2; no hardware or sleeps."""

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from altruist_tester.acceptance import assess_capture, confirmed_recovery
from altruist_tester.rules.engine import RuleEngineConfig, evaluate_rules
from altruist_tester.samples import SensorSampleRecord, SensorSampleSeries
from altruist_tester.sensor_acceptance import (
    check_observation_cadence,
    measurement_coverage,
)
from altruist_tester.sensor_contract import METRICS, VOC_ESTIMATES
from altruist_tester.sensor_observations import (
    SensorObservationTracker,
    observation_findings,
)
from altruist_tester.serial_logger import BuildEventsSummary, SerialLogStats
from altruist_tester.sound import SoundCheck
from tests.helpers import uart_settings, uart_snapshot

START = datetime(2026, 11, 18, 23, 59, tzinfo=UTC)


def feed(tracker, data, seconds=0):
    event, samples = tracker.feed(json.dumps(data), START + timedelta(seconds=seconds))
    assert not event.get("invalid_reason"), event
    return samples


def slow(sensor="BME280", *, at=1000, seq=1):
    data = uart_snapshot(sensor, {m: 1 for m in METRICS[sensor]})
    meta = data["_observations"]
    meta.update(time_ms=at, snapshot_seq=seq, cycle_seq=seq)
    for c in meta["channels"].values():
        c.update(cycles_total=seq, ok_total=seq, last_ok_ms=at)
    for m in data[sensor].values():
        m["observation"].update(seq=seq, measured_ms=at)
    return data


def gas_cycle(seq, voc="updated", calculated=1):
    data = slow("BME680", at=1000 + (seq - 1) * 300000, seq=seq)
    meta = data["_observations"]
    meta["gas_reading"] = dict(status=0xB0, resistance="1", error=0, voc=voc)
    for name in VOC_ESTIMATES:
        item = data["BME680"][name]
        obs = item["observation"]
        obs.update(seq=calculated)
        if not calculated:
            item["value"] = None
            obs.update(state="warming", measured_ms=None)
        elif voc != "updated":
            obs.update(state="waiting", measured_ms=meta["time_ms"] - 300000)
    return data


def test_gas_warmup_and_cached_cooling_never_count_as_calculations():
    tracker = SensorObservationTracker(capture_started_at=START)
    assert len(feed(tracker, gas_cycle(1, "warming", 0))) == 6
    ready = gas_cycle(2)
    assert len(feed(tracker, ready, 300)) == 9
    ready["_observations"].update(snapshot_seq=3, time_ms=302000)
    assert not feed(tracker, ready, 301)
    cooling = gas_cycle(3, "cooling")
    cooling["_observations"]["snapshot_seq"] = 4
    assert len(feed(tracker, cooling, 600)) == 6
    fresh = gas_cycle(4, calculated=2)
    fresh["_observations"]["snapshot_seq"] = 5
    assert len(feed(tracker, fresh, 900)) == 9
    assert measurement_coverage(tracker.as_dict(), 900)["gas_readings"] == dict(
        valid=4, updated=2, warming=1, cooling=1, unavailable=0, initial_wait=1
    )
    assert {f.metric: f.samples_count for f in cadence(tracker, 900).findings} == {
        name: 2 if name in VOC_ESTIMATES else 4 for name in METRICS["BME680"]
    }


@pytest.mark.parametrize("calculations", [0, 1, 2, 3])
@pytest.mark.parametrize(
    "mode,cycles,duration", [("quick", 4, 960), ("production", 18, 5400)]
)
def test_fresh_gas_during_initial_voc_wait(mode, cycles, duration, calculations):
    tracker = SensorObservationTracker(capture_started_at=START)
    series = SensorSampleSeries()
    for i in range(1, cycles + 1):
        updated = max(0, i - (cycles - calculations))
        phase = "updated" if updated else "warming" if i % 2 else "cooling"
        data = gas_cycle(i, phase, updated)
        data["_observations"]["model"] = "insight"
        for name, base in (
            ("temperature", 21),
            ("pressure", 1000),
            ("humidity", 45),
            ("gas_resistance", 40000),
            ("gas_baseline", 41000),
        ):
            data["BME680"][name]["value"] = base + i % 2
        data["_observations"]["gas_reading"]["resistance"] = str(40000 + i % 2)
        elapsed = (i - 1) * 300 + 20 if mode == "quick" else i * 300
        for sample in feed(tracker, data, elapsed):
            series.append(
                SensorSampleRecord(
                    ts=(START + timedelta(seconds=elapsed)).isoformat(),
                    **sample.as_payload(),
                )
            )
    report = tracker.as_dict()
    stats = SerialLogStats(
        lines_read=100,
        bytes_read=50000,
        first_line_elapsed_seconds=1,
        last_line_elapsed_seconds=duration,
        max_interline_gap_seconds=60,
        sensor_observations=report,
        sensor_series=series,
        dev_metrics_records=(
            {"boot": 1, "uptime_sec": 10, "reset_reason": "power_on_reset"},
        ),
        build_events=BuildEventsSummary(
            count=1, last_build={"model": "insight", "profile": "debug"}
        ),
    )
    result = evaluate_rules(
        stats,
        RuleEngineConfig(
            device_model="insight",
            mode=mode,
            duration_seconds=duration,
            expected_metrics=("temperature",),
            reference_time=START + timedelta(seconds=duration),
        ),
    )
    assert result.verdict == "PASS_CANDIDATE", result.findings
    coverage = measurement_coverage(report, duration)["gas_readings"]
    assert coverage["valid"] == cycles and coverage["updated"] == calculations
    voc = [
        f for f in result.reports.sensor_cadence.findings if f.metric in VOC_ESTIMATES
    ]
    assert len(voc) == 3 and all(f.samples_count == calculations for f in voc)
    strict_status = "ok" if mode == "quick" and calculations == 3 else "fail"
    assert cadence(tracker, duration).status == strict_status


def test_production_preserves_later_voc_gap_and_physical_tail():
    tracker = SensorObservationTracker(capture_started_at=START)
    for i in range(1, 7):
        data = gas_cycle(
            i, "warming" if i < 3 else "updated" if i == 3 else "cooling", int(i >= 3)
        )
        if i > 3:
            for name in VOC_ESTIMATES:
                data["BME680"][name]["observation"]["measured_ms"] = 601000
        feed(tracker, data, (i - 1) * 300)
    result = check_observation_cadence(
        tracker.as_dict(), START + timedelta(seconds=1500), allow_initial_voc_wait=True
    )
    assert {f.metric for f in result.findings if f.status == "fail"} == VOC_ESTIMATES
    late = check_observation_cadence(
        tracker.as_dict(), START + timedelta(seconds=2400), allow_initial_voc_wait=True
    )
    assert all(f.status == "fail" for f in late.findings)


def test_production_requires_three_distinct_fresh_physical_cycles():
    tracker = SensorObservationTracker(capture_started_at=START)
    first = gas_cycle(1, "warming", 0)
    first["_observations"]["time_ms"] += 5000
    feed(tracker, first)
    for i in [2, 3]:
        fresh = gas_cycle(i, "warming", 0)
        feed(tracker, fresh, (i - 1) * 300)
    fresh["_observations"].update(time_ms=602000, snapshot_seq=4)
    assert not feed(tracker, fresh, 601)
    report = tracker.as_dict()
    assert measurement_coverage(report, 601)["gas_readings"]["valid"] == 2
    result = check_observation_cadence(
        report, START + timedelta(seconds=601), allow_initial_voc_wait=True
    )
    assert result.status != "ok"


@pytest.mark.parametrize(
    "bad",
    [
        {"status": 0xA0},
        {"status": 0x90},
        {"status": 0x80},
        {"status": 256},
        {"status": True},
        {"resistance": "0"},
        {"resistance": 2},
        {"resistance": 1.0},
        {"error": 1},
        {"error": False},
        {"voc": "unavailable"},
        {"voc": "warming"},
        {"voc": []},
    ],
)
def test_gas_success_requires_driver_evidence(bad):
    data = gas_cycle(1)
    data["_observations"]["gas_reading"].update(bad)
    event, samples = SensorObservationTracker().feed(json.dumps(data), START)
    assert event.get("invalid_reason") and not samples


@pytest.mark.parametrize(
    "case", ["missing", "resistance_seq", "voc_seq", "cached", "same_cycle"]
)
def test_gas_identity_conflict_rejects_entire_snapshot(case):
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, gas_cycle(1))
    data = gas_cycle(2, calculated=2)
    meta = data["_observations"]
    if case == "missing":
        del meta["gas_reading"]
    elif case == "resistance_seq":
        data["BME680"]["gas_resistance"]["observation"]["seq"] = 1
    elif case == "voc_seq":
        data["BME680"]["voc_ppb"]["observation"]["seq"] = 1
    elif case == "cached":
        data = gas_cycle(2, calculated=1)
    else:
        data = gas_cycle(1)
        data["_observations"].update(snapshot_seq=2, time_ms=2000)
        data["_observations"]["gas_reading"]["status"] = 0x31
    event, samples = tracker.feed(json.dumps(data), START + timedelta(seconds=300))
    assert event.get("invalid_reason") and not samples
    assert measurement_coverage(tracker.as_dict(), 900)["gas_readings"]["updated"] == 1


def results(tracker, seconds=0):
    return observation_findings(
        tracker.as_dict(), reference_time=START + timedelta(seconds=seconds)
    )


def codes(tracker, seconds=0):
    return {(f["code"], f["severity"]) for f in results(tracker, seconds)}


def cadence(tracker, seconds=0):
    return check_observation_cadence(
        tracker.as_dict(), START + timedelta(seconds=seconds)
    )


@pytest.mark.parametrize("sensor", ["BME280", "BMP280", "BME680", "SCD4x", "SDS"])
def test_three_equal_new_identities_and_two_intervals(sensor):
    tracker = SensorObservationTracker(capture_started_at=START)
    for i in range(1, 4):
        feed(tracker, slow(sensor, at=1000 + (i - 1) * 300000, seq=i), (i - 1) * 300)
        assert cadence(tracker, (i - 1) * 300).status == ("ok" if i == 3 else "warn")
    assert all(f.samples_count == 3 for f in cadence(tracker, 600).findings)


@pytest.mark.parametrize(
    "gap,status", [(359.999, "ok"), (360, "warn"), (899.999, "warn"), (900, "fail")]
)
def test_gap_and_tail_inclusive_boundaries_and_recovery(gap, status):
    tracker = SensorObservationTracker(capture_started_at=START)
    for i in range(3):
        feed(tracker, slow(at=1000 + i * 300000, seq=i + 1), i * 300)
    assert cadence(tracker, 600 + gap).status == status
    feed(tracker, slow(at=601000 + int(gap * 1000), seq=4), 600 + gap)
    assert cadence(tracker, 600 + gap).status == status


def unmeasured(data):
    meta = data["_observations"]
    meta.update(cycle_seq=0, state="waiting", reason="waiting")
    for c in meta["channels"].values():
        c.update(
            cycles_total=0,
            ok_total=0,
            last_ok_ms=None,
            state="waiting",
            reason="waiting",
        )
    for m in data[meta["sensor"]].values():
        m.update(value=None, observation=dict(seq=0, measured_ms=None, state="waiting"))
    return data


@pytest.mark.parametrize(
    "seconds,status",
    [(359.999, "warn"), (360, "warn"), (599.999, "warn"), (600, "fail")],
)
def test_first_wait_host_tail_and_late_first_success(seconds, status):
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, unmeasured(slow()))
    assert cadence(tracker, seconds).status == status
    feed(tracker, slow(at=1000 + int(seconds * 1000), seq=2), seconds)
    report = cadence(tracker, seconds)
    assert report.status == status
    assert report.findings[0].samples_count == 1


def test_profile_interval_per_sensor_and_no_cache_count():
    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow("SDS")
    data["_observations"]["settings"]["measurement_interval_ms"] = 30000
    feed(tracker, data)
    for i in range(2, 5):
        data["_observations"].update(snapshot_seq=i, time_ms=i * 1000)
        feed(tracker, data, i - 1)
    assert cadence(tracker, 90).findings[0].warn_after_seconds == 90
    assert cadence(tracker, 360).status == "fail"
    assert cadence(tracker, 4).findings[0].samples_count == 1


def test_late_attach_old_cache_is_not_capture_success():
    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow(at=1000)
    data["_observations"]["time_ms"] = 301000
    feed(tracker, data)
    assert all(f.samples_count == 0 for f in cadence(tracker).findings)


def fail_cycle(data, *, at, recover=True, channels=None):
    data = copy.deepcopy(data)
    meta = data["_observations"]
    sensor = meta["sensor"]
    names = channels or list(meta["channels"])
    cycle = meta["cycle_seq"] + 1
    meta.update(time_ms=at, snapshot_seq=meta["snapshot_seq"] + 1, cycle_seq=cycle)
    history = meta["failures"]
    history["recent"].append(
        dict(
            seq=history["next_seq"],
            cycle_seq=cycle,
            at_ms=at,
            channels=names,
            reason="read_failed",
        )
    )
    history["next_seq"] += 1
    history["recent"] = history["recent"][-16:]
    for name in names:
        c = meta["channels"][name]
        c.update(
            cycles_total=c["cycles_total"] + 1,
            failed_total=c["failed_total"] + 1,
            last_failed_ms=at,
            state="error",
            reason="read_failed",
        )
    for metric, m in data[sensor].items():
        from altruist_tester.sensor_contract import metric_channel

        if metric_channel(sensor, metric) in names:
            m["observation"]["state"] = "error"
    meta.update(state="error", reason="read_failed")
    if recover:
        meta.update(time_ms=at + 1000, cycle_seq=cycle + 1, state="ok", reason="none")
        for name in names:
            c = meta["channels"][name]
            c.update(
                cycles_total=c["cycles_total"] + 1,
                ok_total=c["ok_total"] + 1,
                last_ok_ms=at + 1000,
                last_recovered_ms=at + 1000,
                state="ok",
                reason="none",
            )
        for metric, m in data[sensor].items():
            from altruist_tester.sensor_contract import metric_channel

            if metric_channel(sensor, metric) in names:
                o = m["observation"]
                o.update(seq=o["seq"] + 1, measured_ms=at + 1000, state="ok")
    return data


@pytest.mark.parametrize(
    "spacing,exceeded", [(86400000 - 1, True), (86400000, True), (86400000 + 1, False)]
)
def test_rolling_day_crosses_midnight_and_retains_fail(spacing, exceeded):
    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow()
    feed(tracker, data)
    data = fail_cycle(data, at=61000)
    feed(tracker, data, 61)
    assert ("SENSOR_READ_RECOVERED", "warn") in codes(tracker)
    # Repeated journal/cache snapshots cannot spend the budget twice.
    feed(tracker, data, 61)
    assert ("SENSOR_ERROR_BUDGET", "fail") not in codes(tracker)
    data = fail_cycle(data, at=61000 + spacing)
    feed(tracker, data, 61 + spacing / 1000)
    assert (("SENSOR_ERROR_BUDGET", "fail") in codes(tracker)) == exceeded
    data["_observations"].update(
        snapshot_seq=data["_observations"]["snapshot_seq"] + 1,
        time_ms=61001 + spacing + 86400000,
    )
    feed(tracker, data, 61 + spacing / 1000 + 86400)
    assert (("SENSOR_ERROR_BUDGET", "fail") in codes(tracker)) == exceeded
    state = tracker.as_dict()["acceptance"]["sensors"][0]["channels"]["main"]
    assert state["budget_evidence"] == (
        {"failure_ms": [61000, 61000 + spacing]} if exceeded else None
    )


def test_historical_baseline_and_active_old_failure():
    data = fail_cycle(slow(), at=2000)
    data["_observations"]["time_ms"] = 100000
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, data)
    assert ("SENSOR_ERROR_HISTORY", "warn") in codes(tracker)
    data = fail_cycle(data, at=101000)
    feed(tracker, data, 2)
    assert ("SENSOR_ERROR_BUDGET", "fail") not in codes(tracker)
    assert (
        tracker.as_dict()["acceptance"]["sensors"][0]["channels"]["main"][
            "capture_failed"
        ]
        == 1
    )
    active = fail_cycle(slow(), at=2000, recover=False)
    active["_observations"]["time_ms"] = 100000
    other = SensorObservationTracker(capture_started_at=START)
    feed(other, active)
    assert ("SENSOR_READ_UNRECOVERED", "fail") in codes(other)


def test_start_attribution_uncertain_does_not_claim_zero_errors():
    data = fail_cycle(slow(), at=2000)
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, data, 20)
    assert ("SENSOR_ERROR_COVERAGE", "warn") in codes(tracker)
    assert not any(f["code"] == "SENSOR_ERROR_BUDGET" for f in results(tracker))
    assert "recovery" not in measurement_coverage(tracker.as_dict(), 900)


def recovered_reading(data, elapsed_ms=300000, step=1):
    data = copy.deepcopy(data)
    meta = data["_observations"]
    meta["snapshot_seq"] += 1
    meta["cycle_seq"] += step
    meta["time_ms"] += elapsed_ms
    channel = meta["channels"]["main"]
    channel["cycles_total"] += step
    channel["ok_total"] += step
    channel["last_ok_ms"] = meta["time_ms"]
    for metric in data["BME280"].values():
        metric["observation"]["seq"] += step
        metric["observation"]["measured_ms"] = meta["time_ms"]
    return data


@pytest.mark.parametrize(
    "gap,step,streak", [(300000, 1, 3), (360000, 1, 0), (300000, 2, 0)]
)
def test_recovery_requires_consecutive_fresh_timely_channel_readings(gap, step, streak):
    tracker = SensorObservationTracker(capture_started_at=START)
    initial = slow()
    feed(tracker, initial)
    data = fail_cycle(initial, at=301000)
    feed(tracker, data, 301)
    feed(tracker, data, 301)
    data = recovered_reading(data)
    feed(tracker, data, 601)
    data = recovered_reading(data, gap, step)
    feed(tracker, data, 601 + gap / 1000)
    assert measurement_coverage(tracker.as_dict(), 5400)["recovery"] == {
        "BME280.main": {
            "last_failed_ms": 301000,
            "recovered_ms": 302000,
            "reasons": ["read_failed"],
            "failed": 1,
            "missing_reasons": 0,
            "timely_streak": streak,
        }
    }
    assert ("SENSOR_READ_RECOVERED", "warn") in codes(tracker)
    failed = fail_cycle(data, at=1201000, recover=False)
    failed["_observations"]["failures"]["recent"][-1]["reason"] = "timeout"
    feed(tracker, failed, 1200)
    evidence = measurement_coverage(tracker.as_dict(), 5400)["recovery"]["BME280.main"]
    assert evidence["reasons"] == ["read_failed", "timeout"]
    assert evidence["timely_streak"] == 0 and evidence["recovered_ms"] is None
    assert ("SENSOR_READ_UNRECOVERED", "fail") in codes(tracker)
    assert ("SENSOR_ERROR_BUDGET", "fail") in codes(tracker)


@pytest.mark.parametrize(
    "case,expected",
    [
        ("one", "SENSOR_RECOVERY_RETEST"),
        ("early", "SENSOR_RECOVERY_REVIEW"),
        ("other_sensor", "SENSOR_RECOVERY_REVIEW"),
        ("independent_gap", "SENSOR_RECOVERY_REVIEW"),
        ("two", "SENSOR_ERROR_BUDGET"),
        ("late", "SENSOR_RECOVERY_REVIEW"),
        ("other_warn", "SENSOR_RECOVERY_REVIEW"),
        ("other_fail", "PANIC"),
        ("no_power", "POWER_ON_UNCONFIRMED"),
        ("end", "SENSOR_METRIC_UNRECOVERED"),
    ],
)
def test_one_failed_acquisition_in_production(case, expected):
    tracker = SensorObservationTracker(capture_started_at=START)
    initial = slow()
    feed(tracker, initial)
    data = fail_cycle(initial, at=301000, recover=False)
    feed(tracker, data, 301)
    cycles = {"end": 0, "early": 2}.get(case, 6)
    for i in range(cycles):
        gap = (
            360000
            if (case == "late" and i == 5) or (case == "independent_gap" and i == 1)
            else 300000
        )
        if i == 0:
            failures = data["_observations"]["failures"]
            data = slow(at=601000, seq=2)
            meta = data["_observations"]
            meta.update(
                snapshot_seq=3,
                cycle_seq=3,
                failures=failures,
            )
            meta["channels"]["main"].update(
                cycles_total=3,
                failed_total=1,
                last_failed_ms=301000,
                last_recovered_ms=601000,
            )
        else:
            data = recovered_reading(data, gap)
        feed(tracker, data, data["_observations"]["time_ms"] / 1000)
    if case == "two":
        data = fail_cycle(data, at=2401000)
        feed(tracker, data, 2402)
    if case == "other_sensor":
        sds = slow("SDS", at=2101000)
        feed(tracker, sds, 2101)
        feed(tracker, fail_cycle(sds, at=2102000), 2103)
    elapsed = data["_observations"]["time_ms"] / 1000
    mac = initial["_observations"]["device_id"]
    report = tracker.as_dict()
    timing = cadence(tracker, elapsed).as_dict()
    findings = results(tracker, elapsed)
    for row in timing["findings"]:
        if row["status"] == "warn":
            findings.append(
                dict(
                    rule="sensor_cadence",
                    severity="warn",
                    code=f"SENSOR_CADENCE_{row['sensor'].upper()}_{row['metric'].upper()}_WARN",
                )
            )
    if case == "other_fail":
        findings.append(dict(rule="keyword_alerts", severity="fail", code="PANIC"))
    elif case == "other_warn":
        findings.append(
            dict(rule="upload_health", severity="warn", code="LEGACY_ATTEMPT_MISSING")
        )
    details = dict(
        findings=findings,
        verdict="WARN"
        if not any(f["severity"] == "fail" for f in findings)
        else "FAIL",
        device_identity=dict(usb_device_id=mac, serial_log_device_ids=[mac]),
        firmware_build=dict(
            last_build_event=dict(
                model="urban", channel="testing", profile="debug", commit="1234567"
            )
        ),
        sensor_observations=report,
        sensor_cadence=timing,
        measurement_coverage=measurement_coverage(report, 5400),
        startup=dict(status="reset" if case == "no_power" else "power_on"),
    )
    result = assess_capture("production", "urban", mac, details)
    assert result["reason"] == expected
    if case == "one":
        assert (
            result["decision"] == "RETEST"
            and result["sensor_incident"]["cycle_seq"] == 2
        )
        assert len([f for f in findings if f["rule"] == "sensor_cadence"]) == 3
        assert assess_capture("quick", "urban", mac, details)["reason"] != expected


@pytest.mark.parametrize("fresh_count", [2, 3])
def test_gas_recovery_counts_physical_cycles_while_voc_is_warming(fresh_count):
    tracker = SensorObservationTracker(capture_started_at=START)
    first = gas_cycle(1, "warming", 0)
    feed(tracker, first)
    failed = fail_cycle(first, at=301000, recover=False)
    failed["_observations"]["gas_reading"].update(
        status=0, resistance="0", error=-1, voc="unavailable"
    )
    feed(tracker, failed, 300)
    assert ("SENSOR_READ_UNRECOVERED", "fail") in codes(tracker, 300)
    for i in range(3, 3 + fresh_count):
        fresh = gas_cycle(i, "warming", 0)
        meta = fresh["_observations"]
        meta["failures"] = failed["_observations"]["failures"]
        for channel in meta["channels"].values():
            channel.update(
                ok_total=i - 1,
                failed_total=1,
                last_failed_ms=301000,
                last_recovered_ms=601000,
            )
        for name, row in fresh["BME680"].items():
            if name not in VOC_ESTIMATES:
                row["observation"]["seq"] -= 1
        feed(tracker, fresh, (i - 1) * 300)
    elapsed = (1 + fresh_count) * 300
    coverage = measurement_coverage(tracker.as_dict(), elapsed)
    assert coverage["gas_readings"]["valid"] == 1 + fresh_count
    assert coverage["gas_readings"]["unavailable"] == 1
    assert coverage["recovery"]["BME680.gas"]["timely_streak"] == fresh_count
    assert ("SENSOR_READ_RECOVERED", "warn") in codes(tracker, elapsed)
    (record,) = failed["_observations"]["failures"]["recent"]
    incident = dict(sensor="BME680", **record)
    assert set(coverage["recovery"]) == {"BME680.gas", "BME680.environment"}
    assert confirmed_recovery(incident, coverage["recovery"]) == (fresh_count == 3)
    del coverage["recovery"]["BME680.environment"]
    assert not confirmed_recovery(incident, coverage["recovery"])


def test_gas_and_environment_budgets_independent_and_joint_failure_not_multiplied():
    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow("BME680")
    feed(tracker, data)
    data = fail_cycle(data, at=2000, channels=["gas"])
    feed(tracker, data, 2)
    assert set(measurement_coverage(tracker.as_dict(), 900)["recovery"]) == {
        "BME680.gas"
    }
    data = fail_cycle(data, at=4000, channels=["environment"])
    feed(tracker, data, 4)
    assert ("SENSOR_ERROR_BUDGET", "fail") not in codes(tracker)
    data = fail_cycle(data, at=6000, channels=["gas", "environment"])
    feed(tracker, data, 6)
    assert sum(f["code"] == "SENSOR_ERROR_BUDGET" for f in results(tracker)) == 2


def audio(*, at, blocks, snapshot_seq=1, windows=None, pause=None, gap=100):
    data = slow("ICS43434", at=at, seq=snapshot_seq)
    meta = data["_observations"]
    pause = pause or dict(
        cycle_seq=0, state="idle", started_ms=None, excluded_ms_total=0
    )
    excluded = pause["excluded_ms_total"]
    active = at - excluded
    windows = windows or []
    complete = active // 300000
    current_blocks = blocks - sum(w["successful_blocks"] for w in windows)
    current_start = windows[-1]["end_ms"] if windows else 0
    meta["channels"]["main"].update(
        cycles_total=blocks, ok_total=blocks, last_ok_ms=at - gap if blocks else None
    )
    meta["cycle_seq"] = blocks
    for m in data["ICS43434"].values():
        m.update(
            value=40 if blocks else None,
            observation=dict(
                seq=blocks,
                measured_ms=at - gap if blocks else None,
                state="ok" if blocks else "waiting",
            ),
        )
    if not blocks:
        meta.update(state="waiting", reason="waiting")
        meta["channels"]["main"].update(state="waiting", reason="waiting")
    meta["noise"] = dict(
        started_ms=0,
        successful_blocks_total=blocks,
        active_ms_total=active,
        last_ok_ms=at - gap if blocks else None,
        sds_pause=pause,
        interval=dict(
            start_ms=0,
            end_ms=at,
            max_gap_active_ms=gap,
            max_gap_end_ms=at,
            open_gap_active_ms=gap,
        ),
        windows=windows,
        window_current=dict(
            seq=complete + 1,
            start_ms=current_start,
            active_ms=active % 300000,
            successful_blocks=current_blocks,
        ),
    )
    return data


@pytest.mark.parametrize(
    "blocks,severity",
    [(600, None), (599, "warn"), (300, "warn"), (299, "fail"), (0, "fail")],
)
def test_noise_full_window_frequency_inclusive_boundaries(blocks, severity):
    tracker = SensorObservationTracker(capture_started_at=START)
    data = audio(at=0, blocks=0, gap=0)
    feed(tracker, data)
    window = dict(
        seq=1, start_ms=0, end_ms=300000, active_ms=300000, successful_blocks=blocks
    )
    data = audio(
        at=300000,
        blocks=blocks,
        snapshot_seq=2,
        windows=[window],
        gap=100 if blocks else 300000,
    )
    feed(tracker, data, 300)
    assert not any(f["code"] == "SENSOR_NOISE_COVERAGE" for f in results(tracker, 300))
    rate = [
        f["severity"] for f in results(tracker, 300) if f["code"] == "SENSOR_NOISE_RATE"
    ]
    assert rate == ([] if severity is None else [severity])


def test_historical_and_incomplete_noise_windows_do_not_pass():
    window = dict(
        seq=1, start_ms=0, end_ms=300000, active_ms=300000, successful_blocks=1500
    )
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, audio(at=310000, blocks=1550, windows=[window]))
    assert ("SENSOR_NOISE_COVERAGE", "warn") in codes(tracker)


def test_coverage_counts_nominal_periods_and_unseen_required_sensors():
    tracker = SensorObservationTracker(
        capture_started_at=START,
        expected_settings={s: uart_settings(s) for s in ("SCD4x", "BME680")},
        activity_only=("BME680.gas",),
    )
    for i in range(1, 18):
        data = slow("BME680", at=i * 300000, seq=i)
        feed(tracker, data, i * 300)
        feed(tracker, data, i * 300)
    report = tracker.as_dict()
    before = results(tracker, 5400)
    coverage = measurement_coverage(report, 5400)["slow"]
    assert coverage["BME680.temperature"] == {
        "fresh": 17,
        "nominal": 18,
        "percent": 94.4,
    }
    assert coverage["SCD4x.co2"]["percent"] == 0
    assert "BME680.voc_ppb" not in coverage
    assert measurement_coverage(report, 90)["slow"]["SCD4x.co2"]["percent"] is None
    assert results(tracker, 5400) == before
    report["issues"]["reboot"] = 1
    assert measurement_coverage(report, 5400) == {"interrupted": True}


@pytest.mark.parametrize(
    "signal,after,expected",
    [
        (50, 40, "observed"),
        (49, 40, "weak_response"),
        (55, 55, "background_changed"),
        (65, 50, "background_changed"),
    ],
)
def test_controlled_sound_uses_distinct_intervals_not_send_aggregates(
    signal, after, expected
):
    check = SoundCheck(START + timedelta(seconds=240), 10)
    tracker = SensorObservationTracker(capture_started_at=START, sound=check)
    feed(tracker, audio(at=0, blocks=0, gap=0))
    windows = []
    for i in range(1, 25):
        if i % 10 == 0:
            windows.append(
                dict(
                    seq=i // 10,
                    start_ms=(i - 10) * 30000,
                    end_ms=i * 30000,
                    active_ms=300000,
                    successful_blocks=750,
                )
            )
        frame = audio(at=i * 30000, blocks=i * 75, snapshot_seq=i + 1, windows=windows)
        level = 40 if i <= 8 else signal if i <= 16 else after
        if i == 10:
            level = 110  # One loud transient cannot qualify a quiet device.
        frame["_observations"]["noise"]["interval"].update(
            start_ms=(i - 1) * 30000, successful_blocks=75, level_sum_dba=75 * level
        )
        delay = 8 if i == 4 else 0
        feed(tracker, frame, i * 30 + delay)
        feed(tracker, frame, i * 30 + delay)
    report = check.report()
    assert report["status"] == expected
    assert report["intervals"] == dict(before=5, during=6, after=6)
    assert report["median_dba"] == dict(before=40, during=signal, after=after)
    reboot = audio(at=0, blocks=0, gap=0)
    reboot["_observations"]["boot_id"] = "c-d"
    feed(tracker, reboot, 750)
    assert check.report()["status"] == "incomplete"


@pytest.mark.parametrize(
    "case", ["missing", "paused", "partial", "wrong_blocks", "bad_sum"]
)
def test_unusable_sound_intervals(case):
    check = SoundCheck(START + timedelta(seconds=240), 10)
    tracker = SensorObservationTracker(capture_started_at=START, sound=check)
    feed(tracker, audio(at=30000, blocks=75))
    pause = dict(cycle_seq=1, state="idle", started_ms=31000, excluded_ms_total=20000)
    frame = audio(
        at=60000, blocks=150, snapshot_seq=2, pause=pause if case == "paused" else None
    )
    interval = frame["_observations"]["noise"]["interval"]
    interval.update(start_ms=30000)
    if case != "missing":
        interval.update(successful_blocks=74 if case == "wrong_blocks" else 75)
        if case != "partial":
            interval.update(level_sum_dba=256 * 75 if case == "bad_sum" else 3000)
    event, _ = tracker.feed(json.dumps(frame), START + timedelta(seconds=60))
    assert ("invalid_reason" in event) == (
        case in {"partial", "wrong_blocks", "bad_sum"}
    ), event
    assert check.report()["intervals"]["before"] == 0
    assert check.report()["status"] == "incomplete"


def test_coalesced_audio_updates_are_not_lost_uart_measurements():
    tracker = SensorObservationTracker(
        capture_started_at=START,
        expected_settings={"ICS43434": uart_settings("ICS43434")},
    )
    feed(tracker, audio(at=0, blocks=0, gap=0))
    window = dict(
        seq=1, start_ms=0, end_ms=300000, active_ms=300000, successful_blocks=750
    )
    data = audio(at=300000, blocks=750, snapshot_seq=2, windows=[window])
    assert len(feed(tracker, data, 300)) == 2
    assert not feed(tracker, data, 300)
    assert tracker.unobserved_updates == 0
    assert measurement_coverage(tracker.as_dict(), 300) == {
        "slow": {},
        "microphone": {"blocks": 750, "failed": 0, "windows": 1, "min_rate_hz": 2.5},
    }


@pytest.mark.parametrize("key", ["seq", "measured_ms"])
def test_noise_values_must_come_from_the_same_successful_block(key):
    tracker = SensorObservationTracker()
    data = audio(at=1000, blocks=10)
    data["ICS43434"]["noiseAvg"]["observation"][key] -= 1
    event, samples = tracker.feed(json.dumps(data), START)
    assert event == {"invalid_reason": "noise_measurement_conflict"}
    assert not samples


@pytest.mark.parametrize(
    "tail,severity", [(59.9, None), (60, "warn"), (299.9, "warn"), (300, "fail")]
)
def test_noise_host_tail_even_with_live_health(tail, severity):
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, audio(at=1000, blocks=5, gap=0))
    assert (("SENSOR_NOISE_GAP", severity) in codes(tracker, tail)) == (
        severity is not None
    )


@pytest.mark.parametrize(
    "at,tail,expected",
    [
        (10000, 70, "warn"),
        (10000, 60, None),
        (100000, 60, "warn"),
        (100000, 300, "fail"),
    ],
)
def test_sds_host_tail_excludes_only_remaining_twenty_seconds(at, tail, expected):
    pause = dict(
        cycle_seq=1, state="active", started_ms=0, excluded_ms_total=min(at, 20000)
    )
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, audio(at=at, blocks=1, pause=pause, gap=0))
    severities = [
        f["severity"] for f in results(tracker, tail) if f["code"] == "SENSOR_NOISE_GAP"
    ]
    assert severities == ([] if expected is None else [expected])


def test_good_average_does_not_hide_long_gap_and_recovery():
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, audio(at=0, blocks=0, gap=0))
    data = audio(at=299000, blocks=1000, snapshot_seq=2, gap=0)
    data["_observations"]["noise"]["interval"].update(
        max_gap_active_ms=60000, max_gap_end_ms=60000
    )
    feed(tracker, data, 299)
    assert ("SENSOR_NOISE_GAP", "warn") in codes(tracker)
    assert ("SENSOR_NOISE_RATE", "fail") not in codes(tracker)


def test_sparse_slow_updates_warn_instead_of_inventing_failed_cadence():
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, slow())
    feed(tracker, slow(at=1801000, seq=7), 1800)
    feed(tracker, slow(at=2101000, seq=8), 2100)
    report = cadence(tracker, 2100)
    assert report.status == "warn"
    assert all(f.samples_count == 3 for f in report.findings)
    assert all(
        "intermediate measurements not observed" in f.message for f in report.findings
    )


def test_evicted_failure_times_fail_when_delta_proves_breach():
    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow()
    feed(tracker, data)
    for i in range(17):
        data = fail_cycle(data, at=3000 + i * 2000)
    feed(tracker, data, 36)
    assert tracker.coverage["failure_tail_eviction"] == 1
    assert (
        measurement_coverage(tracker.as_dict(), 900)["recovery"]["BME280.main"][
            "missing_reasons"
        ]
        == 1
    )
    assert ("SENSOR_ERROR_BUDGET", "fail") in codes(tracker)
    assert ("SENSOR_ERROR_COVERAGE", "warn") in codes(tracker)


def test_evicted_failure_times_warn_when_breach_cannot_be_proven():
    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow()
    feed(tracker, data)
    # All retained failures are >24h apart; the missing first timestamp cannot
    # be recovered from counters. The actual unseen first pair was also >24h.
    for i in range(17):
        data = fail_cycle(data, at=1000 + (i + 1) * 86401000)
    feed(tracker, data, 17 * 86401 + 1)
    assert ("SENSOR_ERROR_COVERAGE", "warn") in codes(tracker)
    assert ("SENSOR_ERROR_BUDGET", "fail") not in codes(tracker)


def test_noise_open_gap_cannot_be_reset_without_new_block():
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, audio(at=1000, blocks=1, gap=100))
    data = audio(at=2000, blocks=1, snapshot_seq=2, gap=100)
    data["_observations"]["channels"]["main"]["last_ok_ms"] = 900
    data["_observations"]["noise"]["last_ok_ms"] = 900
    data["_observations"]["noise"]["interval"]["start_ms"] = 1000
    for m in data["ICS43434"].values():
        m["observation"]["measured_ms"] = 900
    event, _ = tracker.feed(json.dumps(data), START + timedelta(seconds=1))
    # The absolute lower bound already rejects it before temporal validation.
    assert event.get("invalid_reason")


def test_noise_interval_loss_and_missed_windows_preserve_coverage_warning():
    tracker = SensorObservationTracker(capture_started_at=START)
    feed(tracker, audio(at=0, blocks=0, gap=0))
    windows = [
        dict(
            seq=i,
            start_ms=(i - 1) * 300000,
            end_ms=i * 300000,
            active_ms=300000,
            successful_blocks=1500,
        )
        for i in (2, 3)
    ]
    data = audio(at=910000, blocks=4550, snapshot_seq=30, windows=windows)
    # The first completed window fell out of the bounded tail. Keep the
    # current-window blocks independent of the unobserved window's count.
    data["_observations"]["noise"]["window_current"]["successful_blocks"] = 50
    data["_observations"]["noise"]["interval"].update(start_ms=900000)
    feed(tracker, data, 910)
    assert tracker.coverage["noise_interval_loss"] == 1
    assert tracker.coverage["noise_window_loss"] == 1
    assert ("SENSOR_OBSERVATION_COVERAGE", "warn") in codes(tracker)
    assert ("SENSOR_NOISE_RATE", "fail") not in codes(tracker)


def test_noise_pause_across_snapshots_spends_one_budget():
    tracker = SensorObservationTracker(capture_started_at=START)
    pause = dict(cycle_seq=1, state="active", started_ms=1000, excluded_ms_total=0)
    feed(tracker, audio(at=1000, blocks=1, gap=0, pause=pause))
    pause["excluded_ms_total"] = 20000
    data = audio(at=101000, blocks=1, snapshot_seq=2, gap=80000, pause=pause)
    data["_observations"]["channels"]["main"]["last_ok_ms"] = 1000
    data["_observations"]["noise"]["last_ok_ms"] = 1000
    data["_observations"]["noise"]["interval"].update(start_ms=1000)
    for m in data["ICS43434"].values():
        m["observation"]["measured_ms"] = 1000
    feed(tracker, data, 100)
    assert ("SENSOR_NOISE_GAP", "warn") in codes(tracker, 100)
    assert ("SENSOR_NOISE_GAP", "fail") in codes(tracker, 320)


def test_measurement_error_subsystem_uses_v2_recovery_budget_and_preserves_overflow():
    from altruist_tester.rules.engine import RuleEngineConfig, evaluate_rules
    from altruist_tester.serial_logger import SerialLogStats

    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow()
    feed(tracker, data)
    data = fail_cycle(data, at=2000)
    meta = data["_observations"]
    meta["failures"]["recent"][0]["reason"] = "bmx280_read_failed"
    feed(tracker, data, 2)
    stats = SerialLogStats(
        lines_read=3,
        bytes_read=100,
        sensor_observations=tracker.as_dict(),
        subsystem_event_records=(
            dict(level="error", subsystem="sensor", reason="bmx280_read_failed"),
            dict(level="error", subsystem="sensor", reason="json_overflow"),
        ),
    )
    result = evaluate_rules(stats, RuleEngineConfig())
    subsystem = result.reports.subsystem_health
    assert [(f.reason, f.status) for f in subsystem.findings] == [
        ("bmx280_read_failed", "warn"),
        ("json_overflow", "fail"),
    ]
    assert ("SENSOR_READ_RECOVERED", "warn") in codes(tracker)


def test_long_profile_first_wait_is_not_overruled_by_global_startup_window():
    from altruist_tester.rules.engine import RuleEngineConfig, evaluate_rules
    from altruist_tester.samples import SensorSampleRecord, SensorSampleSeries
    from altruist_tester.serial_logger import SerialLogStats

    tracker = SensorObservationTracker(capture_started_at=START)
    data = slow(at=1000)
    data["_observations"]["settings"]["measurement_interval_ms"] = 900000
    feed(tracker, data, 900)
    samples = SensorSampleSeries()
    samples.append(
        SensorSampleRecord(
            ts=(START + timedelta(seconds=900)).isoformat(),
            sensor="BME280",
            metric="temperature",
            value=24,
            unit="C",
            source="serial_observation_v2",
        )
    )
    stats = SerialLogStats(
        lines_read=1,
        bytes_read=100,
        capture_started_at=START.isoformat(),
        sensor_series=samples,
        sensor_samples_count=1,
        sensor_observations=tracker.as_dict(),
    )
    result = evaluate_rules(
        stats, RuleEngineConfig(reference_time=START + timedelta(seconds=900))
    )
    assert result.reports.sensor_cadence.status == "warn"
    assert not any(
        f.code == "LOG_CONTRACT_SENSOR_SAMPLES_LATE" for f in result.findings
    )
