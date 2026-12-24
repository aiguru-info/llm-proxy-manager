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
        yield SimpleNamespace(rid=rid, key=key_id, call=call, answer=answer, raw=raw)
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
        return True

    monkeypatch.setattr(worker, "_wait_for_rate_limit_slot", after_wait)
    await asyncio.wait_for(worker._drive(job.rid), 5)
    job.call.assert_not_awaited()
    assert await status(job) == ("running" if changed == "transferred" else "cancelled")
    async with AsyncSessionLocal() as db:
        events = (await db.scalars(select(RunEvent.kind).where(RunEvent.run_id == job.rid))).all()
    assert "model_call_start" not in events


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


@pytest.fixture
async def pending(job, monkeypatch):
    from app.runs import event_bus

    await change(
        update(Run)
        .where(Run.id == job.rid)
        .values(
            status="requires_tool",
            current_tool_use_id="pending",
            current_tool_name="example",
            current_tool_input={"ok": True},
        )
    )
    job.wakes = []
    job.starts = []
    monkeypatch.setattr(worker, "wake", job.wakes.append)
    monkeypatch.setattr(worker, "spawn", job.starts.append)
    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    yield job


async def send_result(db, run, job):
    return await worker.submit_tool_result(
        db,
        run,
        raw_key=job.raw,
        tool_use_id="pending",
        output_text="reply",
        is_error=True,
        exec_ms=25,
    )


async def test_one_result_per_pending_tool(pending):
    from app.runs import event_bus

    rid = pending.rid
    ready = asyncio.Barrier(4)

    async def caller():
        async with AsyncSessionLocal() as db:
            run = await db.get(Run, rid)
            await ready.wait()
            return await send_result(db, run, pending)

    channel = event_bus.get_or_create(rid)
    listener = await channel.subscribe()
    try:
        replies = await asyncio.wait_for(asyncio.gather(*(caller() for _ in range(4))), 10)
        assert replies.count(None) == 3
        accepted = next(r for r in replies if r is not None)
        assert accepted.status == "running" and accepted.tool_calls == 1
        assert accepted.current_tool_use_id is accepted.current_tool_name is None
        assert accepted.current_tool_input is None
        assert pending.wakes == pending.starts == [rid]
        live = listener.get_nowait()
        assert listener.empty() and not channel.closed
        async with AsyncSessionLocal() as db:
            event = (await db.scalars(select(RunEvent).where(RunEvent.run_id == rid))).one()
            assert (event.kind, event.seq) == (live.kind, live.seq) == ("tool_use_received", 1)
            assert event.payload == live.payload == {"tool_use_id": "pending", "exec_ms": 25}
            query = select(RunMessage).where(RunMessage.run_id == rid, RunMessage.seq > 1)
            message = (await db.scalars(query)).one()
            assert (message.seq, message.role) == (2, "user")
            assert message.content == [
                {
                    "type": "tool_result",
                    "tool_use_id": "pending",
                    "content": "reply",
                    "is_error": True,
                }
            ]
    finally:
        channel.unsubscribe(listener)


@pytest.mark.parametrize(
    "change_to",
    [
        {"status": "cancelled"},
        {"status": "completed"},
        {"current_tool_use_id": "later"},
        {"owner_node_id": "other"},
        {"api_key_id": "different"},
        {"updated_at": 11},
    ],
)
async def test_result_cannot_replace_newer_state(pending, change_to):
    async with AsyncSessionLocal() as db:
        stale = await db.get(Run, pending.rid)
        await change(update(Run).where(Run.id == pending.rid).values(**change_to))
        result = await send_result(db, stale, pending)
        if change_to.get("status") == "cancelled":
            assert result.status == "cancelled"
        else:
            assert result is None
    assert pending.wakes == pending.starts == []
    async with AsyncSessionLocal() as db:
        row = await db.get(Run, pending.rid)
        assert all(getattr(row, field) == value for field, value in change_to.items())
        assert row.tool_calls == 0
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == pending.rid))


