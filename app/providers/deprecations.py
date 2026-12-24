"""Model retirement advice for administrators and request-local retries.

Keep this registry independent of the database. A model name may be used
by multiple deployments, including local compatible adapters. A provider
test or model scan can suggest a replacement for the operator to review.
"""

from __future__ import annotations

# Deprecated model IDs → replacement IDs. Comment with the announcement
# date so we can prune entries 6+ months after Google/Anthropic actually
# return 404 (the "no longer available to new users" 404 is a hard signal,
# not an aspiration).
MODEL_DEPRECATIONS: dict[str, str] = {
    # ── Google Gemini retirements (2026 sweep) ──
    "gemini-2.0-flash": "gemini-2.5-flash",
    "gemini-2.0-flash-exp": "gemini-2.5-flash",
    "gemini-2.0-pro": "gemini-2.5-pro",
    "gemini-2.0-pro-exp": "gemini-2.5-pro",
    "gemini-1.5-flash": "gemini-2.5-flash",
    "gemini-1.5-flash-8b": "gemini-2.5-flash",
    "gemini-1.5-pro": "gemini-2.5-pro",
    "models/gemini-2.0-flash": "gemini-2.5-flash",  # `models/` prefix variant
    "models/gemini-1.5-flash": "gemini-2.5-flash",
    "models/gemini-1.5-pro": "gemini-2.5-pro",
    # gemini/-prefix variants (litellm style)
    "gemini/gemini-2.0-flash": "gemini/gemini-2.5-flash",
    "gemini/gemini-1.5-flash": "gemini/gemini-2.5-flash",
    "gemini/gemini-1.5-pro": "gemini/gemini-2.5-pro",
    # ── Anthropic Claude retirements (older snapshots) ──
    # Anthropic publishes the active model list at api.anthropic.com/v1/models
    # so check there before adding entries here. These are well-known
    # retirements as of early 2026.
    "claude-3-5-sonnet-20241022": "claude-sonnet-4-6",
    "claude-3-5-sonnet-20240620": "claude-sonnet-4-6",
    "claude-3-opus-20240229": "claude-opus-4-7",
    "claude-3-haiku-20240307": "claude-haiku-4-5",
    # anthropic/-prefix variants (litellm style)
    "anthropic/claude-3-5-sonnet-20241022": "anthropic/claude-sonnet-4-6",
    "anthropic/claude-3-opus-20240229": "anthropic/claude-opus-4-7",
    "anthropic/claude-3-haiku-20240307": "anthropic/claude-haiku-4-5",
    # ── OpenAI retirements ──
    "gpt-4-turbo": "gpt-4o",
    "gpt-4-turbo-preview": "gpt-4o",
    "gpt-4-0125-preview": "gpt-4o",
    "gpt-3.5-turbo-16k": "gpt-4o-mini",
    "openai/gpt-4-turbo": "openai/gpt-4o",
    "openai/gpt-3.5-turbo-16k": "openai/gpt-4o-mini",
}


def check_model_deprecation(model: str | None) -> str | None:
    """Return the replacement model id if ``model`` is deprecated, else None.

    Used by /api/providers/{id}/test and /api/providers/{id}/scan-models
    to surface a deprecation warning in the UI alongside a successful
    scan, so operators can update the default before the upstream 404s.
    """
    if not model:
        return None
    return MODEL_DEPRECATIONS.get(model)
