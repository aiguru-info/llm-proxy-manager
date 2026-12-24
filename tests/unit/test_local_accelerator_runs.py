import asyncio
import hashlib
import time
import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from app.api import completions, messages, responses, runs
from app.config import AcceleratorModelMemory, settings
from app.models.database import AsyncSessionLocal, init_db
from app.models.db import ApiKey, Provider, Run, RunEvent, RunMessage
from app.resources import admission
from app.resources.errors import ResourceUnavailable
from app.resources.hysteresis import SwapPolicy
from app.resources.probe import GpuSnapshot, HostSnapshot, OllamaResident
from app.runs import local_accelerator as local


@pytest.fixture
async def run_database(tmp_path, monkeypatch):
    """Keep the API, admission checks and background workers on the same private file."""
    from app.models import database

    url = f"sqlite+aiosqlite:///{(tmp_path / 'runs.db').as_posix()}"
    engine = create_async_engine(url)
    try:
        monkeypatch.setattr(settings, "database_url", url)
        monkeypatch.setattr(database, "engine", engine)
        # Imported aliases all refer to this factory. Restore its binding on teardown.
        monkeypatch.setitem(AsyncSessionLocal.kw, "bind", engine)
        await init_db()
        yield
    finally:
        await engine.dispose()


@pytest.fixture
async def client(monkeypatch, run_database):
    monkeypatch.setattr(local, "_tasks", {})
    monkeypatch.delenv("OLLAMA_API_BASE", raising=False)
    token = "fixture-" + uuid.uuid4().hex
    kid = uuid.uuid4().hex
    async with AsyncSessionLocal() as db:
        key = ApiKey(
            id=kid,
            name="fixture",
            key_hash=hashlib.sha256(token.encode()).hexdigest(),
            key_prefix="fixture",
            key_type="standard",
        )
        provider = Provider(
            id=uuid.uuid4().hex,
            name="fixture",
            provider_type="ollama",
            default_model="fixture",
            base_url=None,
            enabled=True,
            owned_by_key_id=kid,
        )
        db.add_all([key, provider])
        await db.commit()
    for option in (
        "local_accel_enabled",
        "local_accel_admission_enabled",
        "local_accel_async_enabled",
        "local_accel_manage_residency",
    ):
        monkeypatch.setattr(settings, option, True)
    monkeypatch.setattr(
        settings,
        "local_accel_model_memory",
        {"fixture": AcceleratorModelMemory(ram_mb=100, vram_mb=100, cold_load_ms=75000)},
    )
    monkeypatch.setattr(settings, "local_accel_queue_max", 1)
    snap = HostSnapshot(
        enabled=True,
        ts=0,
        ollama_ok=True,
        ram_available_mb=16000,
        gpus=[GpuSnapshot("local-gpu-0", "fixture", vram_free_mb=10000)],
    )
    monkeypatch.setattr(admission, "collect_snapshot", AsyncMock(return_value=snap))

    app = FastAPI()
    app.add_middleware(admission.AcceleratorRequestScope)
    app.include_router(completions.router)
    app.include_router(runs.router)
    app.include_router(messages.router)
    app.include_router(responses.router)

    @app.exception_handler(ResourceUnavailable)
    async def refuse(_, exc):
        admission.record_refusal(exc)
        return exc.to_response()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer " + token},
    ) as client:
        yield client, kid, provider
    for task in tuple(local._tasks.values()):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def request(client, idem, **headers):
    return client.post(
        "/v1/chat/completions",
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "private fixture text"}],
        },
        headers={"X-LLMP-Async": "allow", "Idempotency-Key": idem, **headers},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["dwell", "budget"])