@pytest.mark.parametrize("reason", ["disabled", "deleted", "rotated", "path"])
async def test_result_rechecks_key_in_write_transaction(pending, reason):
    values = {
        "disabled": {"enabled": False},
        "deleted": {"deleted_at": datetime.now(UTC)},
        "rotated": {"key_hash": generate_api_key()[1]},
        "path": {"allowed_paths": ["/v1/runs"]},
    }
    async with AsyncSessionLocal() as db:
        stale = await db.get(Run, pending.rid)
        await change(update(ApiKey).where(ApiKey.id == pending.key).values(**values[reason]))
        with pytest.raises(worker.ToolResultDenied):
            await send_result(db, stale, pending)
        row = await db.get(Run, pending.rid)
        assert row.current_tool_use_id == "pending" and row.status == "requires_tool"
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == pending.rid))
    assert pending.wakes == pending.starts == []


async def test_late_result_expires_without_recording_output_or_restarting(pending):
    from app.runs import event_bus

    rid = pending.rid
    await change(update(Run).where(Run.id == rid).values(deadline_ts=time.time() - 1))
    async with AsyncSessionLocal() as db:
        row = await send_result(db, await db.get(Run, rid), pending)
        assert row.status == "expired" and row.completed_at and row.tool_calls == 0
        assert not await db.scalar(
            select(RunMessage).where(RunMessage.run_id == rid, RunMessage.seq > 1)
        )
        event = (await db.scalars(select(RunEvent).where(RunEvent.run_id == rid))).one()
        assert event.kind == "expired" and event_bus.get(rid) is None
    assert pending.wakes == [rid] and pending.starts == []


async def test_tool_write_failure_does_not_publish_or_resume(pending, monkeypatch):
    from app.runs import event_bus

    async with AsyncSessionLocal() as db:
        row = await db.get(Run, pending.rid)
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await send_result(db, row, pending)
        await db.rollback()
        row = await db.get(Run, pending.rid)
        assert row.current_tool_use_id == "pending" and row.tool_calls == 0
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == pending.rid))
    assert pending.wakes == pending.starts == []
    assert event_bus.get(pending.rid) is None


@pytest.mark.parametrize("step", ["queued", "expired", "text", "tool", "failure"])
async def test_stale_worker_cannot_replace_cancellation(job, step, monkeypatch):
    from app.runs import event_bus, replication

    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    if step == "queued":
        await change(update(Run).where(Run.id == job.rid).values(status="queued"))
    elif step == "expired":
        await change(update(Run).where(Run.id == job.rid).values(deadline_ts=time.time() - 1))
    async with AsyncSessionLocal() as db:
        stale = await db.get(Run, job.rid)
        ctx = worker._ctx_from_row(stale)
        async with AsyncSessionLocal() as caller:
            await worker.cancel_once(caller, await caller.get(Run, job.rid))

        with pytest.raises(worker._RunChanged):
            if step == "queued":
                await worker._step_queued(db, stale, ctx)
            elif step == "expired":
                await worker._step_check_deadline(db, stale, ctx)
            elif step == "failure":
                monkeypatch.setattr(worker, "_check_attempt", AsyncMock())
                await worker._fail_run(db, stale, ctx, "error", worker.ErrorKind.PROVIDER)
            else:
                await worker._append_assistant_message(db, job.rid, "late")
                if step == "text":
                    blocks = [{"type": "text", "text": "late"}]
                    await worker._handle_terminal_text(db, stale, blocks)
                else:
                    tool = {"id": "late", "name": "example", "input": {}}
                    await worker._handle_tool_use(db, stale, tool)

        assert (await db.get(Run, job.rid)).status == "cancelled"
        kinds = await db.scalars(select(RunEvent.kind).where(RunEvent.run_id == job.rid))
        assert kinds.all() == ["cancelled"]
        messages = await db.scalars(select(RunMessage.seq).where(RunMessage.run_id == job.rid))
        assert messages.all() == [1]
        replication.replicate.assert_not_awaited()


@pytest.mark.parametrize("newer", ["transfer", "key", "turn", "deadline", "disabled", "scope"])
async def test_worker_rechecks_owner_step_and_permission_on_write(job, newer):
    changes = {
        "transfer": {"owner_node_id": "other"},
        "key": {"api_key_id": "changed"},
        "turn": {"updated_at": 22},
        "deadline": {"deadline_ts": time.time() - 1},
    }
    async with AsyncSessionLocal() as db:
        stale = await db.get(Run, job.rid)
        if newer == "disabled":
            await revoke(job)
        elif newer == "scope":
            await change(update(ApiKey).where(ApiKey.id == job.key).values(allowed_paths=[]))
        else:
            await change(update(Run).where(Run.id == job.rid).values(**changes[newer]))
        await worker._append_assistant_message(db, job.rid, "late")
        with pytest.raises(worker._RunChanged):
            await worker._handle_terminal_text(db, stale, [{"type": "text", "text": "late"}])
        assert (await db.get(Run, job.rid)).status == "running"
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == job.rid))
        messages = await db.scalars(select(RunMessage.seq).where(RunMessage.run_id == job.rid))
        assert messages.all() == [1]


