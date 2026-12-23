"""A Run must still have an owner and permission when background work resumes."""

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from app.auth.keys import generate_api_key
from app.config import settings
from app.models.database import AsyncSessionLocal, init_db
from app.models.db import ApiKey, Run, RunEvent, RunMessage
from app.routing import retry
from app.runs import compaction, worker
from app.runs.ids import new_run_id

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def job(monkeypatch):
    await init_db()
    key_id = str(uuid4())
    node = str(uuid4())
    monkeypatch.setattr(settings, "cluster_node_id", node)
    monkeypatch.setattr("app.runs.replication.replicate", AsyncMock())
    monkeypatch.setattr(
        "app.monitoring.llm_emergency_stop.is_llm_stopped_session_less",
        AsyncMock(return_value=False),
    )
    rid = new_run_id()
    now = time.time()
    raw, digest = generate_api_key()
    async with AsyncSessionLocal() as db:
        db.add(ApiKey(id=key_id, name="worker", key_hash=digest, key_prefix=raw[:8]))
        db.add(
            Run(
                id=rid,
                api_key_id=key_id,
                owner_node_id=node,
                status="running",
                deadline_ts=now + 60,
                max_turns=3,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            RunMessage(run_id=rid, seq=1, role="user", content="fixture", tokens=1, created_at=now)
        )
        await db.commit()

    provider = SimpleNamespace(
        id="fixture",
        name="fixture",
        provider_type="openai",
        timeout_sec=5,
        api_key=None,
        base_url=None,
    )
    route = SimpleNamespace(provider=provider, litellm_model="openai/fixture", litellm_kwargs={})
    monkeypatch.setattr(worker, "select_provider", AsyncMock(return_value=route))
    msg = SimpleNamespace(content="done", tool_calls=[])
    answer = SimpleNamespace(choices=[SimpleNamespace(message=msg)])
    call = AsyncMock(return_value=answer)
    monkeypatch.setattr(retry.litellm, "acompletion", call)
    try:
        yield SimpleNamespace(rid=rid, key=key_id, call=call, answer=answer)
    finally:
        async with AsyncSessionLocal() as db:
            for model in (RunEvent, RunMessage):
                await db.execute(delete(model).where(model.run_id == rid))
            await db.execute(delete(Run).where(Run.id == rid))
            await db.execute(delete(ApiKey).where(ApiKey.id == key_id))
            await db.commit()


async def change(query):
    async with AsyncSessionLocal() as db:
        await db.execute(query)
        await db.commit()


async def status(job):
    async with AsyncSessionLocal() as db:
        return (await db.get(Run, job.rid)).status


async def revoke(job):
    await change(update(ApiKey).where(ApiKey.id == job.key).values(enabled=False))


@pytest.mark.parametrize("reason", ["disabled", "missing", "retired", "path", "invalid"])
async def test_recovery_checks_current_permission_before_any_work(job, monkeypatch, reason):
    if reason == "missing":
        await change(delete(ApiKey).where(ApiKey.id == job.key))
    else:
        changes = {
            "disabled": {"enabled": False},
            "retired": {"deleted_at": datetime.now(UTC)},
            "path": {"allowed_paths": ["/v1/models"]},
            "invalid": {"allowed_paths": "/v1/runs"},
        }
        await change(update(ApiKey).where(ApiKey.id == job.key).values(**changes[reason]))
    summary = AsyncMock(return_value=None)
    monkeypatch.setattr(compaction, "maybe_compact", summary)
    assert await worker.recover_orphans() == 1
    await asyncio.wait_for(worker._TASKS[job.rid], 5)
    assert await status(job) == "cancelled"
    summary.assert_not_awaited()
    job.call.assert_not_awaited()
    assert await worker.recover_orphans() == 0
    async with AsyncSessionLocal() as db:
        events = (await db.scalars(select(RunEvent.kind).where(RunEvent.run_id == job.rid))).all()
        assert events == ["run_recovered", "cancelled"]


async def test_authorized_worker_uses_same_key_without_charging_a_request(job):
    await change(update(ApiKey).where(ApiKey.id == job.key).values(allowed_paths=["/v1/runs"]))
    await worker._drive(job.rid)
    assert await status(job) == "completed"
    assert "before_attempt" not in job.call.await_args.kwargs
    job.call.assert_awaited_once()
    async with AsyncSessionLocal() as db:
        assert (await db.get(ApiKey, job.key)).total_requests == 0


@pytest.mark.parametrize("changed", ["disabled", "cancelled", "transferred"])
async def test_waiting_does_not_preserve_permission(job, monkeypatch, changed):
    async def after_wait(run):
        target = update(Run).where(Run.id == run.id)
        if changed == "disabled":
            await revoke(job)
        elif changed == "transferred":
            await change(target.values(owner_node_id="other"))
        else:
            await change(target.values(status="cancelled"))

    monkeypatch.setattr(worker, "_wait_for_rate_limit_slot", after_wait)
    await asyncio.wait_for(worker._drive(job.rid), 5)
    job.call.assert_not_awaited()
    assert await status(job) == ("running" if changed == "transferred" else "cancelled")


async def test_revoke_while_choosing_summary_model_prevents_both_calls(job, monkeypatch):
    async def choose(*args):
        await revoke(job)
        return "openai/fixture", None

    monkeypatch.setattr(compaction, "should_compact", lambda *args: True)
    monkeypatch.setattr(compaction, "_split_for_compaction", lambda messages: ([], messages, []))
    monkeypatch.setattr(compaction, "_pick_compaction_model", choose)
    await worker._drive(job.rid)
    job.call.assert_not_awaited()
    assert await status(job) == "cancelled"


async def test_revocation_before_rate_limit_retry_stops_provider_and_fallback(job, monkeypatch):
    async def first_attempt(**kwargs):
        await revoke(job)
        raise retry.RateLimitError(message="busy", model="fixture", llm_provider="openai")

    monkeypatch.setattr(retry, "_backoff", lambda *_: 0)
    job.call.side_effect = first_attempt
    await worker._drive(job.rid)
    job.call.assert_awaited_once()
    assert await status(job) == "cancelled"


async def test_late_answer_does_not_reopen_cancelled_run(job):
    async def answer(**kwargs):
        await change(update(Run).where(Run.id == job.rid).values(status="cancelled"))
        return job.answer

    job.call.side_effect = answer
    await worker._drive(job.rid)
    assert await status(job) == "cancelled"
    async with AsyncSessionLocal() as db:
        assistant = select(RunMessage).where(
            RunMessage.run_id == job.rid, RunMessage.role == "assistant"
        )
        assert not (await db.scalars(assistant)).all()


async def test_cancelled_job_stays_cancelled_after_late_provider_failure(job):
    async def fail(**kwargs):
        await change(update(Run).where(Run.id == job.rid).values(status="cancelled"))
        raise TimeoutError

    job.call.side_effect = fail
    await worker._drive(job.rid)
    job.call.assert_awaited_once()
    assert await status(job) == "cancelled"


async def test_disabled_key_does_not_leave_a_worker_waiting_for_tools(job):
    await change(update(Run).where(Run.id == job.rid).values(status="requires_tool"))
    await revoke(job)
    await asyncio.wait_for(worker._drive(job.rid), 2)
    assert await status(job) == "cancelled"
    job.call.assert_not_awaited()


async def test_revocation_on_failover_prevents_the_next_provider(job, monkeypatch):
    async def first(**kwargs):
        await revoke(job)
        raise TimeoutError

    route = worker.select_provider.return_value
    other = SimpleNamespace(**vars(route))
    other.provider = SimpleNamespace(**{**vars(route.provider), "id": "other"})
    monkeypatch.setattr(worker, "select_provider", AsyncMock(side_effect=[route, route, other]))
    job.call.side_effect = first
    await worker._drive(job.rid)
    job.call.assert_awaited_once()
    assert await status(job) == "cancelled"


@pytest.mark.parametrize(
    "case, expected, resumed",
    [
        ("fresh", "completed", 1),
        ("expired", "expired", 1),
        ("disabled", "cancelled", 1),
        ("other-node", "queued", 0),
        ("local", "expired", 0),
        ("finished", "completed", 0),
    ],
)
async def test_recovery_handles_committed_queue_once(job, case, expected, resumed):
    from app.runs.local_accelerator import LOCAL_STEP

    changes = {"status": "queued"}
    if case == "expired":
        changes["deadline_ts"] = time.time() - 5
    elif case == "disabled":
        await revoke(job)
    elif case == "other-node":
        changes["owner_node_id"] = "other"
    elif case == "local":
        changes["current_step"] = LOCAL_STEP
    elif case == "finished":
        changes["status"] = "completed"
    await change(update(Run).where(Run.id == job.rid).values(**changes))

    assert await worker.recover_orphans() == resumed
    if resumed:
        await asyncio.wait_for(worker._TASKS[job.rid], 5)
    assert await status(job) == expected
    assert await worker.recover_orphans() == 0
    assert job.call.await_count == int(case == "fresh")
    async with AsyncSessionLocal() as db:
        events = await db.scalars(
            select(RunEvent).where(RunEvent.run_id == job.rid, RunEvent.kind == "run_recovered")
        )
        rows = events.all()
        assert len(rows) == resumed
        if resumed:
            assert rows[0].payload["prior_status"] == "queued"
            assert rows[0].payload["via"] == "recovery_sweep"


async def test_recovery_leaves_a_live_worker_alone(job, monkeypatch):
    waiter = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setitem(worker._TASKS, job.rid, waiter)
    try:
        assert await worker.recover_orphans() == 0
        assert worker._TASKS[job.rid] is waiter
        job.call.assert_not_awaited()
        async with AsyncSessionLocal() as db:
            assert not (await db.scalars(select(RunEvent).where(RunEvent.run_id == job.rid))).all()
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize("state", ["queued", "running", "requires_tool"])
async def test_overlapping_cancel_has_one_committed_event(job, state):
    from app.runs import event_bus

    await change(update(Run).where(Run.id == job.rid).values(status=state))
    ready = asyncio.Barrier(4)

    async def caller():
        async with AsyncSessionLocal() as db:
            run = await db.get(Run, job.rid)
            assert run.status == state
            await ready.wait()
            result = await worker.cancel_once(db, run)
            return result.status, result.completed_at

    channel = event_bus.get_or_create(job.rid)
    listener = await channel.subscribe()
    try:
        replies = await asyncio.wait_for(asyncio.gather(*(caller() for _ in range(4))), 10)
        assert len(set(replies)) == 1
        assert replies[0][0] == "cancelled" and replies[0][1] is not None
        live = listener.get_nowait()
        assert live.kind == "cancelled" and channel.closed
        assert listener.get_nowait() is None and listener.empty()
        async with AsyncSessionLocal() as db:
            row = await db.get(Run, job.rid)
            repeated = await worker.cancel_once(db, row)
            assert repeated.completed_at == replies[0][1] == repeated.updated_at
            event = (await db.scalars(select(RunEvent).where(RunEvent.run_id == job.rid))).one()
            assert (event.seq, event.kind, event.ts) == (live.seq, live.kind, live.ts)
    finally:
        channel.unsubscribe(listener)
        event_bus.drop(job.rid)


@pytest.mark.parametrize("state", ["completed", "failed", "expired", "cancelled"])
async def test_stale_cancel_preserves_terminal_state(job, state):
    async with AsyncSessionLocal() as db:
        stale = await db.get(Run, job.rid)
        await change(
            update(Run)
            .where(Run.id == job.rid)
            .values(status=state, completed_at=83, updated_at=83, model_calls=2)
        )
        current = await worker.cancel_once(db, stale)
        assert (current.status, current.completed_at, current.updated_at) == (state, 83, 83)
        assert current.model_calls == 2
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == job.rid))


@pytest.mark.parametrize("field", ["owner_node_id", "api_key_id"])
async def test_cancel_cannot_follow_a_changed_owner(job, field):
    async with AsyncSessionLocal() as db:
        stale = await db.get(Run, job.rid)
        await change(update(Run).where(Run.id == job.rid).values({field: str(uuid4())}))
        assert await worker.cancel_once(db, stale) is None
    assert await status(job) == "running"


async def test_failed_cancel_does_not_end_a_live_stream(job, monkeypatch):
    from app.runs import event_bus

    async with AsyncSessionLocal() as db:
        active = await db.get(Run, job.rid)
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await worker.cancel_once(db, active)
        await db.rollback()
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == job.rid))
    assert await status(job) == "running"
    assert event_bus.get(job.rid) is None