async def test_known_switch_delay_refuses_before_queue(client, monkeypatch, limit):
    client, kid, _ = client
    policy = SwapPolicy()
    monkeypatch.setattr(admission, "swap_policy", policy)
    monkeypatch.setattr(settings, "local_accel_hysteresis_enabled", True)
    monkeypatch.setattr(settings, "local_accel_dwell_sec", 90)
    monkeypatch.setattr(settings, "local_accel_max_swaps_per_hour", 1)
    admission.collect_snapshot.return_value.ollama_models = [OllamaResident("light")]
    prepare = AsyncMock()
    monkeypatch.setattr(local, "_prepare_model", prepare)
    headers = {}
    if limit == "budget":
        policy.observe("fixture", time.monotonic() - 100)
        policy.observe("light", time.monotonic())
        headers["LLM-Hint"] = "residency=cold-ok, effort=high;require"
    response = await request(client, "delayed", **headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "thrash_guard"
    retry = int(response.headers["Retry-After"])
    if limit == "dwell":
        assert 0 < retry <= 90
    else:
        assert 3500 < retry <= 3600
    assert "location" not in response.headers
    assert admission.local_requests_in_flight() == 0
    prepare.assert_not_awaited()
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(Run.id).where(Run.api_key_id == kid)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("counting", [False, True])
async def test_defer_then_poll_replay_bounded_and_no_peer(client, monkeypatch, counting):
    from collections import Counter

    from app.observability import local_admission

    monkeypatch.setattr(settings, "local_accel_admission_metrics_enabled", counting)
    monkeypatch.setattr(local_admission, "_counts", Counter())
    client, kid, provider = client
    loaded = asyncio.Event()
    started = asyncio.Event()

    async def prepare(pin):
        started.set()
        await loaded.wait()

    auth = AsyncMock(wraps=local.authorize)
    infer = AsyncMock(return_value=("fixture answer", 3, 2))
    monkeypatch.setattr(local, "_prepare_model", prepare)
    monkeypatch.setattr(local, "authorize", auth)
    monkeypatch.setattr(local, "infer", infer)
    response = await request(client, "first", **{"X-Forwarded-Prefix": "/llm-proxy"})
    assert response.status_code == 202, response.text
    rid = response.json()["run_id"]
    assert response.json()["poll"] == "/llm-proxy/v1/runs/" + rid + "/events"
    await asyncio.wait_for(started.wait(), 2)
    assert (await request(client, "first")).json()["run_id"] == rid
    full = await request(client, "second")
    assert full.status_code == 429 and full.json()["llmp"]["queue_depth"] == 1
    events = await client.get(f"/v1/runs/{rid}/events")
    assert events.json()["events"][0]["kind"] == "model_loading"
    assert (await client.post(f"/v1/runs/{rid}/adopt")).status_code == 409
    task = local._tasks[rid]
    loaded.set()
    await asyncio.wait_for(task, 2)
    state = (await client.get(f"/v1/runs/{rid}")).json()
    assert (state["status"], state["result"], state["model_calls"]) == (
        "completed",
        "fixture answer",
        1,
    )
    assert (await request(client, "first")).json()["run_id"] == rid
    assert infer.await_count == 1 and auth.await_count == 2
    expected = {("queued", "wait"): 1, ("reject", "queue_full"): 1} if counting else {}
    assert local_admission._counts == expected
    async with AsyncSessionLocal() as db:
        assert (await db.get(ApiKey, kid)).total_tokens == 5
        assert not (await db.scalars(select(RunMessage).where(RunMessage.run_id == rid))).all()
        result = await db.get(Run, rid)
        sender = AsyncMock()
        monkeypatch.setattr("app.runs.replication._push_terminal", sender)
        monkeypatch.setattr(settings, "cluster_enabled", True)
        from app.runs.replication import replicate

        await replicate(result, terminal=True)
        sender.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_deadline_and_restart_never_dispatch(client, monkeypatch):
    client, kid, _ = client
    started = asyncio.Event()

    async def prepare(_):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(local, "authorize", AsyncMock())
    monkeypatch.setattr(local, "_prepare_model", prepare)
    infer = AsyncMock()
    monkeypatch.setattr(local, "infer", infer)
    rid = (await request(client, "cancel")).json()["run_id"]
    await started.wait()
    assert (await client.post(f"/v1/runs/{rid}/cancel")).json()["status"] == "cancelled"
    await asyncio.sleep(0)
    rid = (await request(client, "timeout", **{"X-LLMP-Timeout-Sec": "0.1"})).json()["run_id"]
    await asyncio.wait_for(local._tasks[rid], 2)
    state = (await client.get(f"/v1/runs/{rid}")).json()
    assert (state["status"], state["error"]["kind"]) == ("expired", "queue_timeout")
    async with AsyncSessionLocal() as db:
        run = Run(
            id="run_" + uuid.uuid4().hex,
            api_key_id=kid,
            owner_node_id=settings.cluster_node_id or "local",
            status="queued",
            current_step=local.LOCAL_STEP,
            deadline_ts=time.time() + 30,
            max_turns=1,
            created_at=time.time(),
            updated_at=time.time(),
            model_calls=1,
        )
        db.add(run)
        await db.commit()
        from app.runs.worker import _drive, recover_orphans

        await _drive(run.id)
        await recover_orphans()
        await db.refresh(run)
        assert (run.status, run.error_kind, run.model_calls) == ("expired", "worker_restarted", 1)
        assert (await db.scalars(select(RunEvent.kind).where(RunEvent.run_id == run.id))).all() == [
            "expired"
        ]
    infer.assert_not_called()


@pytest.mark.asyncio
async def test_key_revoked_after_load_no_model_call(client, monkeypatch):
    client, kid, _ = client

    async def revoke(_):
        async with AsyncSessionLocal() as db:
            key = await db.get(ApiKey, kid)
            key.enabled = False
            await db.commit()

    infer = AsyncMock()
    monkeypatch.setattr(local, "_prepare_model", revoke)
    monkeypatch.setattr(local, "infer", infer)
    resp = await request(client, "revoked")
    assert resp.status_code == 202, resp.text
    rid = resp.json()["run_id"]
    await asyncio.wait_for(local._tasks[rid], 2)
    async with AsyncSessionLocal() as db:
        run = await db.get(Run, rid)
        assert (run.status, run.error_kind, run.model_calls) == (
            "failed",
            "local_dispatch_denied",
            0,
        )
    assert (await client.get(f"/v1/runs/{rid}")).status_code == 401
    infer.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/responses", {"model": "fixture", "input": "hello"}),
        (
            "/v1/messages",
            {
                "model": "fixture",
                "max_tokens": 20,
                "messages": [{"role": "user", "content": "hello"}],
            },
        ),
    ],
)
async def test_other_input_formats_return_poll_contract(client, path, body, monkeypatch):
    client, _, _ = client
    auth = client.headers["authorization"].split(" ", 1)[1]
    # Run real injection with an empty registry. Messages adds tools=[] in this case.
    monkeypatch.setattr("app.proxy_tools.get_registry_async", AsyncMock(return_value=[]))
    monkeypatch.setattr(local, "_prepare_model", AsyncMock())
    monkeypatch.setattr(local, "infer", AsyncMock(return_value=("ok", 1, 1)))
    result = await client.post(
        path, json=body, headers={"x-api-key": auth, "X-LLMP-Async": "allow"}
    )
    assert result.status_code == 202, result.text
    rid = result.json()["run_id"]
    await asyncio.wait_for(local._tasks[rid], 2)
    assert (await client.get(result.json()["result"])).json()["result"] == "ok"
    assert result.headers["x-llmp-accelerator"] == "local"