@pytest.mark.parametrize("with_tool", [True, False])
async def test_peer_gets_complete_committed_step(job, monkeypatch, with_tool):
    from app.runs import event_bus, replication

    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    snapshots = []

    async def inspect(run, *, terminal):
        async with AsyncSessionLocal() as peer_read:
            row = await peer_read.get(Run, run.id)
            event = await peer_read.scalar(select(RunEvent).where(RunEvent.run_id == run.id))
            snapshots.append(
                (
                    row.status == run.status,
                    row.result_text == run.result_text,
                    row.current_tool_use_id == run.current_tool_use_id,
                    event is not None,
                    terminal,
                )
            )

    monkeypatch.setattr(replication, "replicate", inspect)
    async with event_bus.listen(job.rid) as (channel, _), AsyncSessionLocal() as db:
        row = await db.get(Run, job.rid)
        if with_tool:
            tool = {"id": "pending", "name": "example", "input": {"flag": True}}
            await worker._handle_tool_use(db, row, tool)
            assert row.current_tool_use_id == "pending"
        else:
            await worker._handle_terminal_text(db, row, [{"type": "text", "text": "ok"}])
            assert row.result_text == "ok"
        assert snapshots == [(True, True, True, True, not with_tool)]
        delivered = channel.replay_since(0)
        assert len(delivered) == 1
        assert delivered[0].kind == ("tool_use_requested" if with_tool else "completed")


async def test_failed_worker_commit_neither_publishes_nor_replicates(job, monkeypatch):
    from app.runs import event_bus, replication

    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    async with AsyncSessionLocal() as db:
        row = await db.get(Run, job.rid)
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await worker._handle_terminal_text(db, row, [{"type": "text", "text": "answer"}])
        await db.rollback()
        assert (await db.get(Run, job.rid)).status == "running"
        assert not await db.scalar(select(RunEvent).where(RunEvent.run_id == job.rid))
        assert event_bus.get(job.rid) is None
        replication.replicate.assert_not_awaited()


@pytest.mark.parametrize("kind", ["completed", "expired", "model_call_start", "run_recovered"])
async def test_rejected_progress_is_never_visible(job, monkeypatch, kind):
    from app.runs import event_bus

    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    channel = event_bus.get_or_create(job.rid)
    consumer = await channel.subscribe()
    try:
        async with AsyncSessionLocal() as db:
            event = await worker._stage_event(db, job.rid, kind, {})
            assert not channel.closed and channel.replay_since(0) == []
            monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
            with pytest.raises(RuntimeError, match="commit failed"):
                await worker._commit_events(db, event)
            await db.rollback()
        assert not channel.closed and consumer.empty()
        async with AsyncSessionLocal() as db:
            await worker.cancel_once(db, await db.get(Run, job.rid))
        assert [ev.kind for ev in channel.replay_since(0)] == ["cancelled"]
        assert consumer.get_nowait().kind == "cancelled"
        assert consumer.get_nowait() is None and consumer.empty()
    finally:
        channel.unsubscribe(consumer)


async def test_timeout_and_failover_are_delivered_as_one_committed_batch(job, monkeypatch):
    from app.runs import event_bus

    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    channel = event_bus.get_or_create(job.rid)
    consumer = await channel.subscribe()
    try:
        async with AsyncSessionLocal() as db:
            first = await worker._stage_event(db, job.rid, "model_call_end", {"status": "timeout"})
            second = await worker._stage_event(db, job.rid, "provider_failed", {"will_retry": True})
            assert channel.replay_since(0) == [] and consumer.empty()
            await worker._commit_events(db, first, second)
        async with AsyncSessionLocal() as db:
            query = select(RunEvent).where(RunEvent.run_id == job.rid).order_by(RunEvent.seq)
            stored = [(row.seq, row.kind) for row in (await db.scalars(query)).all()]
        assert stored == [(1, "model_call_end"), (2, "provider_failed")]
        assert [(ev.seq, ev.kind) for ev in channel.replay_since(0)] == stored
        assert [consumer.get_nowait().seq for _ in stored] == [1, 2]
        assert consumer.empty()
    finally:
        channel.unsubscribe(consumer)


