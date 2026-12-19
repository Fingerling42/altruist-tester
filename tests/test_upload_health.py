import pytest

from altruist_tester.parsers.upload_events import UploadEvent, parse_upload_event
from altruist_tester.rules.uploads import (
    MapCheck,
    UploadChannelConfig,
    check_upload_health,
)
from altruist_tester.uploads import UploadStats


def _stats(*events: UploadEvent) -> UploadStats:
    stats = UploadStats()
    for event in events:
        stats.append(event)
    return stats


def test_datalog_rpc_counts_exclude_other_channels_and_non_numeric_details():
    lines = [
        "[DATALOG] failed reason=rpc_error code=1010 message=Invalid Transaction",
        "[DATALOG] failed reason=rpc_error code=1010 message=untrusted text",
        "[DATALOG] failed reason=rpc_error code=-32000",
        "[DATALOG] failed reason=rpc_error code=0",
        "[DATALOG] failed reason=rpc_error code=unknown",
        "[DATALOG] failed reason=client_error code=1010",
        "[CONNECTIVITY] failed channel=sensors-connectivity seq=8 "
        "reason=rpc_error code=1010",
    ]
    stats = _stats(*(parse_upload_event(line) for line in lines))
    expected = {"1010": 2, "-32000": 1}
    assert stats.as_dict()["datalog"]["rpc_codes"] == expected
    report = check_upload_health(stats).as_dict()
    assert report["status"] == "ok"
    assert report["channels"]["datalog"]["rpc_codes"] == expected
    assert "rpc_codes" not in report["channels"]["connectivity"]


def test_check_upload_health_skips_disabled_channels():
    report = check_upload_health(
        _stats(
            UploadEvent("connectivity", "attempt"),
            UploadEvent("connectivity", "failure", reason="HTTP error"),
        )
    )

    assert report.status == "ok"
    assert report.channels["connectivity"].mode == "disabled"
    assert report.channels["connectivity"].attempts == 1
    assert report.findings == ()


def _map_event(status, seq, fields):
    event = parse_upload_event(
        f"[CONNECTIVITY] {status} channel=sensors-connectivity seq={seq} {fields}"
    )
    assert event is not None
    return event


def test_fallback_is_one_send_with_two_distinct_transport_results():
    failure = _map_event("failed", 12, "route=cps final=0 reason=http_error code=500")
    assert failure.reason == "http_error code=500"
    assert failure.raw_fields["route"] == "cps"
    stats = _stats(
        _map_event("attempt", 12, "route=cps host=test"),
        failure,
        _map_event("failed", 12, "stage=health reason=health_get_failed code=-1"),
        UploadEvent("datalog", "failure", reason="rpc_error"),
        _map_event("attempt", 12, "route=legacy host=test"),
        _map_event("success", 12, "route=legacy code=200"),
    )
    assert stats.map_sends.as_dict() == {
        "routes": {
            "cps": {
                "attempt": 1,
                "success": 0,
                "failure": 1,
                "http": {"500": 1},
                "valid_attempts": 1,
                "accepted": 0,
                "pending": 0,
                "ambiguous": 0,
                "unpaired": 0,
                "success_rate": 0.0,
                "targets": ["test"],
                "reasons": {"http_error": 1},
            },
            "legacy": {
                "attempt": 1,
                "success": 1,
                "failure": 0,
                "http": {"200": 1},
                "valid_attempts": 1,
                "accepted": 1,
                "pending": 0,
                "ambiguous": 0,
                "unpaired": 0,
                "success_rate": 1.0,
                "targets": ["test"],
                "reasons": {},
            },
        },
        "successes": 1,
        "fallback_successes": 1,
        "failures": 0,
        "incomplete": 0,
        "unclassified_events": 0,
    }
    assert stats.channel("datalog").failures == 1
    assert stats.channel("connectivity").health_checks == 1
    assert stats.channel("connectivity").success_rate == 0.5
    for route, status in [("legacy", "ok"), ("cps", "fail")]:
        check = check_upload_health(stats, map_check=MapCheck(route, "required"))
        assert check.status == status
        assert check.map_check["count"] == int(route == "legacy")
    assert (
        check_upload_health(
            stats, connectivity=UploadChannelConfig(mode="required")
        ).status
        == "fail"
    )
    stats.append(
        _map_event("failed", 13, "route=shared final=1 reason=time_not_synced")
    )
    stats.append(_map_event("failed", 14, "route=cps final=0 reason=payload_empty"))
    assert stats.map_sends.as_dict()["incomplete"] == 1
    stats.append(
        _map_event("failed", 14, "route=legacy final=1 reason=no_server_available")
    )
    assert stats.map_sends.as_dict()["incomplete"] == 0
    assert stats.map_sends.as_dict()["failures"] == 2
    assert stats.map_sends.as_dict()["fallback_successes"] == 1