@pytest.mark.asyncio
async def test_tool_request_cannot_silently_queue_as_plain_text(client, monkeypatch):
    client, _, _ = client
    monkeypatch.setattr("app.proxy_tools.get_registry_async", AsyncMock(return_value=[]))
    enqueue = AsyncMock()
    monkeypatch.setattr("app.api._accelerator_queue.enqueue", enqueue)
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "fixture",
            "messages": [{"role": "user", "content": "fixture"}],
            "tools": [{"type": "function", "function": {"name": "lookup"}}],
        },
        headers={"X-LLMP-Async": "allow"},
    )
    assert response.status_code == 503
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_creation_cannot_restart_the_queue_deadline(client, monkeypatch):
    from app.runs import worker

    client, _, _ = client
    stage = worker._stage_event

    async def slow_insert(db, run_id, kind, payload):
        if kind == "model_loading":
            await asyncio.sleep(0.2)
        return await stage(db, run_id, kind, payload)

    prepare = AsyncMock()
    infer = AsyncMock(return_value=("late", 1, 1))
    monkeypatch.setattr(worker, "_stage_event", slow_insert)
    monkeypatch.setattr(local, "authorize", AsyncMock())
    monkeypatch.setattr(local, "_prepare_model", prepare)
    monkeypatch.setattr(local, "infer", infer)
    response = await request(client, "delayed-insert", **{"X-LLMP-Timeout-Sec": "0.1"})
    assert response.status_code == 202
    rid = response.json()["run_id"]
    if task := local._tasks.get(rid):
        await asyncio.wait_for(task, 2)
    state = (await client.get(response.json()["result"])).json()
    assert state["status"] == "expired"
    assert (state["error"]["kind"], state["model_calls"]) == ("queue_timeout", 0)
    assert (await request(client, "delayed-insert")).json()["run_id"] == rid
    assert local.waiting_room.depth == 0
    prepare.assert_not_awaited()
    infer.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_after_dispatch_reservation_records_no_inference(client, monkeypatch):
    from contextlib import asynccontextmanager

    client, _, _ = client
    reserved = asyncio.Event()

    @asynccontextmanager
    async def session():
        async with AsyncSessionLocal() as db:
            commit = db.commit

            async def delayed_ack():
                await commit()
                if not reserved.is_set():
                    reserved.set()
                    await asyncio.Future()

            db.commit = delayed_ack
            yield db

    infer = AsyncMock()
    monkeypatch.setattr(local, "AsyncSessionLocal", session)
    monkeypatch.setattr(local, "authorize", AsyncMock())
    monkeypatch.setattr(local, "_prepare_model", AsyncMock())
    monkeypatch.setattr(local, "infer", infer)
    response = await request(client, "late-ack", **{"X-LLMP-Timeout-Sec": "0.5"})
    rid = response.json()["run_id"]
    await asyncio.wait_for(reserved.wait(), 2)
    if task := local._tasks.get(rid):
        await asyncio.wait_for(task, 2)
    state = (await client.get(response.json()["result"])).json()
    assert (state["status"], state["error"]["kind"]) == ("expired", "queue_timeout")
    assert state["model_calls"] == 0
    assert local.waiting_room.depth == 0
    infer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [True, False])
