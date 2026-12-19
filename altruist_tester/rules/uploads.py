"""Upload delivery health checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from altruist_tester.parsers.upload_events import UploadChannel
from altruist_tester.rules.severity import severity_for_upload_mode
from altruist_tester.uploads import UPLOAD_CHANNELS, UploadChannelStats, UploadStats

UploadMode = Literal["disabled", "optional", "required"]
UploadStatus = Literal["ok", "warn", "fail"]


@dataclass(frozen=True, slots=True)
class MapCheck:
    route: Literal["legacy", "cps"]
    mode: UploadMode

    def evaluate(self, stats: UploadStats) -> dict:
        sends = stats.map_sends.as_dict()
        row = sends["routes"].get(self.route, {})
        evidence = "valid_attempts" if self.route == "legacy" else "accepted"
        count = row.get(evidence, 0)
        if self.mode == "disabled":
            status, reason = "disabled", "CHECK_DISABLED"
        elif count:
            status, reason = (
                "confirmed",
                "LEGACY_ATTEMPT" if self.route == "legacy" else "CPS_ACCEPTED",
            )
        else:
            status = "unconfirmed"
            reason = (
                "LEGACY_ATTEMPT_MISSING"
                if self.route == "legacy"
                else "CPS_ACCEPTANCE_MISSING"
            )
        return dict(
            route=self.route,
            mode=self.mode,
            status=status,
            reason=reason,
            evidence=evidence,
            count=count,
        )


@dataclass(frozen=True, slots=True)
class UploadChannelConfig:
    """Rule configuration for one upload channel."""

    mode: UploadMode = "disabled"
    min_successes: int = 1
    min_success_rate: float = 0.8
    max_consecutive_failures: int | None = None


DEFAULT_UPLOAD_CHANNEL_CONFIG = UploadChannelConfig()


@dataclass(frozen=True, slots=True)
class UploadFinding:
    """One upload delivery finding."""

    status: UploadStatus
    channel: UploadChannel
    code: str
    message: str

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly finding."""

        return {
            "status": self.status,
            "channel": self.channel,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class UploadChannelReport:
    """Upload health report for one channel."""

    status: UploadStatus
    channel: UploadChannel
    mode: UploadMode
    attempts: int
    successes: int
    failures: int
    warnings: int
    health_checks: int
    health_check_reasons: dict[str, int]
    success_rate: float | None
    max_consecutive_failures: int
    targets: tuple[str, ...]
    failure_reasons: dict[str, int]
    rpc_codes: dict[str, int]
    warning_reasons: dict[str, int]
    findings: tuple[UploadFinding, ...]
    message: str

    @property
    def ok(self) -> bool:
        """Return True when the channel did not fail."""

        return self.status != "fail"

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly channel report."""

        return {
            "status": self.status,
            "channel": self.channel,
            "mode": self.mode,
            "attempts": self.attempts,
            "successes": self.successes,
            "failures": self.failures,
            "warnings": self.warnings,
            "health_checks": self.health_checks,
            "health_check_reasons": self.health_check_reasons,
            "success_rate": self.success_rate,
            "max_consecutive_failures": self.max_consecutive_failures,
            "targets": list(self.targets),
            "failure_reasons": self.failure_reasons,
            **({"rpc_codes": self.rpc_codes} if self.rpc_codes else {}),
            "warning_reasons": self.warning_reasons,
            "findings": [finding.as_dict() for finding in self.findings],
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class UploadHealthReport:
    """Aggregate upload delivery health report."""

    status: UploadStatus
    channels: dict[str, UploadChannelReport]
    warning_count: int
    failure_count: int
    findings: tuple[UploadFinding, ...]
    message: str
    map_check: dict | None = None

    @property
    def ok(self) -> bool:
        """Return True when upload checks did not fail."""

        return self.status != "fail"

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-friendly aggregate report."""

        return {
            "status": self.status,
            "channels": {
                channel: report.as_dict()
                for channel, report in sorted(self.channels.items())
            },
            "warning_count": self.warning_count,
            "map_check": self.map_check,
            "failure_count": self.failure_count,
            "findings": [finding.as_dict() for finding in self.findings],
            "message": self.message,
        }


def _finding(
    *,
    mode: UploadMode,
    channel: UploadChannel,
    code: str,
    message: str,
) -> UploadFinding:
    return UploadFinding(
        status=severity_for_upload_mode(mode),
        channel=channel,
        code=code,
        message=message,
    )


def _warning(
    *,
    channel: UploadChannel,
    code: str,
    message: str,
) -> UploadFinding:
    return UploadFinding(
        status="warn",
        channel=channel,
        code=code,
        message=message,
    )


def _warning_reasons_text(stats: UploadChannelStats) -> str:
    if not stats.warning_reasons:
        return "unknown"
    return ", ".join(
        f"{reason}={count}" for reason, count in sorted(stats.warning_reasons.items())
    )


def _channel_findings(
    stats: UploadChannelStats,
    config: UploadChannelConfig,
) -> tuple[UploadFinding, ...]:
    findings: list[UploadFinding] = []
    if stats.warnings:
        findings.append(
            _warning(
                channel=stats.channel,
                code="UPLOAD_LOG_SEQUENCE_WARNING",
                message=(
                    f"{stats.channel} upload log sequence has {stats.warnings} "
                    f"warning(s): {_warning_reasons_text(stats)}"
                ),
            )
        )
    if not stats.observed:
        findings.append(
            _finding(
                mode=config.mode,
                channel=stats.channel,
                code="UPLOAD_NOT_OBSERVED",
                message=f"{stats.channel} upload activity was not observed",
            )
        )
    if stats.successes < config.min_successes:
        findings.append(
            _finding(
                mode=config.mode,
                channel=stats.channel,
                code="UPLOAD_TOO_FEW_SUCCESSES",
                message=(
                    f"{stats.channel} upload successes {stats.successes} "
                    f"below required {config.min_successes}"
                ),
            )
        )
    if stats.success_rate is not None and stats.success_rate < config.min_success_rate:
        findings.append(
            _finding(
                mode=config.mode,
                channel=stats.channel,
                code="UPLOAD_SUCCESS_RATE_LOW",
                message=(
                    f"{stats.channel} upload success rate "
                    f"{stats.success_rate:.3f} below {config.min_success_rate:.3f}"
                ),
            )
        )
    if (
        config.max_consecutive_failures is not None
        and stats.max_consecutive_failures > config.max_consecutive_failures
    ):
        findings.append(
            _finding(
                mode=config.mode,
                channel=stats.channel,
                code="UPLOAD_CONSECUTIVE_FAILURES_HIGH",
                message=(
                    f"{stats.channel} upload had {stats.max_consecutive_failures} "
                    "consecutive failures; limit is "
                    f"{config.max_consecutive_failures}"
                ),
            )
        )

    return tuple(findings)


def _check_channel(
    stats: UploadChannelStats,
    config: UploadChannelConfig,
) -> UploadChannelReport:
    findings = () if config.mode == "disabled" else _channel_findings(stats, config)
    if config.mode == "disabled":
        status: UploadStatus = "ok"
        message = f"{stats.channel} upload check is disabled"
    elif findings:
        status = (
            "fail" if any(finding.status == "fail" for finding in findings) else "warn"
        )
        message = f"{stats.channel} upload delivery needs attention"
    else:
        status = "ok"
        message = f"{stats.channel} upload delivery satisfied configured thresholds"

    return UploadChannelReport(
        status=status,
        channel=stats.channel,
        mode=config.mode,
        attempts=stats.effective_attempts,
        successes=stats.successes,
        failures=stats.failures,
        warnings=stats.warnings,
        health_checks=stats.health_checks,
        health_check_reasons=dict(sorted(stats.health_check_reasons.items())),
        success_rate=stats.success_rate,
        max_consecutive_failures=stats.max_consecutive_failures,
        targets=tuple(sorted(stats.targets)),
        failure_reasons=dict(sorted(stats.failure_reasons.items())),
        rpc_codes=dict(stats.rpc_codes),
        warning_reasons=dict(sorted(stats.warning_reasons.items())),
        findings=findings,
        message=message,
    )


def check_upload_health(
    stats: UploadStats,
    *,
    map_check: MapCheck | None = None,
    connectivity: UploadChannelConfig = DEFAULT_UPLOAD_CHANNEL_CONFIG,
    datalog: UploadChannelConfig = DEFAULT_UPLOAD_CHANNEL_CONFIG,
) -> UploadHealthReport:
    """Check upload delivery according to configured channel modes."""

    configs = {
        "connectivity": connectivity,
        "datalog": datalog,
    }
    channel_reports = {
        channel: _check_channel(stats.channel(channel), configs[channel])
        for channel in UPLOAD_CHANNELS
    }
    findings = tuple(
        finding for report in channel_reports.values() for finding in report.findings
    )
    check = map_check.evaluate(stats) if map_check else None
    if check and check["status"] == "unconfirmed" and check["mode"] == "required":
        message = (
            "No unambiguous Legacy POST attempt observed"
            if check["route"] == "legacy"
            else "No CPS attempt matched a successful CPS HTTP response"
        )
        findings += (UploadFinding("fail", "connectivity", check["reason"], message),)
    warning_count = sum(1 for finding in findings if finding.status == "warn")
    failure_count = sum(1 for finding in findings if finding.status == "fail")

    if failure_count:
        status: UploadStatus = "fail"
        message = f"{failure_count} upload checks failed"
    elif warning_count:
        status = "warn"
        message = f"{warning_count} upload checks produced warnings"
    else:
        status = "ok"
        message = "No blocking upload findings"

    return UploadHealthReport(
        status=status,
        channels=channel_reports,
        map_check=check,
        warning_count=warning_count,
        failure_count=failure_count,
        findings=findings,
        message=message,
    )
