"""Attach the configured host's observed residency to LMRH candidates."""

from urllib.parse import urlsplit

from app.config import settings
from app.providers.ollama_endpoint import ollama_endpoint
from app.resources.probe import HostSnapshot, collect_snapshot
from app.resources.residency import model_tag, residency


def observed_accelerator(snapshot: HostSnapshot, model: str) -> str:
    """A local endpoint alone cannot substantiate a specific GPU hint."""
    if (
        not snapshot.ollama_ok
        or len(snapshot.gpus) != 1
        or len(snapshot.ollama_models) != 1
        or residency.lock.locked()
        or residency.transition == "error"
    ):
        return "local"
    try:
        endpoint = urlsplit(settings.local_accel_ollama_url)
        if endpoint.scheme not in {"http", "https"} or endpoint.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            return "local"
    except ValueError:
        return "local"
    gpu = snapshot.gpus[0]
    row = snapshot.ollama_models[0]
    if (
        gpu.source not in {"nvml", "nvidia-smi", "amdgpu"}
        or (gpu.vram_total_mb or 0) <= 0
        or model_tag(row.name) != model_tag(model)
        or not 0 < (row.size_vram_mb or 0) <= gpu.vram_total_mb
    ):
        return "local"
    return gpu.accelerator_id


async def describe_accelerators(profiles, providers, requested_model, *, quote, hint):
    if not settings.local_accel_enabled:
        return
    if not quote and not (hint and (hint.get("accelerator") or hint.get("residency"))):
        return
    snapshot = None
    for profile in profiles:
        provider = providers[profile.provider_id]
        if provider.provider_type != "ollama" or ollama_endpoint(
            provider
        ) != settings.local_accel_ollama_url.rstrip("/"):
            profile.accelerator = "remote"
            continue
        if snapshot is None:
            snapshot = await collect_snapshot()
        model = requested_model or profile.model_id
        profile.accelerator = observed_accelerator(snapshot, model)
        if not snapshot.ollama_ok or len(snapshot.ollama_models) > 1:
            profile.residency = "unknown"
        elif residency.lock.locked() or residency.transition == "error":
            profile.residency = residency.transition or "unknown"
        elif any(model_tag(row.name) == model_tag(model) for row in snapshot.ollama_models):
            profile.residency = "warm"
            profile.predicted_load_ms = 0
        else:
            profile.residency = "cold"
            sizes = settings.local_accel_model_memory.get(
                model_tag(model)
            ) or settings.local_accel_model_memory.get(model)
            profile.predicted_load_ms = sizes.cold_load_ms if sizes else None
