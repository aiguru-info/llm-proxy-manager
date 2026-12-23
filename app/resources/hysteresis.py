"""Single-backend swap policy using observed residency and a monotonic clock."""

import logging
from collections import OrderedDict, deque

from app.config import settings
from app.resources.residency import model_tag


class SwapPolicy:
    def __init__(self):
        self.resident: str | None = None
        self.last_loaded: str | None = None
        self.dwell_from: float | None = None
        self.unloaded_at: float | None = None
        self.swaps: deque[float] = deque()
        self.affinities: OrderedDict[tuple[str, bytes], tuple[str, float]] = OrderedDict()

    def observe(self, model: str | None, now: float) -> None:
        model = model_tag(model) if model else None
        while self.swaps and now >= self.swaps[0] + 3600:
            self.swaps.popleft()
        if model == self.resident:
            return
        if self.resident is not None:
            self.unloaded_at = now
        if model is not None:
            self.dwell_from = now
            if self.last_loaded is not None and self.last_loaded != model:
                from app.observability.prometheus import LOCAL_MODEL_SWAPS_TOTAL

                self.swaps.append(now)
                LOCAL_MODEL_SWAPS_TOTAL.inc()
                if len(self.swaps) == settings.local_accel_max_swaps_per_hour:
                    logging.getLogger(__name__).warning("local_accelerator.swap_budget_reached")
            self.last_loaded = model
        self.resident = model

    def delay(
        self, model: str, key: tuple[str, bytes] | None, now: float, *, allow_cold: bool = False
    ) -> int:
        target = model_tag(model)
        while self.swaps and now >= self.swaps[0] + 3600:
            self.swaps.popleft()
        if self.resident == target:
            return 0
        deadlines = [now]
        limit = settings.local_accel_max_swaps_per_hour
        if len(self.swaps) >= limit:
            # External switches can push the observed count above the cap.
            deadlines.append(self.swaps[-limit] + 3600)
        if not allow_cold and self.resident and self.dwell_from is not None:
            deadlines.append(self.dwell_from + settings.local_accel_dwell_sec)
        if self.unloaded_at is not None:
            deadlines.append(self.unloaded_at + settings.local_accel_cooldown_sec)
        affinity = self.affinities.get(key) if key else None
        if affinity and affinity[0] == self.resident:
            deadlines.append(affinity[1])

        # Adding a duration and then subtracting the same fractional clock
        # reading can turn 90 seconds into 90.00000000000001. Only round up
        # if waiting the whole seconds would still leave us short.
        deadline = max(deadlines)
        seconds = int(deadline - now)
        return seconds + 1 if now + seconds < deadline else seconds

    def completed(self, model: str, now: float) -> None:
        if self.resident == model_tag(model):
            self.dwell_from = now

    def remember(self, model: str, key: tuple[str, bytes] | None, now: float) -> None:
        if key is None or not settings.local_accel_sticky_ttl_sec:
            return
        while self.affinities and next(iter(self.affinities.values()))[1] <= now:
            self.affinities.popitem(last=False)
        # The first answer may have loaded a new model since the last probe.
        # delay() only applies the preference when residency is observed.
        self.affinities[key] = (model_tag(model), now + settings.local_accel_sticky_ttl_sec)
        self.affinities.move_to_end(key)
        if len(self.affinities) > 4096:
            self.affinities.popitem(last=False)


swap_policy = SwapPolicy()
