"""The capability list describes recognized syntax, independent of local inventory."""

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import lmrh, lmrh_v2
from app.config import settings
from app.models.db import LmrhDim
from app.routing.lmrh.types import WEIGHTS
from tests.unit.test_local_batch import gateway as gateway


@pytest.mark.parametrize("override", ["on", "off"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_well_known_advertises_registered_builtin_names_only(
    gateway, monkeypatch, override, enabled
):
    _, db, _ = gateway
    monkeypatch.setattr(settings, "lmrh_v2_node_override", override)
    monkeypatch.setattr(settings, "local_accel_enabled", enabled)
    db.add(
        LmrhDim(
            name="example-extension",
            kind="advisory",
            registered_at=1.0,
            registered_by_node="node-fixture",
        )
    )
    await db.commit()
    info = await lmrh_v2.well_known_config()
    names = info["supported_dims"]
    registry = await lmrh.list_registry(db=db)
    assert names == sorted({item["name"] for item in registry["builtins"]})
    assert {"accelerator", "residency", "modality", "provider-hint", "cache"} <= set(names)
    assert set(WEIGHTS) <= set(names)
    assert not {"vision", "tools", "cost-class", "example-extension"}.intersection(names)
    assert ("/lmrh/quotes" in info["endpoints"].values()) == (override == "on")
    assert "node-fixture" not in json.dumps(info)
    assert set(names) <= await lmrh.known_dim_names(db)


@pytest.mark.parametrize("name", ["accelerator", "residency", "refuse-tolerance"])
async def test_builtin_lookup_and_registration_agree(gateway, name):
    _, db, _ = gateway
    reply = await lmrh.register_dim(
        lmrh.RegisterRequest(name=name, semantics="sample"),
        db=db,
        key_record=SimpleNamespace(id="batch"),
    )
    assert not reply.accepted and reply.canonical_name == name
    assert await db.get(LmrhDim, name) is None
    assert (await lmrh.get_dim(name, db=db))["kind"] == "builtin"
    with pytest.raises(HTTPException) as exc:
        await lmrh.delete_dim(name, db=db)
    assert exc.value.status_code == 400


async def test_older_custom_entry_can_be_retired_without_removing_the_builtin(gateway):
    _, db, _ = gateway
    name = "refuse-tolerance"
    legacy = LmrhDim(name=name, owner_key_id="batch", kind="advisory", registered_at=1.0)
    db.add(legacy)
    await db.commit()
    assert (await lmrh.get_dim(name, db=db))["kind"] == "builtin"
    registry = await lmrh.list_registry(db=db)
    assert not any(row["name"] == name for row in registry["registered"])
    assert await lmrh.delete_dim(name, db=db) == {"deleted": name}
    assert legacy.deleted_at is not None
    assert (await lmrh.get_dim(name, db=db))["kind"] == "builtin"
    with pytest.raises(HTTPException) as exc:
        await lmrh.delete_dim(name, db=db)
    assert exc.value.status_code == 400
