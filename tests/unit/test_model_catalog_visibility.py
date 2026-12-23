"""Model discovery uses the caller's provider scope before merging aliases."""

from datetime import datetime

import pytest

from app.auth.keys import generate_api_key
from app.models.db import ApiKey, ModelCapability, Provider
from tests.unit.test_local_batch import gateway as gateway


@pytest.mark.parametrize("defaults", [False, True])
@pytest.mark.parametrize("kind", ["openai", "compatible", "ollama"])
async def test_owned_model_inventory_is_private_to_its_key(gateway, defaults, kind):
    client, db, _ = gateway
    second, digest = generate_api_key()
    db.add(ApiKey(id="second", name="second", key_hash=digest, key_prefix="fixture"))
    await db.flush()
    private = Provider(
        id="owned",
        name="private-provider",
        provider_type=kind,
        default_model="private-default",
        priority=1,
        owned_by_key_id="second",
    )
    db.add(private)
    await db.flush()
    db.add_all(
        [
            ModelCapability(
                provider_id=private.id,
                model_id="private-capability",
                model_family="private-family",
                model_variant="private-variant",
                aliases=["private-alias"],
            ),
            ModelCapability(provider_id="regular", model_id="shared-capability"),
        ]
    )
    await db.commit()
    params = {"defaults_only": defaults}
    first = client.headers.pop("x-api-key")
    path = "/v1/models"
    assert (await client.get(path, params=params)).status_code == 401
    # Alternate authorization styles on the same URL, including a return to the first key.
    for owned in (False, True, False):
        headers = {"Authorization": "Bearer " + second} if owned else {"X-API-Key": first}
        response = await client.get(path, params=params, headers=headers)
        assert response.status_code == 200
        assert "gpt-4o" in response.text
        assert ("shared-capability" in response.text) == (not defaults)
        assert ("private-provider" in response.text) == owned
        assert ("private-default" in response.text) == owned
        for marker in ("private-capability", "private-family", "private-variant", "private-alias"):
            assert (marker in response.text) == (owned and not defaults)
        assert response.headers["cache-control"] == "private, no-store"
        assert {"authorization", "x-api-key"} <= {
            name.strip().lower() for name in response.headers["vary"].split(",")
        }


async def test_private_alias_cannot_hide_a_shared_model(gateway):
    client, db, _ = gateway
    _, digest = generate_api_key()
    db.add(ApiKey(id="second", name="other", key_hash=digest, key_prefix="fixture"))
    await db.flush()
    private = Provider(
        id="owned",
        name="private-provider",
        provider_type="compatible",
        default_model="private-default",
        owned_by_key_id="second",
        priority=1,
    )
    db.add(private)
    await db.flush()
    db.add_all(
        [
            ModelCapability(
                provider_id=private.id, model_id="private-capability", aliases=["shared-capability"]
            ),
            ModelCapability(provider_id="regular", model_id="shared-capability"),
            ModelCapability(
                provider_id="regular", model_id="retired", deleted_at=datetime(2020, 1, 1)
            ),
        ]
    )
    await db.commit()
    for owner, visible in [("second", False), (None, True), ("batch", True), ("second", False)]:
        private.owned_by_key_id = owner
        await db.commit()
        response = await client.get("/v1/models")
        assert response.status_code == 200
        assert "retired" not in response.text
        entries = {row["id"]: row["owned_by"] for row in response.json()["data"]}
        assert ("private-capability" in entries) == visible
        if not visible:
            assert entries["shared-capability"] == "Regular"
    private.enabled = False
    private.owned_by_key_id = "batch"
    await db.commit()
    assert "private-" not in (await client.get("/v1/models")).text
    private.enabled = True
    private.deleted_at = datetime(2020, 1, 1)
    await db.commit()
    assert "private-" not in (await client.get("/v1/models")).text