@pytest.mark.parametrize(
    "route,code,success",
    [("cps", "202", 1), ("cps", "403", 0), ("legacy", "200", 0), ("cps", "oops", 0)],
)
def test_map_success_needs_matching_attempt_and_http_code(route, code, success):
    stats = _stats(
        _map_event("attempt", 5, "route=cps"),
        _map_event("success", 5, f"route={route} code={code}"),
    )
    assert stats.map_sends.as_dict()["successes"] == success
    stats.append(_map_event("success", 5, f"route={route} code={code}"))
    assert stats.map_sends.as_dict()["incomplete"] == 1
    assert stats.map_sends.as_dict()["successes"] == 0


def test_map_missing_fallback_and_untagged_events_are_unproven():
    stats = _stats(
        _map_event("failed", 1, "route=cps final=0 reason=http_error code=401"),
        _map_event("attempt", 2, "route=legacy"),
        _map_event("success", 2, "route=legacy code=200"),
        _map_event("attempt", 3, "route=cps"),
        _map_event("success", 4, "route=cps code=202"),
        _map_event("success", 5, "host=cloud code=202"),
        _map_event("success", 6, "route=other code=200"),
        _map_event("attempt", 2, "route=cps"),
    )
    result = stats.map_sends.as_dict()
    assert result["successes"] == 1 and result["fallback_successes"] == 0
    assert result["incomplete"] == 3 and result["unclassified_events"] == 3
    for bad in ["4294967296", "0" * 4500]:
        assert (
            parse_upload_event(
                f"[CONNECTIVITY] attempt channel=sensors-connectivity seq={bad}"
            )
            is None
        )


def test_check_upload_health_warns_for_optional_channel_failures():
    report = check_upload_health(
        _stats(
            UploadEvent("connectivity", "attempt"),
            UploadEvent("connectivity", "failure", reason="HTTP error"),
        ),
        connectivity=UploadChannelConfig(mode="optional", min_success_rate=0.8),
    )

    assert report.status == "warn"
    assert report.warning_count == 2
    assert report.channels["connectivity"].failures == 1
    assert report.channels["connectivity"].success_rate == 0.0


def test_check_upload_health_fails_required_channel_without_successes():
    report = check_upload_health(
        _stats(
            UploadEvent("datalog", "attempt"),
            UploadEvent("datalog", "failure", reason="subscription missing"),
        ),
        datalog=UploadChannelConfig(mode="required", min_successes=1),
    )

    assert report.status == "fail"
    assert report.failure_count == 2
    assert report.channels["datalog"].failure_reasons == {"subscription missing": 1}


def test_check_upload_health_accepts_required_success_rate():
    report = check_upload_health(
        _stats(
            UploadEvent("connectivity", "attempt"),
            UploadEvent("connectivity", "success"),
            UploadEvent("connectivity", "attempt"),
            UploadEvent("connectivity", "failure", reason="timeout"),
            UploadEvent("connectivity", "attempt"),
            UploadEvent("connectivity", "success"),
        ),
        connectivity=UploadChannelConfig(
            mode="required",
            min_successes=2,
            min_success_rate=0.5,
            max_consecutive_failures=1,
        ),
    )

    assert report.status == "ok"
    assert report.channels["connectivity"].attempts == 3
    assert report.channels["connectivity"].successes == 2
    assert report.channels["connectivity"].success_rate == 2 / 3


def test_check_upload_health_warns_for_attempt_without_previous_outcome():
    report = check_upload_health(
        _stats(
            UploadEvent("datalog", "attempt"),
            UploadEvent("datalog", "attempt"),
            UploadEvent("datalog", "success"),
        ),
        datalog=UploadChannelConfig(mode="optional"),
    )

    channel = report.channels["datalog"]
    assert report.status == "warn"
    assert channel.attempts == 2
    assert channel.warnings == 1
    assert channel.warning_reasons == {"attempt_without_previous_outcome": 1}
    assert report.findings[0].code == "UPLOAD_LOG_SEQUENCE_WARNING"


