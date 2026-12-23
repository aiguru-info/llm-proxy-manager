import asyncio

import pytest

from app.resources.errors import ResourceUnavailable
from app.resources.queue import WaitingRoom


@pytest.mark.asyncio
async def test_queue_fifo_bounded_cancelled_middle_and_timeout():
    room = WaitingRoom()
    deadline = asyncio.get_running_loop().time() + 30
    first, second, third, last = (room.reserve(4) for _ in range(4))
    with pytest.raises(ResourceUnavailable) as exc:
        room.reserve(4)
    assert exc.value.code == "queue_full"
    assert exc.value.queue_depth == 4
    assert exc.value.status == 429
    entered = []

    async def wait(ticket):
        async with room.turn(ticket, deadline):
            entered.append(ticket)

    tasks = [asyncio.create_task(wait(ticket)) for ticket in (second, third)]
    await asyncio.sleep(0)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    with pytest.raises(ResourceUnavailable) as exc:
        async with room.turn(last, asyncio.get_running_loop().time()):
            pytest.fail("Expired entry dispatched")
    assert exc.value.code == "queue_timeout"
    assert room.depth == 2
    async with room.turn(first, deadline):
        assert not entered
    await tasks[1]
    assert entered == [third]
    assert room.depth == 0


@pytest.mark.asyncio
async def test_head_cancel_and_failure_release_next():
    room = WaitingRoom()
    first, second = room.reserve(2), room.reserve(2)
    entered = asyncio.Event()

    async def block():
        async with room.turn(first, asyncio.get_running_loop().time() + 30):
            entered.set()
            await asyncio.Future()

    task = asyncio.create_task(block())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ValueError):
        async with room.turn(second, asyncio.get_running_loop().time() + 30):
            raise ValueError("fixture")
    assert room.depth == 0
