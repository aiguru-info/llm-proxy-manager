"""Resolve the same Ollama endpoint for gateway dispatch and local accounting."""

import os
import re

from app.config import settings


def ollama_endpoint(provider) -> str:
    url = provider.base_url or os.getenv("OLLAMA_API_BASE") or "http://localhost:11434"
    url = url.rstrip("/")
    configured = settings.local_accel_ollama_url.rstrip("/")

    def loopback_key(endpoint: str) -> str:
        return re.sub(r"^(https?://)localhost(?=[:/]|$)", r"\g<1>127.0.0.1", endpoint, flags=re.I)

    # Bind dispatch to the exact probe address once these loopback names match.
    if loopback_key(url) == loopback_key(configured):
        return configured
    return url
