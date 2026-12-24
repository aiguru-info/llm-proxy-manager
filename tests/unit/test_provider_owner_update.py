"""A provider edit can change the routing owner only when the administrator requests it."""

import pytest

from app.api import providers
from app.models.db import ApiKey, Provider
from app.routing.router import select_provider


@pytest.mark.parametrize("new_owner", ["first", "second", None])
async def test_omission_keeps_current_provider_owner(isolated_sessions, monkeypatch, new_owner):
    monkeypatch.setattr(providers, "register_provider", lambda *args: None)
    fields = {"name": "fixture", "provider_type": "compatible", "default_model": "sample"}
    async with isolated_sessions() as editor, isolated_sessions() as admin:
        for key in ("first", "second"):
            editor.add(ApiKey(id=key, name=key, key_prefix="test", key_hash=f"fixture-{key}"))
        await editor.flush()
        row = Provider(id="fixture", owned_by_key_id="first", **fields)
        editor.add(row)
        await editor.commit()

        # An older form only edits the timeout. Another administrator can
        # transfer ownership or explicitly share the provider before it saves.
        form = providers.ProviderUpdate(**fields, timeout_sec=90)
        if new_owner != "first":
            change = providers.ProviderUpdate(**fields, owned_by_key_id=new_owner)
            result = await providers.update_provider(row.id, change, admin)
            assert result["owned_by_key_id"] == new_owner
            assert row.owned_by_key_id == "first"
        result = await providers.update_provider(row.id, form, editor)
        assert result["owned_by_key_id"] == new_owner

    async with isolated_sessions() as check:
        saved = await check.get(Provider, "fixture")
        assert saved.timeout_sec == 90
        assert saved.owned_by_key_id == new_owner
        for key in ("first", "second"):
            if new_owner is not None and key != new_owner:
                with pytest.raises(RuntimeError, match="No accessible providers"):
                    await select_provider(check, None, api_key_id=key, dry_run=True)
            else:
                routes = await select_provider(check, None, api_key_id=key, dry_run=True)
                assert [route["provider"].id for route in routes] == [saved.id]