async def test_queued_affinity_starts_only_after_an_answer(client, monkeypatch, completed):
    client, kid, _ = client
    policy = SwapPolicy()
    monkeypatch.setattr(admission, "swap_policy", policy)
    monkeypatch.setattr(settings, "local_accel_hysteresis_enabled", True)
    monkeypatch.setattr(settings, "local_accel_dwell_sec", 0)
    monkeypatch.setattr(settings, "local_accel_cooldown_sec", 0)
    monkeypatch.setattr(settings, "local_accel_sticky_ttl_sec", 600)
    admitted = asyncio.Event()
    release = asyncio.Event()

    async def prepare(pin):
        admitted.set()
        await release.wait()
        admission.collect_snapshot.return_value.ollama_models = [OllamaResident(pin.model)]

    infer = AsyncMock(return_value=("synthetic", 1, 2))
    if not completed:
        infer.side_effect = RuntimeError("synthetic dispatch error")
    monkeypatch.setattr(local, "_prepare_model", prepare)
    monkeypatch.setattr(local, "infer", infer)
    response = await request(client, "cold-first")
    assert response.status_code == 202
    rid = response.json()["run_id"]
    await asyncio.wait_for(admitted.wait(), 3)
    task = local._tasks[rid]
    assert not policy.affinities
    release.set()
    await asyncio.wait_for(task, 3)
    state = (await client.get(f"/v1/runs/{rid}")).json()
    assert state["status"] == ("completed" if completed else "failed")
    now = time.monotonic()
    policy.observe("fixture", now)
    delay = policy.delay("other", (kid, b""), now)
    assert delay in ({599, 600} if completed else {0})
    assert policy.delay("other", ("different", b""), now) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["accept", "replay", "result", "poll", "stream", "redirect"])
