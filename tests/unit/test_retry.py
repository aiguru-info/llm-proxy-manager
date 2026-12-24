"""Unit tests for retry with exponential backoff (M6)."""

import asyncio
import sys
import types
from unittest.mock import AsyncMock

import pytest


# v5.22.32 — the fallback stub's RateLimitError now mirrors the real
# constructor. It used to be a bare `Exception` subclass, so this file built
# its exceptions as `RateLimitError("msg")` — a call the REAL class rejects
# (it requires `llm_provider` and `model`). That only ever worked because
# tests/unit/conftest.py had not yet imported real litellm, i.e. these tests
# exercised the retry path with an exception shape production never raises.
def _stub_rate_limit_init(self, message, llm_provider=None, model=None, **kw):
    Exception.__init__(self, message)
    self.llm_provider = llm_provider
    self.model = model


_stub = types.ModuleType("litellm")
_stub.RateLimitError = type(
    "RateLimitError",
    (Exception,),
    {"__init__": _stub_rate_limit_init},
)
_stub.acompletion = None  # pre-declare for monkeypatch
sys.modules.setdefault("litellm", _stub)
if not hasattr(sys.modules["litellm"], "RateLimitError"):
    sys.modules["litellm"].RateLimitError = _stub.RateLimitError
if not hasattr(sys.modules["litellm"], "acompletion"):
    sys.modules["litellm"].acompletion = None

# Use the same RateLimitError reference that retry.py imported at module-load
import app.routing.retry as _retry_mod  # noqa: E402
from app.routing.retry import _backoff, _parse_retry_after, acompletion_with_retry  # noqa: E402

RateLimitError = _retry_mod.RateLimitError


def _rate_limit_error(message="rate limited"):
    """A RateLimitError built the way litellm actually constructs one.

    Real litellm also synthesizes a 429 ``httpx.Response`` when none is
    passed, so ``.response`` is always present; tests that need specific
    headers overwrite it below.
    """
    return RateLimitError(message, llm_provider="test-provider", model="test-model")


def _exc_with_header(retry_after_value, case="cap"):
    """Build a fake RateLimitError carrying a mock response with Retry-After."""

    class _Resp:
        def __init__(self):
            if case == "cap":
                self.headers = {"Retry-After": str(retry_after_value)}
            elif case == "lower":
                self.headers = {"retry-after": str(retry_after_value)}
            else:
                self.headers = {}

    exc = _rate_limit_error()
    exc.response = _Resp()
    return exc


class TestParseRetryAfter:
    def test_default_when_no_response(self):
        exc = _rate_limit_error("no headers")
        assert _parse_retry_after(exc) == 5.0

    def test_reads_retry_after_header(self):
        exc = _exc_with_header(10)
        assert _parse_retry_after(exc) == 10.0

    def test_case_insensitive_header(self):
        exc = _exc_with_header(7, case="lower")
        assert _parse_retry_after(exc) == 7.0

    def test_invalid_header_falls_back(self):
        exc = _exc_with_header("not-a-number")
        assert _parse_retry_after(exc) == 5.0

    def test_negative_clamped_to_zero(self):
        exc = _exc_with_header(-5)
        assert _parse_retry_after(exc) == 0.0


class TestBackoff:
    def test_capped_at_max(self):
        # Very large retry_after should be capped at _MAX_WAIT_SEC=30
        result = _backoff(0, 100.0)
        assert result <= 30.0

    def test_scales_with_attempt(self):
        # Attempt 0: min(ra, 1*2)=2 → + jitter
        # Attempt 3: min(ra, 8*2)=16 → + jitter
        a0 = _backoff(0, 100.0)
        a3 = _backoff(3, 100.0)
        assert a3 > a0

    def test_respects_retry_after(self):
        # retry_after=1 should cap the exponential calculation
        for _ in range(10):
            result = _backoff(5, 1.0)
            assert result <= 1.0 * 1.25  # 1 + up to 25% jitter


