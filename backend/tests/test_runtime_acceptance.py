import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Conversation, Message, Run, RuntimeOutbox, Turn, User
from app.models.conversation_file import ConversationFile
from app.models.llm_config import LLMConfig
from app.protocol.commands import CreateTurn
from app.protocol.lifecycle import InvalidTransition
from app.protocol.snapshots import Budget
from app.services.runtime import accept_turn

URL = os.getenv("ORBIT_TEST_DATABASE_URL")
BUDGET = Budget(
    timeout_ms=1000, max_iterations=3, max_tool_calls=4, max_depth=2,
    max_concurrency=2, max_tokens=1000,
)


def new_chat(**fields):
    return CreateTurn.model_validate({
        "version": 1, "command_id": uuid4(), "type": "turn.create",
        "data": {"agent_id": "chat", "trigger": "chat", "input": {
            "operation": "new", "content": "hello", **fields,
        }},
    })


def test_authorization_precedes_replay_and_chat_writes():
    sessions = MagicMock()
    session = sessions.begin.return_value.__aenter__.return_value
    principal = uuid4()
    command = new_chat()
    authorize = AsyncMock(side_effect=PermissionError)

    def submit():
        return asyncio.run(accept_turn(
            sessions, principal, command, authorize=authorize, agent_revision="v1", budget=BUDGET
        ))

    with patch("app.services.runtime.RuntimeRepository", return_value=AsyncMock()) as factory:
        with pytest.raises(PermissionError):
            submit()
        authorize.assert_awaited_once_with(session, principal, command)
        factory.assert_not_called()
        authorize.side_effect = None
        repository = factory.return_value
        assert submit() is repository.lock_command.return_value
        factory.assert_called_once_with(session, principal)
        repository.lock_command.assert_awaited_once_with(command)
        repository.create_turn.assert_not_awaited()
        session.scalar.assert_not_awaited()


def test_first_chat_pins_model_without_changing_replay_input():
    sessions = MagicMock()
    session = sessions.begin.return_value.__aenter__.return_value
    config = LLMConfig(id=uuid4(), models=["demo"])
    session.scalar.return_value = config
    command = new_chat()
    original = command.model_dump()
    repository = AsyncMock()
    repository.lock_command.return_value = None
    conversations, messages = AsyncMock(), AsyncMock()
    conversations.create.return_value = MagicMock(id=uuid4())
    messages.create_user_message.return_value = MagicMock(id=uuid4())
    with (
        patch("app.services.runtime.RuntimeRepository", return_value=repository),
        patch("app.services.runtime.ConversationRepository", return_value=conversations),
        patch("app.services.runtime.MessageRepository", return_value=messages),
    ):
        receipt = asyncio.run(accept_turn(
            sessions, uuid4(), command, authorize=AsyncMock(), agent_revision="v1", budget=BUDGET
        ))
    assert receipt is repository.create_turn.return_value
    assert command.model_dump() == original
    arguments = repository.create_turn.await_args.kwargs
    assert arguments["model_selection"].llm_config_id == config.id
    assert arguments["model_selection"].model == "demo"
    assert arguments["input_message_id"] == messages.create_user_message.return_value.id
    assert arguments["conversation_id"] == conversations.create.return_value.id
    session.commit.assert_not_awaited()


def test_model_validation_before_writes():
    sessions = MagicMock()
    session = sessions.begin.return_value.__aenter__.return_value
    session.get.return_value = None
    session.scalar.return_value = LLMConfig(id=uuid4(), models=["demo"])
    with pytest.raises(ValueError, match="model_unavailable"):
        asyncio.run(accept_turn(
            sessions, uuid4(), new_chat(model="other"), authorize=AsyncMock(),
            agent_revision="v1", budget=BUDGET,
        ))
    session.add.assert_not_called()


@pytest.mark.skipif(not URL, reason="requires migrated ORBIT_TEST_DATABASE_URL")
def test_atomic_chat_acceptance():
    async def scenario():
        assert URL
        engine = create_async_engine(URL)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        principal, config_id, file_id = uuid4(), uuid4(), uuid4()
        command = new_chat(file_ids=[file_id])

        async def submit(request):
            return await accept_turn(
                sessions, principal, request, authorize=AsyncMock(), agent_revision="v1", budget=BUDGET
            )

        try:
            async with sessions.begin() as session:
                session.add(User(id=principal, email=f"{principal}@example.org", password_hash="test"))
                await session.flush()
                session.add(LLMConfig(
                    id=config_id, user_id=principal, name="test", provider="ollama",
                    models=["demo"], is_default=True,
                ))
                session.add(ConversationFile(
                    id=file_id, user_id=principal, original_name="test.txt", file_type="text/plain",
                    file_size=1, checksum_sha256="0" * 64, storage_path="test.txt",
                ))
            with patch("app.repositories.runtime.RuntimeRepository.save_receipt", side_effect=RuntimeError):
                with pytest.raises(RuntimeError):
                    await submit(command)
            owned = select(Conversation).where(Conversation.user_id == principal)
            async with sessions.begin() as session:
                assert await session.scalar(owned) is None
                assert (await session.get(ConversationFile, file_id)).bind_status == "pending"
                assert await session.scalar(select(Turn).where(Turn.user_id == principal)) is None

            first, replay = await asyncio.gather(submit(command), submit(command))
            assert first == replay
            conflict = new_chat(content="different").model_copy(update={"command_id": command.command_id})
            with pytest.raises(InvalidTransition, match="idempotency_conflict"):
                await submit(conflict)
            async with sessions.begin() as session:
                conversation = (await session.scalars(owned)).one()
                assert conversation.id == first.conversation_id
                turn = (await session.scalars(select(Turn).where(Turn.user_id == principal))).one()
                assert turn.id == first.turn_id and turn.input["model"] == "demo"
                assert turn.input["llm_config_id"] == str(config_id)
                assert turn.input_message_id == conversation.active_leaf_message_id
                assert (await session.get(Run, first.root_run_id)).status == "pending"
                assert await session.get(RuntimeOutbox, first.turn_id) is not None
                message = await session.get(Message, turn.input_message_id)
                assert message.content_parts[-1]["file_id"] == str(file_id)
                assert (await session.get(ConversationFile, file_id)).conversation_id == conversation.id
        finally:
            async with sessions.begin() as session:
                await session.execute(delete(User).where(User.id == principal))
            await engine.dispose()

    asyncio.run(scenario())