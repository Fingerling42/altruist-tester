"""Parser for firmware subsystem health events."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, cast

from altruist_tester.parsers.boot_events import parse_key_value_fields

SubsystemEventLevel = Literal["event", "error"]

_SUBSYSTEM_RE = re.compile(
    r"^\[SUBSYSTEM\]\s+(?P<level>event|error)\s+(?P<fields>.+?)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SubsystemEvent:
    """Parsed firmware subsystem event from one ``[SUBSYSTEM]`` line."""

    level: SubsystemEventLevel
    subsystem: str
    reason: str
    details: dict[str, str]
    line: str

    def as_event_payload(self) -> dict[str, Any]:
        """Return event as a JSON-friendly payload."""

        return {
            "level": self.level,
            "subsystem": self.subsystem,
            "reason": self.reason,
            "details": self.details,
            "line": self.line,
        }


def verified_csv_sensor(line: str) -> str | None:
    match = re.fullmatch(
        r"\[SUBSYSTEM\] event subsystem=sd reason=csv_verified "
        r"sensor=([A-Za-z0-9_-]{1,64})",
        line,
    )
    return match[1] if match else None


def parse_sd_diagnostic(line: str) -> dict[str, str | int] | None:
    """Extract SD logger operations without copying CSV paths or values."""

    if "[SD][DEV]" in line:
        match = re.fullmatch(
            r"\[[0-9]{1,10}\] \[INFO\] \[SD\]\[DEV\] "
            r"csv write fails \(\+\): ([1-9][0-9]{0,9})",
            line,
        )
        if match and int(match[1]) < 2**32:
            return {"action": "csv_failure_delta", "count": int(match[1])}
        return None

    if "[sd_diskio.cpp:" in line:
        if match := re.fullmatch(
            r"\[ {0,5}[0-9]+\]\[W\]\[sd_diskio\.cpp:[0-9]+\] sdCommand\(\): "
            r"(crc error|token error \[[0-9]+\] 0x[0-9a-fA-F]{1,2})",
            line,
        ):
            return {"action": "command_error", "reason": match[1].split()[0]}
        return None
    if "[SDCardLogger]" not in line:
        return None
    if match := re.fullmatch(
        r"\[DEBUG\] \[SDCardLogger\] Logged to: : "
        r"/sensors_data/([A-Za-z0-9_-]{1,64})/[0-9]{4}-[0-9]{2}-[0-9]{2}\.csv",
        line,
    ):
        return {"action": "csv_write", "sensor": match[1]}
    if match := re.fullmatch(
        r"\[[0-9]+\] \[INFO\] \[SDCardLogger\] Mounted at Hz : ([1-9][0-9]{0,8})",
        line,
    ):
        return {"action": "mount", "frequency_hz": int(match[1])}
    if match := re.fullmatch(
        r"\[[0-9]+\] \[INFO\] \[SDCardLogger\] Remount: : "
        r"(card_type_none|fs_inaccessible|root_open_failed)",
        line,
    ):
        return {"action": "remount", "reason": match[1]}
    return None


def parse_subsystem_event(line: str) -> SubsystemEvent | None:
    """Parse one current firmware ``[SUBSYSTEM]`` line."""

    stripped_line = line.strip()
    match = _SUBSYSTEM_RE.match(stripped_line)
    if match is None:
        return None

    fields = parse_key_value_fields(match.group("fields"))
    subsystem = fields.get("subsystem")
    reason = fields.get("reason")
    if not subsystem or not reason:
        return None

    level = cast(SubsystemEventLevel, match.group("level").lower())
    return SubsystemEvent(
        level=level,
        subsystem=subsystem,
        reason=reason,
        details={
            key: value
            for key, value in fields.items()
            if key not in {"subsystem", "reason"}
        },
        line=stripped_line,
    )