async def test_run_responses_are_private(client, monkeypatch, view):
    client, _, _ = client
    monkeypatch.setattr(local, "_prepare_model", AsyncMock())
    monkeypatch.setattr(local, "infer", AsyncMock(return_value=("fixture answer", 1, 1)))
    first = await request(client, "private")
    assert first.status_code == 202
    receipt = first.json()
    rid = receipt["run_id"]
    await asyncio.wait_for(local._tasks[rid], 2)
    if view == "accept":
        response = first
    elif view == "replay":
        response = await request(client, "private")
        assert response.status_code == 202 and response.json() == receipt
    elif view == "result":
        response = await client.get(receipt["result"])
        assert response.json()["result"] == "fixture answer"
    elif view == "redirect":
        async with AsyncSessionLocal() as db:
            run = await db.get(Run, rid)
            run.owner_node_id = "other"
            await db.commit()
        monkeypatch.setattr(runs, "_peer_url", lambda _: "https://peer.invalid")
        response = await client.get(receipt["poll"])
        assert response.status_code == 307
        assert response.headers["location"] == "https://peer.invalid" + receipt["poll"]
    else:
        accept = "text/event-stream" if view == "stream" else "application/json"
        response = await client.get(receipt["poll"], headers={"accept": accept})
        assert response.status_code == 200
        if view == "stream":
            assert response.headers["x-accel-buffering"] == "no"
            assert "event:" in response.text
        else:
            assert response.json()["events"]
    if view in {"accept", "replay"}:
        assert response.headers["x-llmp-accelerator"] == "local"
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [True, False])
async def test_run_missing_and_denied_are_private(client, auth):
    client, _, _ = client
    if not auth:
        del client.headers["authorization"]
    response = await client.get("/v1/runs/missing")
    assert response.status_code == (404 if auth else 401)
    assert response.headers.get("cache-control") == "private, no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["replay", "live"])