class TestAcompletionWithRetry:
    @pytest.mark.asyncio
    async def test_success_first_try(self, monkeypatch):
        import litellm

        async def _succeed(model, messages, **kwargs):
            return {"content": "ok"}

        monkeypatch.setattr(litellm, "acompletion", _succeed)
        result = await acompletion_with_retry("gpt-4o", [{"role": "user", "content": "hi"}])
        assert result == {"content": "ok"}

    @pytest.mark.asyncio
    async def test_billing_error_not_retried(self, monkeypatch):
        """Billing-related RateLimitErrors must raise immediately."""
        import litellm

        call_count = {"n": 0}

        async def _always_fail(model, messages, **kwargs):
            call_count["n"] += 1
            raise _rate_limit_error("insufficient_quota: account has no billing enabled")

        monkeypatch.setattr(litellm, "acompletion", _always_fail)
        with pytest.raises(RateLimitError):
            await acompletion_with_retry(
                "gpt-4o", [{"role": "user", "content": "hi"}], max_retries=3
            )
        assert call_count["n"] == 1

    @pytest.mark.asyncio
    async def test_exhausts_max_retries(self, monkeypatch):
        import litellm

        call_count = {"n": 0}

        async def _always_rate_limit(model, messages, **kwargs):
            call_count["n"] += 1
            raise _rate_limit_error("429 Too Many Requests")

        async def _fake_sleep(s):
            pass

        monkeypatch.setattr(litellm, "acompletion", _always_rate_limit)
        monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

        with pytest.raises(RateLimitError):
            await acompletion_with_retry(
                "gpt-4o", [{"role": "user", "content": "hi"}], max_retries=2
            )
        assert call_count["n"] == 3

    @pytest.mark.asyncio
    async def test_retry_then_succeeds(self, monkeypatch):
        import litellm

        call_count = {"n": 0}

        async def _flaky(model, messages, **kwargs):
            call_count["n"] += 1
            if call_count["n"] < 2:
                raise _rate_limit_error("rate_limit_error: please back off")
            return {"content": "recovered"}

        async def _fake_sleep(s):
            pass

        monkeypatch.setattr(litellm, "acompletion", _flaky)
        monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

        result = await acompletion_with_retry(
            "gpt-4o", [{"role": "user", "content": "hi"}], max_retries=3
        )
        assert result == {"content": "recovered"}
        assert call_count["n"] == 2


