"""Ensure custom/unknown providers never silently select a hosted vendor."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.db import Base, Provider
from app.providers.scanner import test_provider as probe_provider
from app.routing.litellm_binding import build_litellm_kwargs, build_litellm_model
from app.routing.router import select_provider


def fake(kind, model=None, base=None):
    return SimpleNamespace(
        id="fixture-provider",
        name="fixture",
        provider_type=kind,
        default_model=model,
        base_url=base,
        api_key="fake",
        timeout_sec=30,
    )


@pytest.mark.parametrize("kind", ["unknown", "", "future-provider"])
def test_unknown_type_fails_even_with_selected_model(kind):
    with pytest.raises(RuntimeError, match="Unsupported provider type"):
        build_litellm_model(fake(kind, "my-model"))


@pytest.mark.parametrize("base", [None, "", "  ", "https://", "file:///tmp/api"])
def test_compatible_requires_explicit_http_endpoint(base):
    provider = fake("compatible", "model", base)
    with pytest.raises(RuntimeError, match="base URL"):
        build_litellm_model(provider)
    with pytest.raises(RuntimeError, match="base URL"):
        build_litellm_kwargs(provider)


def test_compatible_requires_model_but_accepts_request_model():
    provider = fake("compatible", base="http://localhost:8000/v1")
    with pytest.raises(RuntimeError, match="explicit model"):
        build_litellm_model(provider)
    assert build_litellm_model(provider, "custom-model") == "openai/custom-model"
    assert build_litellm_kwargs(provider)["api_base"] == "http://localhost:8000/v1"


@pytest.mark.parametrize(
    "kind,prefix",
    [
        ("anthropic-direct", "anthropic"),
        ("mistral", "mistral"),
        ("groq", "groq"),
        ("together", "together_ai"),
        ("fireworks", "fireworks_ai"),
    ],
)
def test_named_vendor_with_selected_model_uses_its_own_binding(kind, prefix):
    assert build_litellm_model(fake(kind, "selected-model")) == f"{prefix}/selected-model"
    with pytest.raises(RuntimeError, match="explicit model"):
        build_litellm_model(fake(kind))


@pytest.mark.asyncio
async def test_provider_probe_returns_configuration_error_without_calling_vendor(
    monkeypatch,
):
    import litellm

    completion = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", completion, raising=False)
    result = await probe_provider(fake("compatible", "model"))
    assert result["success"] is False
    assert "base URL" in result["error"]
    completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_skips_invalid_binding_and_selects_configured_endpoint():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add_all(
                [
                    Provider(
                        id="invalid-provider",
                        name="invalid",
                        provider_type="unknown",
                        default_model="model",
                        enabled=True,
                        priority=1,
                    ),
                    Provider(
                        id="local-provider",
                        name="local",
                        provider_type="compatible",
                        default_model="model",
                        base_url="http://localhost:8000/v1",
                        enabled=True,
                        priority=2,
                    ),
                ]
            )
            await db.commit()
            result = await select_provider(db, None, model_override="model")
            assert result.provider.id == "local-provider"
            assert result.litellm_model == "openai/model"
            assert result.litellm_kwargs["api_base"] == "http://localhost:8000/v1"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_route_rejects_all_invalid_providers():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add(
                Provider(
                    id="invalid-provider",
                    name="invalid",
                    provider_type="unknown",
                    default_model="model",
                    enabled=True,
                )
            )
            await db.commit()
            with pytest.raises(RuntimeError, match="valid type, endpoint and model"):
                await select_provider(db, None, model_override="model")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_compatible_model_scan_without_base_never_opens_client(monkeypatch):
    import httpx

    from app.providers.scanner import _fetch_openai_models

    factory = AsyncMock()
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    with pytest.raises(RuntimeError, match="base URL"):
        await _fetch_openai_models(fake("compatible", "model"))
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["http://localhost:8000", "http://localhost:8000/v1/"])
async def test_compatible_model_scan_respects_configured_base(monkeypatch, base):
    import httpx

    from app.providers.scanner import _fetch_openai_models

    response = SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"data": [{"id": "local-model"}]}
    )
    client = SimpleNamespace(get=AsyncMock(return_value=response))

    class ClientContext:
        async def __aenter__(self):
            return client

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: ClientContext())
    assert await _fetch_openai_models(fake("compatible", "model", base)) == ["local-model"]
    assert client.get.await_args.args[0] == "http://localhost:8000/v1/models"


@pytest.mark.asyncio
async def test_model_scan_entry_does_not_contact_default_vendor(monkeypatch):
    import httpx

    from app.providers.scanner import _fetch_model_list

    factory = AsyncMock()
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    assert await _fetch_model_list(fake("compatible", "model")) == []
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,model,base",
    [
        ("unknown", "selected", None),
        ("compatible", "selected", None),
        ("compatible", None, "http://localhost:8000/v1"),
    ],
)
async def test_keepalive_refuses_invalid_binding_before_upstream(monkeypatch, kind, model, base):
    import litellm

    from app.monitoring import keepalive
    from app.routing import circuit_breaker, router

    class SessionContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(circuit_breaker, "get_consecutive_opens", lambda _: 0)
    monkeypatch.setattr(keepalive, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(
        router, "resolve_chat_model_for_provider", AsyncMock(return_value=(model, None))
    )
    completion = AsyncMock()
    monkeypatch.setattr(litellm, "acompletion", completion, raising=False)
    await keepalive._probe_one(fake(kind, model, base))
    completion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [None, "other-local-model"])
@pytest.mark.parametrize("requested", ["gpt-example", "claude-example", "gemini-example"])
async def test_known_family_model_is_preserved_for_compatible_endpoint(default, requested):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add(
                Provider(
                    id="compatible-test",
                    name="local",
                    provider_type="compatible",
                    default_model=default,
                    base_url="http://localhost:8000/v1",
                    enabled=True,
                )
            )
            await db.commit()
            route = await select_provider(db, None, model_override=requested)
            assert route.litellm_model == f"openai/{requested}"
            assert route.litellm_kwargs["api_base"] == "http://localhost:8000/v1"
            assert route.cross_family_fallback is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_keepalive_uses_compatible_custom_endpoint_and_model(monkeypatch):
    import litellm

    from app.monitoring import keepalive
    from app.routing import circuit_breaker, router

    class SessionContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(circuit_breaker, "get_consecutive_opens", lambda _: 0)
    monkeypatch.setattr(keepalive, "AsyncSessionLocal", SessionContext)
    monkeypatch.setattr(keepalive, "record_outcome", AsyncMock())
    monkeypatch.setattr(
        router,
        "resolve_chat_model_for_provider",
        AsyncMock(return_value=("local-model", None)),
    )
    completion = AsyncMock(
        return_value=SimpleNamespace(usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))
    )
    monkeypatch.setattr(litellm, "acompletion", completion, raising=False)
    await keepalive._probe_one(fake("compatible", "local-model", "http://localhost:8000/v1"))
    assert completion.await_args.kwargs["model"] == "openai/local-model"
    assert completion.await_args.kwargs["api_base"] == "http://localhost:8000/v1"


@pytest.mark.asyncio
async def test_pinned_custom_endpoint_survives_known_family_filter():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add_all(
                [
                    Provider(
                        id="remote-provider",
                        name="remote",
                        provider_type="openai",
                        default_model="gpt-example",
                        enabled=True,
                    ),
                    Provider(
                        id="local-provider",
                        name="local",
                        provider_type="compatible",
                        default_model="local-model",
                        base_url="http://localhost:8000/v1",
                        enabled=True,
                    ),
                ]
            )
            await db.commit()
            route = await select_provider(
                db,
                None,
                model_override="gpt-example",
                pinned_provider_id="local-provider",
            )
            assert route.provider.id == "local-provider"
            assert route.litellm_model == "openai/gpt-example"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_family_fallback_skips_custom_provider_without_default():
    from app.models.db import ModelCapability

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add_all(
                [
                    Provider(
                        id="no-default",
                        name="no-default",
                        provider_type="compatible",
                        base_url="http://localhost:8000/v1",
                        enabled=True,
                        priority=1,
                    ),
                    Provider(
                        id="with-default",
                        name="with-default",
                        provider_type="compatible",
                        default_model="local-fallback",
                        base_url="http://localhost:8001/v1",
                        enabled=True,
                        priority=2,
                    ),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    ModelCapability(provider_id="no-default", model_id="different-model"),
                    ModelCapability(provider_id="with-default", model_id="different-model"),
                ]
            )
            await db.commit()
            route = await select_provider(db, None, model_override="gpt-unavailable")
            assert route.provider.id == "with-default"
            assert route.litellm_model == "openai/local-fallback"
            assert route.cross_family_fallback is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_explicit_named_vendor_accepts_selected_model_with_known_family():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add(
                Provider(
                    id="named-vendor",
                    name="named",
                    provider_type="groq",
                    default_model="gpt-oss-example",
                    enabled=True,
                )
            )
            await db.commit()
            route = await select_provider(db, None, model_override="gpt-oss-example")
            assert route.litellm_model == "groq/gpt-oss-example"
            assert route.cross_family_fallback is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["groq", "compatible"])
async def test_unscanned_mismatched_provider_does_not_displace_matching_native(kind):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add_all(
                [
                    Provider(
                        id="unrelated",
                        name="unrelated",
                        provider_type=kind,
                        default_model="other-model",
                        base_url="http://localhost:8000/v1",
                        enabled=True,
                        priority=1,
                    ),
                    Provider(
                        id="anthropic",
                        name="anthropic",
                        provider_type="anthropic",
                        default_model="claude-example",
                        enabled=True,
                        priority=2,
                    ),
                ]
            )
            await db.commit()
            route = await select_provider(db, None, model_override="claude-example")
            assert route.provider.id == "anthropic"
            assert route.litellm_model == "anthropic/claude-example"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cheapest_route_preserves_explicit_cross_family_fallback():
    from app.models.db import ModelCapability

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add(
                Provider(
                    id="custom",
                    name="custom",
                    provider_type="compatible",
                    default_model="local-fallback",
                    base_url="http://localhost:8000/v1",
                    enabled=True,
                )
            )
            await db.flush()
            db.add(ModelCapability(provider_id="custom", model_id="different-model"))
            await db.commit()
            route = await select_provider(
                db, None, model_override="gpt-unavailable", prefer_cheapest=True
            )
            assert route.litellm_model == "openai/local-fallback"
            assert route.cross_family_fallback is True
            assert route.requested_model == "gpt-unavailable"
            assert route.served_model_native == "local-fallback"
            assert "model" in route.unmet_hints
            assert "cross-family-fallback" in route.capability_header
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scanned_named_provider_can_serve_model_from_other_family():
    from app.models.db import ModelCapability

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add_all(
                [
                    Provider(
                        id="named-scan",
                        name="named",
                        provider_type="groq",
                        default_model="other-model",
                        enabled=True,
                        priority=1,
                    ),
                    Provider(
                        id="native-provider",
                        name="native",
                        provider_type="openai",
                        default_model="gpt-example",
                        enabled=True,
                        priority=2,
                    ),
                ]
            )
            await db.flush()
            db.add(ModelCapability(provider_id="named-scan", model_id="gpt-example"))
            await db.commit()
            route = await select_provider(
                db, None, model_override="gpt-example", pinned_provider_id="named-scan"
            )
            assert route.litellm_model == "groq/gpt-example"
            assert not route.cross_family_fallback
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cheapest_named_provider_preserves_cross_family_substitution():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with session() as db:
            db.add(
                Provider(
                    id="named",
                    name="named",
                    provider_type="openai",
                    default_model="gpt-default",
                    enabled=True,
                )
            )
            await db.commit()
            route = await select_provider(
                db, None, model_override="claude-example", prefer_cheapest=True
            )
            assert route.litellm_model == "openai/gpt-default"
            assert route.cross_family_fallback is True
            assert route.requested_model == "claude-example"
            assert route.served_model_native == "gpt-default"
            assert "cross-family-fallback" in route.capability_header
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "kind",
    [
        "compatible",
        "openai-compatible",
        "custom",
        "vllm",
        "llamacpp",
        "lmstudio",
        "localai",
    ],
)
def test_custom_endpoint_aliases_require_and_use_explicit_base(kind):
    with pytest.raises(RuntimeError, match="base URL"):
        build_litellm_model(fake(kind, "custom-model"))
    provider = fake(kind, "custom-model", "http://localhost:8000/v1")
    assert build_litellm_model(provider) == "openai/custom-model"
    assert build_litellm_kwargs(provider)["api_base"] == "http://localhost:8000/v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["openai-compatible", "custom", "vllm", "llamacpp", "lmstudio", "localai"]
)
async def test_custom_alias_model_scan_does_not_fall_through(monkeypatch, kind):
    import httpx

    from app.providers.scanner import _fetch_model_list

    factory = AsyncMock()
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    assert await _fetch_model_list(fake(kind, "model")) == []
    factory.assert_not_called()


@pytest.mark.parametrize("kind", ["compatible", "vllm", "groq", "fireworks"])
def test_failover_preserves_custom_model_only_when_selection_did_not_substitute(kind):
    from app.routing.router import failover_preserves_model

    provider = fake(kind, "local-model", "http://localhost:8000/v1")
    assert failover_preserves_model(provider, "gpt-example", selected_cross_family=False)
    assert not failover_preserves_model(provider, "gpt-example", selected_cross_family=True)