@pytest.mark.parametrize("change", ["disable", "retire", "replace", "deny-path", "move", "allow"])
async def test_run_event_access(client, monkeypatch, source, change):
    from contextlib import asynccontextmanager
    from datetime import datetime

    from fastapi import Request

    from app.auth.keys import ApiKeyRecord, generate_api_key
    from app.models import database
    from app.runs import event_bus

    client, kid, _ = client
    rid = "run_" + uuid.uuid4().hex[:16]
    path = f"/v1/runs/{rid}/events"
    now = time.time()
    async with AsyncSessionLocal() as session:
        session.add(
            Run(
                id=rid,
                api_key_id=kid,
                owner_node_id=settings.cluster_node_id or "local",
                status="completed" if source == "replay" else "running",
                deadline_ts=now + 60,
                max_turns=1,
                created_at=now,
                updated_at=now,
            )
        )
        await session.flush()
        for seq in (1, 2):
            if seq == 1 or source == "replay":
                session.add(RunEvent(run_id=rid, seq=seq, kind="sample", payload={}, ts=now))
        await session.commit()

    active = 0

    @asynccontextmanager
    async def tracked():
        nonlocal active
        async with AsyncSessionLocal() as session:
            active += 1
            try:
                yield session
            finally:
                active -= 1

    closed = False

    async def broker(*args, **kwargs):
        nonlocal closed
        assert kwargs["last_event_id"] == 1
        try:
            yield event_bus.Event(seq=2, kind="sample", payload={}, ts=now)
        finally:
            closed = True

    monkeypatch.setattr(database, "AsyncSessionLocal", tracked)
    monkeypatch.setattr(event_bus, "stream_events", broker)
    auth = client.headers["authorization"]
    headers = [(b"authorization", auth.encode())]
    if source == "live":
        headers = [(b"x-api-key", auth.split()[1].encode())]
    req = Request({"type": "http", "path": path, "headers": headers})
    req.is_disconnected = AsyncMock(return_value=False)
    key = ApiKeyRecord(id=kid, name="fixture", key_type="standard")
    response = await runs.get_events(
        rid, req, last_event_id="0", accept="text/event-stream", key_record=key
    )
    events = response.body_iterator
    try:
        assert b"id: 1" in await anext(events)
        held_while_sending = active
        async with AsyncSessionLocal() as session:
            record = await session.get(ApiKey, kid)
            count = record.total_requests
            if change == "disable":
                record.enabled = False
            elif change == "retire":
                record.deleted_at = datetime(2020, 1, 1)
            elif change == "replace":
                _, record.key_hash = generate_api_key()
            elif change == "move":
                row = await session.get(Run, rid)
                row.api_key_id = uuid.uuid4().hex
            elif change == "deny-path":
                record.allowed_paths = ["/v1/models"]
            else:
                record.allowed_paths = [path]
            await session.commit()
        if change == "allow":
            assert b"id: 2" in await anext(events)
            assert active == 0
        with pytest.raises(StopAsyncIteration):
            await anext(events)
        assert held_while_sending == 0
        assert closed == (source == "live")
        async with AsyncSessionLocal() as session:
            assert (await session.get(ApiKey, kid)).total_requests == count
    finally:
        await events.aclose()


@pytest.mark.asyncio
async def test_event_resume_across_pages(client, monkeypatch):
    client, _, _ = client
    monkeypatch.setattr(local, "_prepare_model", AsyncMock())
    monkeypatch.setattr(local, "infer", AsyncMock(return_value=("ok", 1, 1)))
    receipt = (await request(client, "resume")).json()
    await asyncio.wait_for(local._tasks[receipt["run_id"]], 2)
    events = (await client.get(receipt["poll"])).json()["events"]
    assert len(events) >= 2
    monkeypatch.setattr(runs, "_RING_BUFFER_SIZE", 1)
    response = await client.get(
        receipt["poll"],
        headers={"accept": "text/event-stream", "last-event-id": str(events[0]["seq"])},
    )
    ids = [int(line[4:]) for line in response.text.splitlines() if line.startswith("id: ")]
    assert ids == [ev["seq"] for ev in events[1:]]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions", "/v1/responses"])
@pytest.mark.parametrize("reason", ["different_model", "provider_credentials"])
async def test_unsupported_queue_provider_preserves_backpressure(client, monkeypatch, path, reason):
    client, kid, provider = client
    auth = client.headers["authorization"].split(" ", 1)[1]
    monkeypatch.setattr("app.proxy_tools.get_registry_async", AsyncMock(return_value=[]))
    enqueue = AsyncMock(return_value="unexpected")
    monkeypatch.setattr("app.api._accelerator_queue.enqueue", enqueue)
    async with AsyncSessionLocal() as db:
        row = await db.get(Provider, provider.id)
        if reason == "different_model":
            row.default_model = "other"
        else:
            row.api_key = uuid.uuid4().hex
        await db.commit()
    body = {
        "model": "fixture",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 20,
    }
    if path == "/v1/responses":
        body = {"model": "fixture", "input": "hello", "max_output_tokens": 20}
    response = await client.post(
        path, json=body, headers={"x-api-key": auth, "X-LLMP-Async": "allow"}
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "model_loading"
    assert response.headers["retry-after"] == "75"
    assert "location" not in response.headers
    enqueue.assert_not_awaited()
    assert admission.local_requests_in_flight() == 0
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(Run.id).where(Run.api_key_id == kid)) is None