# A retry is scoped to one request.
class TestModelReplacement:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [0, 1, 2])
    async def test_final_lookup_error_does_not_attempt_replacement(self, monkeypatch, limit):
        class Missing(Exception):
            pass

        failure = Missing("unavailable")
        errors = [_rate_limit_error() for _ in range(limit)] + [failure]
        call = AsyncMock(side_effect=errors)
        check = AsyncMock()
        monkeypatch.setattr(_retry_mod, "NotFoundError", Missing)
        monkeypatch.setattr(_retry_mod.litellm, "acompletion", call)
        monkeypatch.setattr(_retry_mod, "_backoff", lambda *_: 0)

        with pytest.raises(Missing) as error:
            await acompletion_with_retry(
                "gemini/gemini-2.0-flash", [], max_retries=limit, before_attempt=check
            )
        assert error.value is failure
        assert call.await_count == check.await_count == limit + 1

    @pytest.mark.asyncio
    async def test_replacement_logs_omit_exception_text(self, monkeypatch, caplog):
        class Missing(Exception):
            pass

        marker = "synthetic-private-detail"
        call = AsyncMock(side_effect=[Missing(marker), {"ok": True}])
        monkeypatch.setattr(_retry_mod, "NotFoundError", Missing)
        monkeypatch.setattr(_retry_mod.litellm, "acompletion", call)
        result = await acompletion_with_retry("gemini/gemini-2.0-flash", [], max_retries=1)
        assert result == {"ok": True}
        assert [c.kwargs["model"] for c in call.await_args_list] == [
            "gemini/gemini-2.0-flash",
            "gemini/gemini-2.5-flash",
        ]
        assert "deprecation.retry_with_replacement" in caplog.text
        assert marker not in caplog.text

    @pytest.mark.asyncio
    async def test_negative_retry_limit_makes_no_call(self, monkeypatch):
        call = AsyncMock()
        monkeypatch.setattr(_retry_mod.litellm, "acompletion", call)
        with pytest.raises(ValueError, match="max_retries"):
            await acompletion_with_retry("fixture", [], max_retries=-1)
        call.assert_not_awaited()

    @pytest.mark.parametrize("outcome", ["success", "failed", "revoked"])
    @pytest.mark.asyncio
    async def test_replacement_preserves_provider_defaults(self, monkeypatch, outcome):
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from app.models import database
        from app.models.db import Provider
        from app.providers.deprecations import check_model_deprecation

        class Missing(Exception):
            pass

        old = "gemini-2.0-flash"
        assert check_model_deprecation(old) == "gemini-2.5-flash"
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
        monkeypatch.setattr(_retry_mod, "NotFoundError", Missing)
        monkeypatch.setattr(
            "app.monitoring.llm_emergency_stop.is_llm_stopped_session_less",
            AsyncMock(return_value=False),
        )
        check = AsyncMock(side_effect=[None, PermissionError() if outcome == "revoked" else None])
        call = AsyncMock(side_effect=[Missing(), Missing() if outcome == "failed" else "ok"])
        monkeypatch.setattr(_retry_mod.litellm, "acompletion", call)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Provider.__table__.create)
            async with sessions() as db:
                for name in ["one", "two", "disabled"]:
                    db.add(
                        Provider(
                            id=name,
                            name=name,
                            provider_type="google",
                            enabled=name != "disabled",
                            default_model=old,
                            last_user_edit_at=42,
                        )
                    )
                await db.commit()
            request = acompletion_with_retry(f"gemini/{old}", [], before_attempt=check)
            if outcome == "success":
                assert await request == "ok"
            else:
                with pytest.raises(PermissionError if outcome == "revoked" else Missing):
                    await request
            assert call.await_count == (1 if outcome == "revoked" else 2)
            async with sessions() as db:
                query = select(Provider.default_model, Provider.last_user_edit_at)
                values = await db.execute(query)
                assert values.all() == [(old, 42)] * 3
        finally:
            await engine.dispose()

    def test_replacement_for_with_prefix(self):
        from app.routing.retry import _replacement_for

        assert _replacement_for("gemini/gemini-2.0-flash") == "gemini/gemini-2.5-flash"
        assert _replacement_for("anthropic/claude-3-opus-20240229") == "anthropic/claude-opus-4-7"
        assert _replacement_for("totally-fictional-model") is None

    @pytest.mark.asyncio
    async def test_not_found_retries_known_replacement(self, monkeypatch):
        import litellm

        import app.routing.retry as _r

        calls = []

        class _NF(Exception):
            pass

        monkeypatch.setattr(litellm, "NotFoundError", _NF, raising=False)
        monkeypatch.setattr(_r, "NotFoundError", _NF)

        async def _fake_completion(model, messages, **kwargs):
            calls.append(model)
            if model == "gemini/gemini-2.0-flash":
                raise _NF("404 model not found")
            return {"ok": True, "model": model}

        monkeypatch.setattr(litellm, "acompletion", _fake_completion)

        result = await _r.acompletion_with_retry(
            "gemini/gemini-2.0-flash",
            [{"role": "user", "content": "hi"}],
            max_retries=2,
        )
        assert result == {"ok": True, "model": "gemini/gemini-2.5-flash"}
        assert calls == ["gemini/gemini-2.0-flash", "gemini/gemini-2.5-flash"]

    @pytest.mark.asyncio
    async def test_not_found_without_replacement_reraises(self, monkeypatch):
        import litellm

        import app.routing.retry as _r

        class _NF(Exception):
            pass

        monkeypatch.setattr(litellm, "NotFoundError", _NF, raising=False)
        monkeypatch.setattr(_r, "NotFoundError", _NF)

        async def _fake_completion(model, messages, **kwargs):
            raise _NF("404 totally-fake-model not found")

        monkeypatch.setattr(litellm, "acompletion", _fake_completion)

        with pytest.raises(_NF):
            await _r.acompletion_with_retry(
                "totally-fake-model",
                [{"role": "user", "content": "hi"}],
                max_retries=2,
            )


# v5.22.58 — OpenAI project spend-cap 429 is a billing error, not a transient
# rate limit: it must raise on the first attempt (no retries / no sleeps).
_SPEND_LIMIT_MSG = "Your project has reached its configured enforced spend limit"


def test_spend_limit_text_is_billing_error():
    from app.routing.circuit_breaker import classify_error, is_billing_error

    assert is_billing_error(_SPEND_LIMIT_MSG)
    assert is_billing_error("Error code: 429 - " + _SPEND_LIMIT_MSG.upper())
    assert classify_error(_SPEND_LIMIT_MSG) == "billing"


@pytest.mark.asyncio
async def test_spend_limit_429_not_retried(monkeypatch):
    calls = []
    sleeps = []

    async def fake_acompletion(model, messages, **kw):
        calls.append(1)
        raise _rate_limit_error(_SPEND_LIMIT_MSG)

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(sys.modules["litellm"], "acompletion", fake_acompletion)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with pytest.raises(RateLimitError):
        await acompletion_with_retry("gpt-4o", [{"role": "user", "content": "hi"}], max_retries=3)
    assert len(calls) == 1
    assert sleeps == []
