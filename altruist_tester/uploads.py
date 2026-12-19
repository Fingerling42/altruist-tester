"""In-memory upload delivery statistics."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from altruist_tester.parsers.upload_events import UploadChannel, UploadEvent

UPLOAD_CHANNELS: tuple[UploadChannel, ...] = ("connectivity", "datalog")


@dataclass(slots=True)
class UploadChannelStats:
    """Mutable delivery counters for one upload channel."""

    channel: UploadChannel
    attempts: int = 0
    successes: int = 0
    failures: int = 0
    warnings: int = 0
    health_checks: int = 0
    health_check_reasons: dict[str, int] = field(default_factory=dict)
    max_consecutive_failures: int = 0
    last_status: str | None = None
    last_reason: str | None = None
    targets: set[str] = field(default_factory=set)
    failure_reasons: dict[str, int] = field(default_factory=dict)
    rpc_codes: Counter[str] = field(default_factory=Counter)
    warning_reasons: dict[str, int] = field(default_factory=dict)
    _current_consecutive_failures: int = 0
    _outcomes: int = 0
    _pending_attempt: bool = False

    @property
    def observed(self) -> bool:
        """Return whether any upload line was parsed for this channel."""

        return self.attempts + self.successes + self.failures + self.warnings > 0

    @property
    def effective_attempts(self) -> int:
        """Return attempts, falling back to outcomes when attempts are not logged."""

        return max(self.attempts, self._outcomes)

    @property
    def success_rate(self) -> float | None:
        """Return successful outcome ratio, if any outcomes were observed."""

        if self._outcomes == 0:
            return None
        return self.successes / self._outcomes

    def append(self, event: UploadEvent) -> None:
        """Add one upload event to the channel counters."""

        # Selection probes must not clear a pending POST or its failure streak.
        if event.is_health_check:
            self.health_checks += 1
            if event.reason:
                self.health_check_reasons[event.reason] = (
                    self.health_check_reasons.get(event.reason, 0) + 1
                )
            return

        self.last_status = event.status
        self.last_reason = event.reason
        if event.target:
            self.targets.add(event.target)

        if event.status == "attempt":
            if self._pending_attempt:
                self.warnings += 1
                reason = "attempt_without_previous_outcome"
                self.warning_reasons[reason] = self.warning_reasons.get(reason, 0) + 1
            self.attempts += 1
            self._pending_attempt = True
            return
        if event.status == "success":
            self.successes += 1
            self._outcomes += 1
            self._pending_attempt = False
            self._current_consecutive_failures = 0
            return
        if event.status == "failure":
            fields = event.raw_fields or {}
            code = fields.get("code", "")
            if (
                self.channel == "datalog"
                and fields.get("reason") == "rpc_error"
                and re.fullmatch(r"-?[1-9][0-9]{0,9}", code)
            ):
                self.rpc_codes[code] += 1
            self.failures += 1
            self._outcomes += 1
            self._pending_attempt = False
            self._current_consecutive_failures += 1
            self.max_consecutive_failures = max(
                self.max_consecutive_failures,
                self._current_consecutive_failures,
            )
            if event.reason:
                self.failure_reasons[event.reason] = (
                    self.failure_reasons.get(event.reason, 0) + 1
                )
            return

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly channel summary."""

        return {
            "channel": self.channel,
            "observed": self.observed,
            "attempts": self.effective_attempts,
            "logged_attempts": self.attempts,
            "successes": self.successes,
            "failures": self.failures,
            "warnings": self.warnings,
            "health_checks": self.health_checks,
            "health_check_reasons": dict(sorted(self.health_check_reasons.items())),
            "success_rate": self.success_rate,
            "max_consecutive_failures": self.max_consecutive_failures,
            "last_status": self.last_status,
            "last_reason": self.last_reason,
            "targets": sorted(self.targets),
            "failure_reasons": dict(sorted(self.failure_reasons.items())),
            **({"rpc_codes": dict(self.rpc_codes)} if self.rpc_codes else {}),
            "warning_reasons": dict(sorted(self.warning_reasons.items())),
        }


