from altruist_tester.parsers.subsystem_events import (
    SubsystemEvent,
    parse_sd_diagnostic,
    parse_subsystem_event,
)


def test_sd_command_handles_right_aligned_arduino_uptime():
    for ms in (0, 5, 99999, 100000, 1000000):
        for message, reason in (
            ("crc error", "crc"),
            ("token error [13] 0x31", "token"),
        ):
            line = f"[{ms:6d}][W][sd_diskio.cpp:181] sdCommand(): {message}"
            assert parse_sd_diagnostic(line) == {
                "action": "command_error",
                "reason": reason,
            }
            assert parse_sd_diagnostic("prefix " + line) is None
            assert parse_sd_diagnostic(line + " extra") is None
    for invalid in ("", "      ", "-1", "1 2", "\t1", "      1"):
        assert (
            parse_sd_diagnostic(
                f"[{invalid}][W][sd_diskio.cpp:181] sdCommand(): crc error"
            )
            is None
        )


def test_sd_failure_delta_requires_exact_positive_uint32():
    prefix = "[64175] [INFO] [SD][DEV] csv write fails (+): "
    for bad in ("0", "-1", "1.5", " 2", "2 trailing", "4294967296"):
        assert parse_sd_diagnostic(prefix + bad) is None
    for tag in ("csv writes", "sd lock busy"):
        assert parse_sd_diagnostic(prefix.replace("csv write fails", tag) + "3") is None
    assert parse_sd_diagnostic(prefix + "4294967295") == {
        "action": "csv_failure_delta",
        "count": 4294967295,
    }


def test_parse_subsystem_error_event():
    event = parse_subsystem_event(
        "[SUBSYSTEM] error subsystem=sd reason=open_append_failed "
        "path=/data/SDS011/2026-07-24.csv"
    )

    assert event == SubsystemEvent(
        level="error",
        subsystem="sd",
        reason="open_append_failed",
        details={"path": "/data/SDS011/2026-07-24.csv"},
        line=(
            "[SUBSYSTEM] error subsystem=sd reason=open_append_failed "
            "path=/data/SDS011/2026-07-24.csv"
        ),
    )


def test_parse_subsystem_event_line():
    event = parse_subsystem_event(
        "[SUBSYSTEM] event subsystem=wifi reason=sta_recovery "
        "mode=deep status=6 ip=0.0.0.0"
    )

    assert event is not None
    assert event.level == "event"
    assert event.subsystem == "wifi"
    assert event.reason == "sta_recovery"
    assert event.details == {
        "mode": "deep",
        "status": "6",
        "ip": "0.0.0.0",
    }


def test_parse_subsystem_event_requires_subsystem_and_reason():
    assert parse_subsystem_event("[SUBSYSTEM] error reason=open_append_failed") is None
    assert parse_subsystem_event("[SUBSYSTEM] error subsystem=sd") is None
    assert (
        parse_subsystem_event("[ERROR] subsystem=sd reason=open_append_failed") is None
    )


def test_subsystem_event_payload_is_json_friendly():
    event = SubsystemEvent(
        level="error",
        subsystem="sensor",
        reason="json_overflow",
        details={"sensor": "BME680"},
        line="[SUBSYSTEM] error subsystem=sensor reason=json_overflow sensor=BME680",
    )

    assert event.as_event_payload() == {
        "level": "error",
        "subsystem": "sensor",
        "reason": "json_overflow",
        "details": {"sensor": "BME680"},
        "line": "[SUBSYSTEM] error subsystem=sensor reason=json_overflow sensor=BME680",
    }
