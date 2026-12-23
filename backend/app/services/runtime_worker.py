"""Opt-in root worker for replay-safe, step-free executors."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.protocol.common import ErrorDetail, Usage
from app.protocol.events import RunChange, TurnResult
from app.repositories.runtime import LeaseLost, RuntimeRepository, WorkerLease

logger = logging.getLogger(__name__)


class RuntimeWorker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        user_id: UUID,
        *,
        agent_id: str,
        agent_revision: str,
        execute: Callable[[WorkerLease], Coroutine[Any, Any, Usage]],
        ttl: timedelta = timedelta(seconds=30),
    ) -> None:
        if ttl <= timedelta(0):
            raise ValueError("invalid_lease_duration")
        self.sessions = sessions
        self.user_id = user_id
        self.agent_id = agent_id
        self.agent_revision = agent_revision
        self.execute = execute
        self.ttl = ttl
        self.owner = uuid4()

    async def run_once(self, *, turn_id: UUID | None = None) -> bool:
        async with self.sessions.begin() as session:
            lease = await RuntimeRepository(session, self.user_id).claim_root(
                self.owner, self.ttl, agent_id=self.agent_id, agent_revision=self.agent_revision, turn_id=turn_id
            )
        if lease is None:
            return False
        return await self.run_claimed(lease)

    async def run_claimed(self, lease: WorkerLease) -> bool:
        task = asyncio.create_task(self.execute(lease))
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=self.ttl.total_seconds() / 3)
                if not done:
                    async with self.sessions.begin() as session:
                        await RuntimeRepository(session, self.user_id, lease=lease).renew_lease(self.ttl)
            error = None
            try:
                usage = task.result()
            except LeaseLost:
                raise
            except Exception:
                usage = Usage(input_tokens=None, output_tokens=None, complete=False)
                error = ErrorDetail(code="executor_failed", message="Execution failed", retryable=False)
            result = TurnResult(
                status="failed" if error else "completed",
                revision=lease.revision + 1,
                usage=usage,
                warnings=(),
            )
            change = RunChange.model_validate({
                "from": "running", "to": result.status, "revision": result.revision, "error": error,
            })
            async with self.sessions.begin() as session:
                repo = RuntimeRepository(session, self.user_id, lease=lease)
                await repo.change_run(lease.turn_id, lease.root_run_id, change, result=result)
        except LeaseLost:
            return False
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def run(self, stop: asyncio.Event, *, poll_seconds: float = 1.0) -> None:
        if poll_seconds <= 0:
            raise ValueError("invalid_poll_interval")
        while not stop.is_set():
            try:
                if await self.run_once():
                    continue
            except DBAPIError as error:
                if not error.connection_invalidated:
                    raise
                logger.warning("Worker database connection lost; polling again after delay")
            except (ConnectionError, asyncio.TimeoutError):
                logger.warning("Worker database unavailable; polling again after delay")
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                pass