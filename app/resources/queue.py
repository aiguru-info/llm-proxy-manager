"""Bounded FIFO admission for a single accelerator worker."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from app.observability import local_admission
from app.resources.errors import resource_unavailable


@dataclass(eq=False)
class Ticket:
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    queued_at: float | None = None

    def mark_queued(self) -> None:
        self.queued_at = local_admission.start_timing()


class WaitingRoom:
    def __init__(self):
        self.tickets: deque[Ticket] = deque()
        self._create_lock = asyncio.Lock()

    @property
    def depth(self) -> int:
        return len(self.tickets)

    def _expired(self):
        return resource_unavailable(
            "queue_timeout", "Local accelerator wait expired.", queue_depth=self.depth
        )

    def check_deadline(self, deadline: float) -> None:
        # An already-set event or unlocked lock can complete without yielding
        # to the loop's scheduled timeout callback.
        if asyncio.get_running_loop().time() >= deadline:
            raise self._expired()

    @asynccontextmanager
    async def creating(self, deadline: float):
        """Bound lock contention without cancelling a database commit in progress."""
        try:
            async with asyncio.timeout_at(deadline):
                await self._create_lock.acquire()
        except TimeoutError:
            raise self._expired() from None
        try:
            self.check_deadline(deadline)
            yield
        finally:
            self._create_lock.release()

    def reserve(self, limit: int) -> Ticket:
        if self.depth >= limit:
            raise resource_unavailable(
                "queue_full", "Local accelerator queue is full.", queue_depth=self.depth
            )
        ticket = Ticket()
        if not self.tickets:
            ticket.ready.set()
        self.tickets.append(ticket)
        return ticket

    def release(self, ticket: Ticket) -> None:
        if ticket in self.tickets:
            self.tickets.remove(ticket)
            local_admission.finish_timing("queue_wait", ticket.queued_at)
        if self.tickets:
            self.tickets[0].ready.set()

    @asynccontextmanager
    async def turn(self, ticket: Ticket, deadline: float):
        """Absolute event-loop deadline covers both queueing and admission."""
        try:
            async with asyncio.timeout_at(deadline):
                await ticket.ready.wait()
                self.check_deadline(deadline)
                yield
                self.check_deadline(deadline)
        except TimeoutError:
            raise self._expired() from None
        finally:
            self.release(ticket)


waiting_room = WaitingRoom()