@pytest.mark.parametrize(
    "mode,missing_status",
    [("required", "fail"), ("optional", "warn"), ("disabled", "ok")],
)
@pytest.mark.parametrize(
    "outcome", ["success", "failed reason=http_error code=500", None]
)
def test_health_probes_are_separate_from_delivery(mode, missing_status, outcome):
    lines = [
        f"[CONNECTIVITY] failed channel=sensors-connectivity seq=7 "
        f"stage=health reason={reason} host=probe code=-1 extension=kept"
        for reason in ["health_get_failed", "health_begin_failed", "health_get_failed"]
    ]
    if outcome:
        lines += ["[CONNECTIVITY] attempt channel=sensors-connectivity seq=7 host=post"]
        lines += (
            [f"[CONNECTIVITY] {outcome} channel=sensors-connectivity seq=7"]
            if outcome == "success"
            else [
                f"[CONNECTIVITY] failed channel=sensors-connectivity seq=7 "
                f"{outcome.removeprefix('failed ')}"
            ]
        )
    events = [parse_upload_event(line) for line in lines]
    assert all(event is not None for event in events)
    assert events[0].raw_fields["extension"] == "kept"
    assert events[0].as_event_payload()["raw_fields"]["reason"] == "health_get_failed"
    stats = _stats(*events)
    channel = stats.channel("connectivity")
    summary = channel.as_dict()
    report = check_upload_health(stats, connectivity=UploadChannelConfig(mode=mode))
    result = report.as_dict()["channels"]["connectivity"]
    assert summary["health_checks"] == result["health_checks"] == 3
    assert sum(result["health_check_reasons"].values()) == 3
    assert summary["attempts"] == result["attempts"] == int(outcome is not None)
    assert result["failures"] == int(outcome is not None and outcome != "success")
    assert result["successes"] == int(outcome == "success")
    assert result["success_rate"] == (
        None if outcome is None else float(outcome == "success")
    )
    assert result["max_consecutive_failures"] == result["failures"]
    assert result["warnings"] == 0
    assert summary["targets"] == (["post"] if outcome else [])
    assert channel.observed == (outcome is not None)
    assert report.status == ("ok" if outcome == "success" else missing_status)


@pytest.mark.parametrize(
    "reason",
    [
        "http_error",
        "begin_failed",
        "wifi_disconnected",
        "no_server_available",
        "encryption_failed",
        "health_unknown",
        "health_get_failed_extra",
        "health_get_failed",
        "health_begin_failed",
    ],
)
def test_non_health_failures_remain_delivery_failures(reason):
    event = parse_upload_event(
        f"[CONNECTIVITY] failed channel=sensors-connectivity seq=3 reason={reason}"
    )
    assert event is not None and not event.is_health_check
    channel = _stats(event).channel("connectivity")
    assert (
        channel.failures
        == channel.effective_attempts
        == channel.max_consecutive_failures
        == 1
    )
    assert channel.health_checks == 0


def test_health_does_not_reset_failure_streak_or_complete_pending_post():
    def event(tail):
        parsed = parse_upload_event(f"[CONNECTIVITY] {tail}")
        assert parsed is not None
        return parsed

    stats = _stats(
        event("failed channel=sensors-connectivity seq=1 reason=http_error"),
        event("attempt channel=sensors-connectivity seq=2"),
        event(
            "failed channel=sensors-connectivity seq=2 "
            "stage=health reason=health_get_failed"
        ),
        event("failed channel=sensors-connectivity seq=2 reason=http_error"),
        event("attempt channel=sensors-connectivity seq=2 encoding=proto"),
        event(
            "failed channel=sensors-connectivity seq=2 "
            "stage=health reason=health_begin_failed"
        ),
        event("attempt channel=sensors-connectivity seq=2 encoding=json"),
        event("success channel=sensors-connectivity seq=2"),
    )
    channel = stats.channel("connectivity")
    assert channel.failures == 2
    assert channel.successes == 1
    assert channel.success_rate == 1 / 3
    assert channel.max_consecutive_failures == 2
    assert channel.attempts == 3
    assert channel.warnings == 1
    assert channel.last_status == "success"


def test_health_reason_in_datalog_is_not_exempted():
    parsed = parse_upload_event("[DATALOG] failed reason=health_get_failed")
    assert parsed is not None and not parsed.is_health_check
    assert _stats(parsed).channel("datalog").failures == 1


