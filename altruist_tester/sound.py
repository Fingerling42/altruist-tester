"""Compare separate Urban UART intervals with a shared external sound cue."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median

PHASE = timedelta(minutes=4)
GUARD = timedelta(seconds=3)


@dataclass(slots=True)
class SoundCheck:
    start: datetime
    rise_db: float
    levels: dict[str, list[float]] = field(
        default_factory=lambda: {"before": [], "during": [], "after": []}
    )

    def schedule(self) -> dict:
        return {
            "start_utc": self.start.isoformat(),
            "stop_utc": (self.start + PHASE).isoformat(),
            "min_rise_db": self.rise_db,
        }

    def observe(
        self, snapshot: dict, previous: dict, origin: datetime, received: datetime
    ) -> None:
        noise = snapshot["noise"]
        interval = noise["interval"]
        blocks = interval.get("successful_blocks", 0)
        duration = interval["end_ms"] - interval["start_ms"]
        start = origin + timedelta(milliseconds=interval["start_ms"])
        end = origin + timedelta(milliseconds=interval["end_ms"])
        # Ignore partial state updates, SDS pauses and delayed or buffered UART.
        if (
            snapshot["snapshot_seq"] != previous["snapshot_seq"] + 1
            or snapshot["state"] != "ok"
            or "probes" in snapshot
            or duration < snapshot["settings"]["publish_interval_ms"]
            or blocks * 1000 < duration
            or noise["sds_pause"]["excluded_ms_total"]
            != previous["noise"]["sds_pause"]["excluded_ms_total"]
            or abs(received - end) > GUARD
        ):
            return
        for offset, phase in enumerate(("before", "during", "after"), start=-1):
            left = self.start + offset * PHASE
            if left + GUARD <= start and end <= left + PHASE - GUARD:
                self.levels[phase].append(interval["level_sum_dba"] / blocks)
                break

    def report(self) -> dict:
        counts = {name: len(values) for name, values in self.levels.items()}
        medians = {
            name: median(values) for name, values in self.levels.items() if values
        }
        status = "incomplete"
        if min(counts.values()) >= 3:
            before, during, after = (
                medians["before"],
                medians["during"],
                medians["after"],
            )
            if during - before < self.rise_db:
                status = "weak_response"
            elif during - after < self.rise_db or abs(after - before) >= self.rise_db:
                status = "background_changed"
            else:
                status = "observed"
        return {
            **self.schedule(),
            "intervals": counts,
            "median_dba": medians,
            "status": status,
        }
