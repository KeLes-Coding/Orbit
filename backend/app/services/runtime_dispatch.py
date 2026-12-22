"""Run with python -m app.services.runtime_dispatch after checkpoint setup."""

import asyncio
import logging

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models import Run, RuntimeOutbox, Step, Turn
from app.protocol.common import Usage
from app.repositories.runtime import LeaseLost, RuntimeRepository, WorkerLease
from app.services.llm_client import LLMClient
from app.services.runtime_chat import _usage, recover_chat_graph, run_chat_graph
from app.services.runtime_checkpoints import checkpoint_connection
from app.services.runtime_worker import RuntimeWorker

logger = logging.getLogger(__name__)


async def dispatch_chat(
    sessions: async_sessionmaker[AsyncSession], database_url: str, client: LLMClient,
) -> bool:
    async with sessions.begin() as session:
        candidate = (await session.execute(
            select(Turn.id, Turn.user_id, select(Step.id).where(Step.run_id == Run.id).exists())
            .select_from(Turn).join(Run, Run.id == Turn.root_run_id)
            .outerjoin(RuntimeOutbox, RuntimeOutbox.turn_id == Turn.id)
            .where(
                Turn.trigger == "chat", Turn.input["chat_mode"].astext == "chat",
                Run.agent_id == "chat", Run.agent_revision == "v1", Turn.closed_at.is_(None),
                or_(and_(Run.status == "pending", RuntimeOutbox.turn_id.is_not(None)),
                    and_(Run.status == "running", Turn.lease_expires_at <= func.statement_timestamp())),
            ).order_by(Turn.created_at, Turn.id).limit(1)
        )).first()
    if candidate is None:
        return False
    turn_id, principal, has_steps = candidate
    async with checkpoint_connection(database_url) as connection:
        if has_steps:
            return await recover_chat_graph(
                sessions, principal, turn_id, agent_id="chat", agent_revision="v1",
                checkpoint_connection=connection,
            ) is not None

        async def execute(lease: WorkerLease) -> Usage:
            try:
                completion = await asyncio.wait_for(run_chat_graph(
                    sessions, principal, lease, client=client, checkpoint_connection=connection,
                ), timeout=120)
            except Exception:
                async with sessions.begin() as session:
                    snapshot = await RuntimeRepository(session, principal).snapshot(turn_id)
                if snapshot.steps and snapshot.steps[0].status != "failed":
                    raise LeaseLost("chat_recovery_required")
                raise
            return _usage(completion)

        return await RuntimeWorker(
            sessions, principal, agent_id="chat", agent_revision="v1", execute=execute,
        ).run_once(turn_id=turn_id)


async def main() -> None:
    client = LLMClient()
    while True:
        try:
            if await dispatch_chat(AsyncSessionLocal, settings.database_url, client):
                continue
        except Exception as exc:
            logger.error("Runtime dispatch failed: %s", type(exc).__name__)
        await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())