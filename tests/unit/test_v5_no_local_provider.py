"""v5.0.4 — coordinator-local without a self-hosted provider must 503
with ``X-Compliance-Refusal-Reason: no-compliant-local-provider``
(hub-team-flagged F anomaly on 2026-06-04 smoke matrix run).

The shape is:

- ``ComplianceNoLocalProviderError`` is a subclass of
  ``ComplianceNoSubstituteError`` so legacy catches still see it.
- ``refusal_headers_no_local`` emits the new reason code.
- ``select_provider_with_503`` raises the new error when the
  caller requests ``coordinator-local`` and no provider satisfies
  ``is_self_hosted_provider``.
- messages.py / completions.py catch the more specific error
  BEFORE the generic NoSubstitute one and emit a
  ``compliance_no_local_provider`` audit event.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.api._request_pipeline import select_provider_with_503
from app.compliance import (
    ComplianceNoLocalProviderError,
    ComplianceNoSubstituteError,
    refusal_headers_no_local,
)
from app.models.db import Provider


def test_no_local_provider_is_subclass_of_no_substitute():
    """Legacy code that catches ComplianceNoSubstituteError still works."""
    assert issubclass(ComplianceNoLocalProviderError, ComplianceNoSubstituteError)


def test_no_local_error_carries_zero_dropped_count():
    """It's not a 'filtered out by policy' case — no providers were
    dropped, just none qualified as self-hosted."""
    e = ComplianceNoLocalProviderError()
    assert e.n_dropped == 0
    assert e.blocked_companies == set()


def test_refusal_headers_no_local_shape():
    """CADC §6.2 specifies the exact header values."""
    h = refusal_headers_no_local(audit_id="comp_abc")
    assert h["X-Compliance-Refusal"] == "true"
    assert h["X-Compliance-Refusal-Reason"] == "no-compliant-local-provider"
    assert h["X-Compliance-Audit-Id"] == "comp_abc"


async def select_local(db):
    return await select_provider_with_503(
        db,
        hint=None,
        has_tools=False,
        has_images=False,
        key_record=SimpleNamespace(id="fixture", key_type="standard"),
        parsed_slug=SimpleNamespace(bare_model="coordinator-local", sort_mode=None),
        alias=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True])
async def test_select_provider_with_503_requires_active_local_provider(isolated_sessions, removed):
    async with isolated_sessions() as db:
        if removed:
            db.add(
                Provider(
                    id="removed",
                    name="Removed",
                    provider_type="ollama",
                    enabled=True,
                    deleted_at=datetime.now(UTC),
                )
            )
            await db.commit()
        with pytest.raises(ComplianceNoLocalProviderError):
            await select_local(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, owner", [("ollama", None), ("compatible", "internal")])
async def test_select_provider_with_503_routes_to_local_provider(isolated_sessions, kind, owner):
    async with isolated_sessions() as db:
        db.add(
            Provider(
                id="local",
                name="Local",
                provider_type=kind,
                owner_company=owner,
                enabled=True,
                default_model="llama3-70b-instruct",
            )
        )
        await db.commit()
        route = await select_local(db)
        assert route.provider.id == "local"
