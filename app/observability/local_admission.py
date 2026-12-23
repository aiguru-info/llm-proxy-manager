"""Aggregate admission decisions for one gateway, separate from the general scrape."""

from collections import Counter

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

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


class _Snapshot:
    def __init__(self, depth: int):
        self.depth = depth

    def collect(self):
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
