"""Operator-initiated, exclusive model residency transitions for one Ollama backend."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx

from app.config import settings
from app.observability import local_admission
from app.providers.local_transport import direct_local_url
from app.resources.probe import reset_probe_cache


class ResidencyError(RuntimeError):
    """The backend could not confirm a requested transition."""


class ResidencyBusy(ResidencyError):
    """Another transition currently owns the accelerator."""


def model_tag(name: str) -> str:
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"


@dataclass
class ResidencyManager:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    desired: str | None = None
    transition: str | None = None
    _interrupted_load: bool = False

    def confirm_interrupted_load(self, models: list[str]) -> None:
        """An interrupted load may still finish on Ollama. Never retry the request."""
        if (
            self._interrupted_load
            and self.transition == "error"
            and not self.lock.locked()
            and self.desired
            and len(models) == 1
            and model_tag(models[0]) == model_tag(self.desired)
        ):
            self.transition = None
            self._interrupted_load = False

    def status(self, models: list[str], observed: bool) -> dict:
        state = self.transition
        if state is None:
            if not observed or len(models) > 1:
                state = "error"
            else:
                state = "ready" if models else "empty"
        return {"state": state, "desired_model": self.desired, "observed_models": models}

    async def _models(self, client: httpx.AsyncClient) -> list[str]:
        response = await client.get("api/ps")
        response.raise_for_status()
        rows = response.json()["models"]
        if not isinstance(rows, list):
            raise ResidencyError("Invalid Ollama residency snapshot")
        models = [row["name"] for row in rows]
        if any(not isinstance(name, str) or not name for name in models):
            raise ResidencyError("Invalid Ollama model name")
        if len(models) > 1:
            raise ResidencyError("Exclusive residency requires one Ollama model at a time")
        return models

    async def _wait(self, client: httpx.AsyncClient, target: str | None) -> list[str]:
        while True:
            models = await self._models(client)
            if [model_tag(m) for m in models] == ([model_tag(target)] if target else []):
                return models
            await asyncio.sleep(0.25)

    async def set_desired(self, target: str | None, client: httpx.AsyncClient) -> dict:
        """Hold the lock through observed eviction and confirmed arrival."""
        # Manual control requests should not accumulate behind a long cold load.
        if self.lock.locked():
            raise ResidencyBusy("A residency change is in progress")
        async with self.lock:
            self._interrupted_load = False
            self.desired = target
            self.transition = None
            reset_probe_cache()
            try:
                async with asyncio.timeout(240):
                    models = await self._models(client)
                    if [model_tag(m) for m in models] != ([model_tag(target)] if target else []):
                        if models:
                            self.transition = "unloading"
                            with local_admission.measure("model_unload"):
                                request = {"model": models[0], "keep_alive": 0, "stream": False}
                                response = await client.post("api/generate", json=request)
                                response.raise_for_status()
                                models = await self._wait(client, None)
                        if target:
                            self.transition = "loading"
                            with local_admission.measure("model_load"):
                                request = {"model": target, "stream": False}
                                response = await client.post("api/generate", json=request)
                                response.raise_for_status()
                                models = await self._wait(client, target)
            except asyncio.CancelledError:
                self._interrupted_load = self.transition == "loading"
                self.transition = "error"
                raise
            except (
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                KeyError,
                TypeError,
                ResidencyError,
            ) as exc:
                self._interrupted_load = self.transition == "loading" and isinstance(
                    exc, (TimeoutError, httpx.TimeoutException)
                )
                self.transition = "error"
                raise ResidencyError("Ollama could not confirm the requested residency") from None
            finally:
                reset_probe_cache()
            self.transition = None
            return self.status(models, True)


residency = ResidencyManager()


async def set_local_residency(model: str | None) -> dict:
    if not (
        settings.local_accel_enabled
        and settings.local_accel_manage_residency
        and settings.local_accel_backend == "ollama"
    ):
        raise PermissionError("Local residency control is disabled")
    from app.resources.admission import local_requests_in_flight

    if not direct_local_url(settings.local_accel_ollama_url):
        raise ResidencyError("Local model control requires a direct connection. Check NO_PROXY.")
    if local_requests_in_flight():
        raise ResidencyBusy("Active local inference must drain before changing residency")
    async with httpx.AsyncClient(
        base_url=settings.local_accel_ollama_url.rstrip("/") + "/", timeout=240
    ) as client:
        return await residency.set_desired(model, client)