@dataclass(slots=True)
class MapSends:
    """Keep raw events separate from evidence validated per Map sequence."""

    routes: dict[str, dict] = field(default_factory=dict)
    unclassified_events: int = 0
    _outcomes: Counter = field(default_factory=Counter)
    _seq: int | None = None
    _attempt: str | None = None
    _target: str | None = None
    _seen: set[str] = field(default_factory=set)
    _fallback: bool = False
    _cps_attempt: bool = False
    _result: str | None = None

    def _count_sequence(self, counts: Counter) -> None:
        if not self._seen:
            return
        counts[self._result or "incomplete"] += 1
        if self._result == "incomplete":
            for route in self._seen:
                counts[route, "ambiguous"] += 1
            return
        if self._cps_attempt:
            counts["cps", "attempts"] += 1
        # A lone attempt proves Legacy transmission was started. A second,
        # contradictory event can still invalidate it until this seq ends.
        if self._attempt:
            counts[self._attempt, "attempts"] += 1
            if self._result in ("success", "fallback_success"):
                counts[self._attempt, "accepted"] += 1
            elif self._result is None:
                counts[self._attempt, "pending"] += 1

    def append(self, event: UploadEvent) -> None:
        fields = event.raw_fields or {}
        route = fields.get("route")
        seq = event.sequence
        if seq is None or (self._seq is not None and seq < self._seq):
            self.unclassified_events += 1
            return
        if seq != self._seq:
            self._count_sequence(self._outcomes)
            self._seq = seq
            self._attempt = self._result = self._target = None
            self._seen.clear()
            self._fallback = False
            self._cps_attempt = False
        if route not in {"legacy", "cps", "shared"}:
            self.unclassified_events += 1
            self._result = "incomplete"
            return
        self._seen.add(route)
        row = self.routes.setdefault(
            route,
            dict(
                attempt=0,
                success=0,
                failure=0,
                http={},
                targets=set(),
                reasons=Counter(),
                unpaired=0,
            ),
        )
        row[event.status] += 1
        if event.target:
            host = re.split(r"[:/?#]", event.target, maxsplit=1)[0]
            if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
                row["targets"].add(host)
        if event.status == "failure":
            reason = fields.get("reason", "")
            row["reasons"][
                reason if re.fullmatch(r"[a-z0-9_]{1,64}", reason) else "unknown"
            ] += 1
        if event.status != "attempt" and (self._attempt != route or self._result):
            row["unpaired"] += 1
        code = fields.get("code", "")
        http = (
            len(code) == 3
            and code.isascii()
            and code.isdigit()
            and "100" <= code < "600"
        )
        if http:
            row["http"][code] = row["http"].get(code, 0) + 1
        # A second outcome or mismatched attempt makes this sequence ambiguous.
        if (
            self._result
            or event.ambiguous
            or "stage" in fields
            or (self._fallback and route != "legacy")
            or ("final" in fields and event.status != "failure")
            or (event.status != "failure" and "reason" in fields)
            or (event.status == "attempt" and "code" in fields)
        ):
            self._result = "incomplete"
        elif event.status == "attempt":
            if self._attempt or route == "shared":
                self._result = "incomplete"
            self._attempt = route
            self._target = event.target
        elif self._attempt not in (None, route) or (
            self._target and event.target and self._target != event.target
        ):
            self._result = "incomplete"
        elif event.status == "success":
            if self._attempt != route or not http or not "200" <= code <= "208":
                self._result = "incomplete"
            else:
                self._result = "fallback_success" if self._fallback else "success"
        elif fields.get("final") == "1":
            self._result = "failure"
        elif fields.get("final") == "0" and route == "cps":
            self._cps_attempt = self._attempt == "cps"
            self._attempt = self._target = None
            self._fallback = True
        else:
            self._result = "incomplete"

    def as_dict(self) -> dict:
        counts = self._outcomes.copy()
        self._count_sequence(counts)
        routes = {}
        for route, row in self.routes.items():
            attempts = counts[route, "attempts"]
            accepted = counts[route, "accepted"]
            routes[route] = {
                **row,
                "targets": sorted(row["targets"]),
                "reasons": dict(row["reasons"]),
                "valid_attempts": attempts,
                "accepted": accepted,
                "success_rate": accepted / attempts if attempts else None,
                "pending": counts[route, "pending"],
                "ambiguous": counts[route, "ambiguous"],
            }
        return {
            "routes": routes,
            "successes": counts["success"] + counts["fallback_success"],
            "fallback_successes": counts["fallback_success"],
            "failures": counts["failure"],
            "incomplete": counts["incomplete"],
            "unclassified_events": self.unclassified_events,
        }


@dataclass(slots=True)
class UploadStats:
    """Upload delivery counters for all supported channels."""

    channels: dict[UploadChannel, UploadChannelStats] = field(
        default_factory=lambda: {
            channel: UploadChannelStats(channel) for channel in UPLOAD_CHANNELS
        }
    )
    map_sends: MapSends = field(default_factory=MapSends)

    def append(self, event: UploadEvent) -> None:
        """Add one parsed upload event."""

        self.channels[event.channel].append(event)
        if event.channel == "connectivity" and not event.is_health_check:
            self.map_sends.append(event)

    def channel(self, name: UploadChannel) -> UploadChannelStats:
        """Return stats for one upload channel."""

        return self.channels[name]

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly summary for all channels."""

        return {
            channel: self.channels[channel].as_dict() for channel in UPLOAD_CHANNELS
        }
