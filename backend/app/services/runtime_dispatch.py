"""Run with python -m app.services.runtime_dispatch after checkpoint setup."""

import argparse
import asyncio
import logging
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.schema_guard import get_pending_head_revisions
from app.db.session import AsyncSessionLocal, engine
from app.models import Run, RuntimeOutbox, Step, Turn
from app.protocol.common import Usage
from app.repositories.runtime import LeaseLost, RuntimeRepository, WorkerLease
from app.services.llm_client import LLMClient
from app.services.runtime_chat import _usage, recover_chat_graph, run_chat_graph
from app.services.runtime_checkpoints import AsyncPostgresSaver, checkpoint_connection, setup_checkpoints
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
                    sessions, principal, lease, client=client, stream=True, checkpoint_connection=connection,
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


async def check_runtime(*, setup: bool = False) -> None:
    current, pending = await get_pending_head_revisions()
    if pending or not current:
        raise SystemExit("Database is not at Alembic head. Review the target and migrate before starting.")
    if setup:
        await setup_checkpoints(settings.database_url)
    async with AsyncSessionLocal.begin() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        for table in ("runtime_turns", "runtime_outbox", "runtime_events", "runtime_outputs", "runtime_checkpoint_refs"):
            await session.execute(text(f"SELECT 1 FROM {table} LIMIT 0"))
        await session.execute(text("SELECT path_revision FROM conversations LIMIT 0"))
    async with checkpoint_connection(settings.database_url) as connection:
        for table in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            row = await (await connection.execute("SELECT to_regclass(%s) AS name", (table,))).fetchone()
            if not row or not row["name"]:
                raise SystemExit("Missing checkpoint tables. Review the target and run --setup-checkpoints.")
        row = await (await connection.execute("SELECT max(v) AS version FROM checkpoint_migrations")).fetchone()
        if not row or row["version"] != len(AsyncPostgresSaver.MIGRATIONS) - 1:
            raise SystemExit("Checkpoint schema and installed saver versions do not match.")
    print(f"Runtime ready: Alembic {', '.join(current)}, checkpoints {row['version']}", flush=True)


async def main() -> None:
    client = LLMClient()
    while True:
        try:
            if await dispatch_chat(AsyncSessionLocal, settings.database_url, client):
                continue
        except Exception as exc:
            logger.error("Runtime dispatch failed: %s", type(exc).__name__)
        await asyncio.sleep(1)


async def cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check readiness without claiming tasks")
    mode.add_argument("--setup-checkpoints", action="store_true", help="Initialize checkpoint tables and exit")
    mode.add_argument("--run", action="store_true", help="Check readiness and consume chat tasks")
    mode.add_argument("--preview-prune", type=UUID, metavar="USER_ID", help="Count up to 100 expired chat turns")
    mode.add_argument("--prune", type=UUID, metavar="USER_ID", help="Purge expired chat events and checkpoints")
    args = parser.parse_args()
    try:
        await check_runtime(setup=args.setup_checkpoints)
        principal = args.preview_prune or args.prune
        if principal is not None:
            async with AsyncSessionLocal.begin() as session:
                count = await RuntimeRepository(session, principal).prune_chat_history(apply=args.prune is not None)
            print(f"{'Pruned' if args.prune else 'Eligible'} chat turns: {count}")
        elif args.run or not (args.check or args.setup_checkpoints):
            await main()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(cli())