@pytest.mark.parametrize("outcome", ["delayed", "expired", "unavailable"])
async def test_rate_wait_releases_read_before_notice(job, monkeypatch, outcome):
    from app.runs import rate_limit

    reads = []
    async with AsyncSessionLocal() as db:
        row = await db.get(Run, job.rid)
        ctx = worker._ctx_from_row(row)

        async def pause(run_id, *, emit_callback):
            reads.append(db.in_transaction())
            await emit_callback({"attempt": 1, "retry_after_ms": 1000})
            reads.append(db.in_transaction())
            if outcome == "expired":
                await change(update(Run).where(Run.id == run_id).values(deadline_ts=1))
            if outcome == "unavailable":
                await revoke(job)
                raise RuntimeError("rate check unavailable")
            return {"attempt": 1}

        monkeypatch.setattr(rate_limit, "acquire", pause)
        if outcome == "delayed":
            await worker._step_running(db, row, job.rid, ctx, set())
            job.call.assert_awaited_once()
        else:
            with pytest.raises(worker._RunChanged):
                await worker._step_running(db, row, job.rid, ctx, set())
            job.call.assert_not_awaited()

    assert reads == [False, False]
    async with AsyncSessionLocal() as db:
        events = (await db.scalars(select(RunEvent.kind).where(RunEvent.run_id == job.rid))).all()
    assert events.count("rate_limited") == 1
    assert events.count("model_call_start") == int(outcome == "delayed")


@pytest.mark.parametrize("failure", ["provider", "timeout", "billing", "route", "internal"])
async def test_run_failure_details_stay_local(job, monkeypatch, failure):
    from app.api.runs import _serialize_run, _sse_event
    from app.runs.replication import _serialise_run

    marker = str(uuid4())
    if failure == "billing":
        job.call.side_effect = RuntimeError(f"insufficient_quota {marker}")
    elif failure == "timeout":
        job.call.side_effect = TimeoutError(marker)
    elif failure in ("route", "internal"):
        err = RuntimeError(marker) if failure == "route" else ValueError(marker)
        monkeypatch.setattr(worker, "select_provider", AsyncMock(side_effect=err))
    else:
        job.call.side_effect = RuntimeError(marker)
    await worker._drive(job.rid)
    async with AsyncSessionLocal() as db:
        run = await db.get(Run, job.rid)
        rows = (await db.scalars(select(RunEvent).where(RunEvent.run_id == job.rid))).all()
    assert run.status == "failed"
    assert run.error_message and marker not in run.error_message
    assert marker not in repr(_serialize_run(run))
    assert marker not in repr(_serialise_run(run))
    assert any(e.kind == "failed" for e in rows)
    for event in rows:
        assert marker not in repr(event.payload)
        assert marker.encode() not in _sse_event(event)


async def test_legacy_diagnostics_filtered_without_editing_the_run(job):
    from app.api.runs import _serialize_run, _sse_event
    from app.runs.replication import _serialise_run
    from app.runs.state import event_payload, run_error_message

    marker = str(uuid4())
    async with AsyncSessionLocal() as db:
        run = await db.get(Run, job.rid)
        run.error_kind = "internal"
        run.error_message = marker
        assert marker not in repr(_serialize_run(run))
        assert marker not in repr(_serialise_run(run))
        assert run.error_message == marker
    for kind in ("model_call_end", "provider_failed", "failed"):
        old = RunEvent(kind=kind, seq=1, payload={"error": marker, "will_retry": True})
        assert marker.encode() not in _sse_event(old)
        safe = event_payload(kind, old.payload)
        assert safe["will_retry"] and marker not in safe["error"]
        assert old.payload["error"] == marker
    for value in ("ReadTimeout", marker):
        data = {"status": "timeout", "error": value}
        safe = event_payload("model_call_end", data)
        assert safe["error"] == ("ReadTimeout" if value == "ReadTimeout" else "TimeoutError")
    assert event_payload("failed", {"reason": "queue_timeout"}) == {"reason": "queue_timeout"}
    assert run_error_message("tool_loop_exceeded", "max_turns=2 reached") == "max_turns=2 reached"
    assert marker not in run_error_message("tool_loop_exceeded", f"max_turns=2 reached {marker}")


