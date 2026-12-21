"""PostgreSQL storage for LangGraph state, separate from the public event log."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.repositories.runtime import RuntimeRepository, WorkerLease


@asynccontextmanager
async def checkpoint_connection(database_url: str) -> AsyncIterator[AsyncConnection]:
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        raise ValueError("PostgreSQL required")
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    async with await AsyncConnection.connect(
        dsn, autocommit=True, prepare_threshold=0, row_factory=dict_row,
        options="-c search_path=orbit_langgraph",
    ) as connection:
        yield connection


async def setup_checkpoints(database_url: str) -> None:
    async with checkpoint_connection(database_url) as connection:
        await connection.execute("CREATE SCHEMA IF NOT EXISTS orbit_langgraph")
        await AsyncPostgresSaver(connection).setup()


class RunSaver(AsyncPostgresSaver):
    def __init__(
        self, connection: AsyncConnection, sessions: async_sessionmaker[AsyncSession],
        user_id: UUID, lease: WorkerLease,
    ) -> None:
        super().__init__(connection)
        self.sessions = sessions
        self.user_id = user_id
        self.lease = lease

    async def aput(
        self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        saved = await super().aput(config, checkpoint, metadata, new_versions)
        ref = saved["configurable"]
        async with self.sessions.begin() as session:
            repo = RuntimeRepository(session, self.user_id, lease=self.lease)
            await repo.save_checkpoint_ref(ref["thread_id"], ref["checkpoint_ns"], ref["checkpoint_id"])
        return saved


async def load_chat_checkpoint(
    connection: AsyncConnection, sessions: async_sessionmaker[AsyncSession],
    user_id: UUID, turn_id: UUID,
) -> Checkpoint:
    async with sessions.begin() as session:
        ref = await RuntimeRepository(session, user_id).checkpoint_ref(turn_id)
    saved = await AsyncPostgresSaver(connection).aget_tuple({"configurable": ref})
    if saved is None or saved.checkpoint["id"] != ref["checkpoint_id"]:
        raise LookupError("checkpoint_not_found")
    return saved.checkpoint