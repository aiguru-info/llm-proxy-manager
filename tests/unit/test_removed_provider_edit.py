"""The administrator form and router must agree after a provider is removed."""

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api import providers
from app.models.db import Provider


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["detail", "save", "delete"])
async def test_removed_provider_is_absent_even_with_an_open_form(isolated_sessions, action):
    async with isolated_sessions() as editor, isolated_sessions() as remover:
        item = Provider(id="former", name="first", provider_type="compatible", enabled=True)
        editor.add(item)
        await editor.commit()
        assert (await providers.get_provider(item.id, editor))["name"] == "first"
        await editor.commit()

        await providers.delete_provider(item.id, remover)
        removed = await remover.get(Provider, item.id)
        before = (removed.deleted_at, removed.last_user_edit_at)
        assert before[0] is not None
        with pytest.raises(HTTPException) as exc:
            if action == "save":
                body = providers.ProviderUpdate(
                    name="late", provider_type="compatible", enabled=True
                )
                await providers.update_provider(item.id, body, editor)
            elif action == "delete":
                await providers.delete_provider(item.id, editor)
            else:
                await providers.get_provider(item.id, editor)
        assert exc.value.status_code == 404
        await editor.rollback()

    async with isolated_sessions() as check:
        saved = (await check.execute(select(Provider))).scalar_one()
        assert saved.name == "first"
        assert not saved.enabled
        assert (saved.deleted_at, saved.last_user_edit_at) == before