@pytest.mark.parametrize("route", ["legacy", "cps"])
@pytest.mark.parametrize("mode", ["optional", "required", "disabled"])
def test_route_check_without_post(route, mode):
    stats = _stats(
        _map_event("failed", 1, "stage=health reason=health_get_failed"),
        _map_event("failed", 1, "route=shared final=1 reason=time_not_synced"),
        _map_event("failed", 2, "route=cps final=0 reason=payload_empty"),
        _map_event("failed", 2, "route=legacy final=1 reason=no_server_available"),
        _map_event("attempt", 3, "host=cloud"),
        _map_event("success", 3, "route=cps code=202"),
        _map_event("success", 4, "route=legacy code=200"),
        parse_upload_event("[DATALOG] failed reason=rpc_error code=1010"),
    )
    report = check_upload_health(stats, map_check=MapCheck(route, mode))
    assert report.map_check["status"] == (
        "disabled" if mode == "disabled" else "unconfirmed"
    )
    assert report.map_check["count"] == 0
    assert report.status == ("fail" if mode == "required" else "ok")
    assert len(report.findings) == int(mode == "required")
    assert report.warning_count == 0
    assert report.channels["datalog"].rpc_codes == {"1010": 1}


@pytest.mark.parametrize("route", ["legacy", "cps"])
def test_failed_or_pending_legacy_attempt_and_single_cps_success(route):
    policy = MapCheck(route, "required")
    stats = _stats(_map_event("attempt", 1, f"route={route}"))
    assert policy.evaluate(stats)["count"] == int(route == "legacy")
    stats.append(
        _map_event("failed", 1, f"route={route} final=1 reason=http_error code=500")
    )
    assert policy.evaluate(stats)["count"] == int(route == "legacy")
    stats.append(
        _map_event("attempt", 2, f"route={route} host=node:443/path?secret=hidden")
    )
    stats.append(_map_event("success", 2, f"route={route} code=202"))
    stats.append(
        _map_event("failed", 3, "route=shared final=1 reason=wifi_disconnected")
    )
    assert policy.evaluate(stats)["count"] == (2 if route == "legacy" else 1)
    row = stats.map_sends.as_dict()["routes"][route]
    assert row["success_rate"] == 0.5 and row["targets"] == ["node"]
    assert row["accepted"] == 1 and row["reasons"] == {"http_error": 1}


@pytest.mark.parametrize(
    "suffix",
    [
        "route=legacy route=cps",
        "seq=1",
        "stage=probe",
        "final=1",
        "code=200",
        "bad",
    ],
)
def test_ambiguous_attempt_cannot_confirm_either_route(suffix):
    for route in ["legacy", "cps"]:
        stats = _stats(
            _map_event("attempt", 1, f"route={route} {suffix}"),
            _map_event("success", 1, f"route={route} code=200"),
        )
        assert MapCheck(route, "required").evaluate(stats)["count"] == 0


def test_duplicate_result_revokes_cps_evidence_and_does_not_leak_to_next_send():
    policy = MapCheck("cps", "required")
    stats = _stats(
        _map_event("attempt", 3, "route=cps"),
        _map_event("success", 3, "route=cps code=208"),
    )
    assert policy.evaluate(stats)["count"] == 1
    stats.append(_map_event("success", 3, "route=cps code=202"))
    stats.append(_map_event("attempt", 4, "route=cps host=a"))
    stats.append(_map_event("success", 4, "route=cps host=b code=202"))
    assert policy.evaluate(stats)["count"] == 0
    assert stats.map_sends.as_dict()["routes"]["cps"]["ambiguous"] == 2


def test_unclassified_and_contradictory_events_do_not_prove_a_route():
    stats = _stats(
        _map_event("attempt", 1, "route=other"),
        _map_event("attempt", 1, "route=legacy"),
        _map_event("attempt", 2, "route=cps"),
        _map_event("failed", 2, "route=cps final=0 reason=http_error code=403"),
        _map_event("attempt", 2, "route=legacy"),
        _map_event("success", 2, "route=cps code=202"),
        _map_event("attempt", 3, "route=cps"),
        _map_event("success", 3, "route=cps code=403 code=202"),
        _map_event("attempt", 4, "route=legacy stage=health"),
    )
    sends = stats.map_sends.as_dict()
    assert sends["unclassified_events"] == 1
    assert sends["routes"]["legacy"]["valid_attempts"] == 0
    assert sends["routes"]["cps"]["valid_attempts"] == 0
    assert sends["routes"]["cps"]["accepted"] == 0
    assert stats.channel("connectivity").health_checks == 1
