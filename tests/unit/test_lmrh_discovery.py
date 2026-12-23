"""The capability list describes recognized syntax, independent of local inventory."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api import lmrh, lmrh_v2
from app.config import settings
from app.models.database import get_db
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


@pytest.mark.parametrize("examples", [None, ["service-class=regular", "service-class=fast"]])
async def test_custom_registry_has_one_public_shape_without_attribution(gateway, examples):
    _, db, _ = gateway
    active = LmrhDim(
        name="service-class",
        kind="advisory",
        value_type="enum:regular,fast",
        semantics="Select a service class",
        examples=examples,
        registered_at=4.0,
        registered_by_node="private-server",
        owner_key_id="batch",
        owner_app="private-application",
    )
    retired = LmrhDim(
        name="past-class",
        kind="soft",
        semantics="former example",
        registered_at=1.0,
        deleted_at=2.0,
    )
    db.add_all([active, retired])
    await db.commit()

    expected = {
        "name": "service-class",
        "kind": "advisory",
        "value_type": "enum:regular,fast",
        "semantics": "Select a service class",
        "examples": examples or [],
        "registered_at": 4.0,
    }
    registry = await lmrh.list_registry(db=db)
    detail = await lmrh.get_dim(" SERVICE-CLASS ", db=db)
    assert registry["registered"] == [expected]
    assert detail == expected
    public = json.dumps([registry, detail])
    for marker in ("private-server", "private-application", "batch", "former example"):
        assert marker not in public
    with pytest.raises(HTTPException) as exc:
        await lmrh.get_dim("past-class", db=db)
    assert exc.value.status_code == 404
    await db.refresh(active)
    assert active.owner_key_id == "batch"
    assert active.owner_app == "private-application"
    assert active.registered_by_node == "private-server"


async def test_proposal_fields_stay_in_private_admin_response(gateway, caplog):
    caller, db, _ = gateway
    app = FastAPI()
    app.include_router(lmrh.router)
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy.invalid"
    ) as client:
        proposal = {
            "name": "private-proposal",
            "owner_app": "private-author",
            "rationale": "private-rationale",
        }
        submission = await client.post("/lmrh/propose", json=proposal, headers=caller.headers)
        assert submission.status_code == 200
        assert submission.headers["cache-control"] == "private, no-store"
        pid = submission.json()["id"]
        app.dependency_overrides[lmrh.require_admin] = lambda: SimpleNamespace(role="admin")
        queue = await client.get("/lmrh/proposals")
        assert queue.headers["cache-control"] == "private, no-store"
        assert all(queue.json()[0][field] == value for field, value in proposal.items())
        directory = await client.get("/lmrh/registry")
        assert all(value not in directory.text for value in proposal.values())
        removed = await client.delete(f"/lmrh/proposals/{pid}")
        assert removed.status_code == 200
        assert removed.headers["cache-control"] == "private, no-store"
    events = [r.getMessage() for r in caplog.records if r.name == lmrh.__name__]
    assert events == ["lmrh.proposal_queued", "lmrh.proposal_deleted"]
