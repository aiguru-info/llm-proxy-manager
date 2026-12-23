"""Aggregate admission decisions and durations for one gateway, separate from the general scrape."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, HistogramMetricFamily

from app.config import settings
from app.resources.errors import ADMISSION_CONTRACT

_counts: Counter[tuple[str, str]] = Counter()
_allowed = {("admit", "direct"), ("queued", "wait")} | {
    ("reject", code) for code in ADMISSION_CONTRACT
}


def enabled() -> bool:
    return (
        settings.local_accel_enabled
        and settings.local_accel_admission_enabled
        and settings.local_accel_admission_metrics_enabled
    )


def observe(decision: str, reason: str) -> None:
    if enabled() and (decision, reason) in _allowed:
        _counts[decision, reason] += 1


_STAGES = {
    "model_load": "Seconds spent requesting and confirming a local model load.",
    "model_unload": "Seconds spent requesting and confirming a local model unload.",
    "queue_wait": "Seconds from a committed queue entry to release of its ticket.",
}
_LIMITS = (0.1, 0.5, 1, 5, 15, 30, 60, 90, 120, 240, 3600)


@dataclass
class _Times:
    seconds: float = 0.0
    count: int = 0
    buckets: Counter = field(default_factory=Counter)

    def observe(self, seconds: float) -> None:
        self.seconds += seconds
        self.count += 1
        for limit in _LIMITS:
            if seconds <= limit:
                self.buckets[limit] += 1

    def histogram(self, stage: str):
        bounds = [(str(limit), self.buckets[limit]) for limit in _LIMITS]
        bounds.append(("+Inf", self.count))
        return HistogramMetricFamily(
            f"llmp_local_{stage}_seconds", _STAGES[stage], buckets=bounds, sum_value=self.seconds
        )


_times: dict[str, _Times] = {}


def timings_enabled() -> bool:
    return settings.local_accel_enabled and settings.local_accel_timings_enabled


def start_timing() -> float | None:
    return monotonic() if timings_enabled() else None


def finish_timing(stage: str, started: float | None) -> None:
    if started is None or stage not in _STAGES or not timings_enabled():
        return
    if stage not in _times:
        _times[stage] = _Times()
    _times[stage].observe(max(0.0, monotonic() - started))


@contextmanager
def measure(stage: str):
    started = start_timing()
    try:
        yield
    finally:
        finish_timing(stage, started)


class _Snapshot:
    def __init__(self, depth: int):
        self.depth = depth

    def collect(self):
        if timings_enabled():
            for stage in _STAGES:
                yield (_times.get(stage) or _Times()).histogram(stage)
        if not enabled():
            return
        yield GaugeMetricFamily(
            "llmp_local_queue_depth",
            "Current tickets waiting for local accelerator dispatch.",
            value=self.depth,
        )
        totals = CounterMetricFamily(
            "llmp_local_admission_total",
            "Initial local accelerator admission decisions in this process.",
            labels=["decision", "reason"],
        )
        for labels, count in sorted(_counts.items()):
            totals.add_metric(list(labels), count)
        yield totals


def render(depth: int) -> bytes:
    # A dedicated registry excludes process metrics and label creation times.
    registry = CollectorRegistry()
    registry.register(_Snapshot(depth))
    return generate_latest(registry)