@pytest.mark.parametrize("finish", ["before", "during", "overflow", "disconnect"])
async def test_resume_from_history_after_channel_release(job, monkeypatch, finish):
    from fastapi import Request

    from app.api.runs import get_events
    from app.runs import event_bus

    monkeypatch.setattr(event_bus, "RING_SIZE", 2)
    last = 7 if finish == "overflow" else 3

    async def write(start, stop):
        async with AsyncSessionLocal() as db:
            events = []
            for seq in range(start, stop + 1):
                kind = "completed" if seq == last else "progress"
                events.append(await worker._stage_event(db, job.rid, kind, {}))
            if stop == last:
                run = await db.get(Run, job.rid)
                run.status = "completed"
            await worker._commit_events(db, *events)

    async def listen(since):
        request = Request(
            {"type": "http", "headers": [(b"x-api-key", job.raw.encode())], "path": "/"}
        )
        request.is_disconnected = AsyncMock(return_value=False)
        response = await get_events(
            job.rid,
            request,
            last_event_id=str(since),
            accept="text/event-stream",
            key_record=SimpleNamespace(id=job.key),
        )
        return response.body_iterator

    def sequence(frame):
        return int(frame.splitlines()[1].split()[1])

    async with asyncio.timeout(5):
        await write(1, 1)
        first = await listen(0)
        if finish == "before":
            await write(2, last)
            assert event_bus.get(job.rid) is None
        seen = [sequence(await anext(first))]
        if finish != "before":
            await write(2, last)
        if finish == "disconnect":
            await first.aclose()
        else:
            seen.extend([sequence(frame) async for frame in first])
        assert event_bus.get(job.rid) is None
        expected = {"before": 3, "during": 3, "overflow": 5, "disconnect": 1}
        assert len(seen) == expected[finish]
        second = await listen(seen[-1])
        seen.extend([sequence(frame) async for frame in second])
        assert seen == list(range(1, last + 1))
        assert event_bus.get(job.rid) is None


@pytest.mark.parametrize("phase", ["select", "success", "timeout", "error", "billing", "delay"])
async def test_cancel_remains_last_during_late_progress(job, monkeypatch, phase):
    from app.runs import event_bus, rate_limit

    monkeypatch.setattr(event_bus, "_CHANNELS", {})
    monkeypatch.setattr(worker, "_peek_next_model", AsyncMock(return_value="fixture"))
    route = worker.select_provider.return_value

    async def cancel():
        async with AsyncSessionLocal() as db:
            await worker.cancel_once(db, await db.get(Run, job.rid))

    async def pick(*args, **kwargs):
        if phase == "select":
            await cancel()
        return route

    async def wait(run_id, *, emit_callback):
        if phase == "delay":
            await cancel()
            await emit_callback({"attempt": 1})
            return {"attempt": 1}
        return {"attempt": 0}

    async def answer(**kwargs):
        await cancel()
        if phase == "timeout":
            raise TimeoutError
        if phase == "error":
            raise RuntimeError("unavailable")
        if phase == "billing":
            raise RuntimeError("insufficient_quota")
        job.answer.usage = SimpleNamespace(prompt_tokens=11, completion_tokens=9)
        return job.answer

    monkeypatch.setattr(worker, "select_provider", AsyncMock(side_effect=pick))
    monkeypatch.setattr(rate_limit, "acquire", wait)
    job.call.side_effect = answer
    await worker._drive(job.rid)
    assert job.call.await_count == int(phase not in ("select", "delay"))
    assert worker.select_provider.await_count <= 1
    async with AsyncSessionLocal() as db:
        row = await db.get(Run, job.rid)
        assert row.status == "cancelled" and row.last_provider_id is None
        assert row.tokens_in == row.tokens_out == 0
        query = select(RunEvent.kind).where(RunEvent.run_id == job.rid).order_by(RunEvent.seq)
        kinds = (await db.scalars(query)).all()
        assert kinds == (["model_call_start"] if job.call.await_count else []) + ["cancelled"]
    assert event_bus.get(job.rid) is None


async def test_delayed_publish_after_last_listener_does_not_recreate_channel(job):
    from app.runs import event_bus

    async with event_bus.listen(job.rid):
        async with AsyncSessionLocal() as db:
            event = await worker._stage_event(db, job.rid, "model_call_start", {})
            await db.commit()
            await worker.cancel_once(db, await db.get(Run, job.rid))
    worker._publish(event)
    assert event_bus.get(job.rid) is None