@pytest.mark.asyncio
async def test_queued_model_may_use_implicit_latest_tag(client, monkeypatch):
    client, _, provider = client
    async with AsyncSessionLocal() as db:
        row = await db.get(Provider, provider.id)
        row.default_model = "fixture:latest"
        await db.commit()
    monkeypatch.setattr(local, "_prepare_model", AsyncMock())
    monkeypatch.setattr(local, "infer", AsyncMock(return_value=("ok", 1, 1)))
    response = await request(client, "same-tag")
    assert response.status_code == 202
    await asyncio.wait_for(local._tasks[response.json()["run_id"]], 2)
    assert (await client.get(response.json()["result"])).json()["result"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "alias_tag",
        "changed",
        "unrelated_owner",
        "shared",
        "other_endpoint",
        "other_type",
        "disabled",
        "credentialed",
        "credentialed_winner",
        "different_default",
        "other_port",
        "not_opted_in",
    ],
)
async def test_local_queue_matching_default(client, monkeypatch, case):
    client, kid, provider = client
    async with AsyncSessionLocal() as db:
        winner = await db.get(Provider, provider.id)
        winner.priority = 1
        winner.default_model = "other"
        if case == "credentialed_winner":
            winner.api_key = uuid.uuid4().hex
        alternate = Provider(
            id=uuid.uuid4().hex,
            name="second-local",
            provider_type="ollama",
            default_model="fixture",
            base_url=settings.local_accel_ollama_url + "/",
            enabled=True,
            priority=20,
            owned_by_key_id=kid,
        )
        if case == "alias_tag":
            alternate.default_model = "fixture:latest"
        if case == "other_endpoint":
            alternate.base_url = "http://192.0.2.123:11434"
        if case == "other_port":
            alternate.base_url = "http://127.0.0.1:11435"
        if case == "other_type":
            alternate.provider_type = "openai"
        if case == "disabled":
            alternate.enabled = False
        if case == "credentialed":
            alternate.api_key = uuid.uuid4().hex
        if case == "different_default":
            alternate.default_model = "different"
        if case == "unrelated_owner":
            alternate.owned_by_key_id = uuid.uuid4().hex
        if case == "shared":
            alternate.owned_by_key_id = None
        db.add(alternate)
        await db.commit()

    async def prepare(pin):
        assert pin.provider_id == alternate.id
        if case == "changed":
            async with AsyncSessionLocal() as db:
                row = await db.get(Provider, alternate.id)
                row.default_model = "replaced"
                await db.commit()

    pre = AsyncMock(side_effect=prepare)
    infer = AsyncMock(return_value=("ok", 1, 1))
    monkeypatch.setattr(local, "_prepare_model", pre)
    monkeypatch.setattr(local, "infer", infer)
    if case == "not_opted_in":
        response = await request(
            client, "ranking", **{"X-LLMP-Async": "deny", "llm-hint": "residency=warm;require"}
        )
    else:
        response = await request(client, "ranking")
    if case not in {"matching", "alias_tag", "changed"}:
        assert response.status_code == 503
        assert "location" not in response.headers
        pre.assert_not_awaited()
        infer.assert_not_awaited()
        return
    assert response.status_code == 202
    await asyncio.wait_for(local._tasks[response.json()["run_id"]], 2)
    status = (await client.get(response.json()["result"])).json()
    pre.assert_awaited_once()
    if case == "changed":
        assert status["status"] == "failed" and status["model_calls"] == 0
        infer.assert_not_awaited()
    else:
        assert status["result"] == "ok" and status["model_calls"] == 1
        infer.assert_awaited_once()
        assert infer.await_args.args[0].provider_id == alternate.id
