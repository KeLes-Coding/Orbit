import asyncio
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Conversation, Message, Run, RuntimeOutbox, Step, StepAttempt, Turn, User
from app.models.conversation_file import ConversationFile
from app.models.llm_config import LLMConfig
from app.protocol.commands import CreateTurn
from app.protocol.lifecycle import InvalidTransition
from app.protocol.snapshots import Budget
from app.repositories.conversation import MessageRepository
from app.repositories.runtime import LeaseLost, RuntimeRepository
from app.services.runtime import accept_turn

URL = os.getenv("ORBIT_TEST_DATABASE_URL")
BUDGET = Budget(
    timeout_ms=1000, max_iterations=3, max_tool_calls=4, max_depth=2,
    max_concurrency=2, max_tokens=1000,
)


def test_reasoning_profiles():
    from app.services.llm.reasoning import apply_reasoning, resolve_reasoning

    options = {"reasoning_profiles": {"local": "deepseek"}, "extra_body": {"thinking": {"type": "disabled"}},
               "generation": {"temperature": 0.2}, "api_key": "not-for-turn"}
    pinned = resolve_reasoning("openai_compatible", "local", options, "max", None)
    assert "not-for-turn" not in str(pinned)
    actual = apply_reasoning("openai_compatible", options, pinned)
    assert actual["generation"] == {"temperature": 0.2, "reasoning_effort": "max"}
    assert actual["extra_body"]["thinking"] == {"type": "enabled"}
    assert "reasoning_profiles" not in actual
    assert options["extra_body"]["thinking"] == {"type": "disabled"}
    with pytest.raises(ValueError):
        resolve_reasoning("openai_compatible", "other", options, "max", None)
    with pytest.raises(ValueError):
        resolve_reasoning("deepseek", "deepseek-flash", {}, "budget", 2048)
    assert resolve_reasoning("anthropic", "claude-sonnet-4-5", {}, "budget", 2048)["options"]["generation"]["thinking"]["budget_tokens"] == 2048
    with pytest.raises(ValueError, match="invalid_thinking_budget"):
        resolve_reasoning("anthropic", "claude-sonnet-4-5", {"max_tokens": 2048}, "budget", 2048)
    assert resolve_reasoning("qwen", "qwen3-32b", {}, "off", None)["options"]["extra_body"] == {"enable_thinking": False}
    assert resolve_reasoning("openai", "o3", {}, "medium", None)["options"]["generation"] == {"reasoning_effort": "medium"}
    default = resolve_reasoning("deepseek", "deepseek-flash", {"reasoning_effort": "low"}, None, None)
    assert apply_reasoning("deepseek", {"reasoning_effort": "high"}, default)["generation"] == {"reasoning_effort": "low"}
    with pytest.raises(ValueError, match="reasoning_provider_changed"):
        apply_reasoning("ollama", {}, default)


def new_chat(**fields):
    return CreateTurn.model_validate({
        "version": 1, "command_id": uuid4(), "type": "turn.create",
        "data": {"agent_id": "chat", "trigger": "chat", "input": {
            "operation": "new", "content": "hello", **fields,
        }},
    })


def test_chat_execution_only_exposes_runtime_routes():
    from app.main import app

    paths = app.openapi()["paths"]
    assert any(path.endswith("/runtime/v1/commands") for path in paths)
    assert any(path.endswith("/runtime/v1/turns/{turn_id}/stream") for path in paths)
    chats = [path for path in paths if "/conversations/" in path]
    assert any(path.endswith("/switch") for path in chats)
    assert any(path.endswith("/fork") for path in chats)
    assert not any("stream" in path or path.endswith("/cancel") for path in chats)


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


def test_stream_batch_flushes_while_provider_is_idle():
    from app.services.llm_client import LLMStreamChunk
    from app.services.runtime_chat import _stream_batches

    async def exercise():
        resume = asyncio.Event()

        async def source():
            yield LLMStreamChunk(content_delta="first")
            yield LLMStreamChunk(content_delta="waiting")
            await resume.wait()
            yield LLMStreamChunk(content_delta="last")

        batches = _stream_batches(source())
        assert [part.content_delta for part in await anext(batches)] == ["first"]
        waiting = await asyncio.wait_for(anext(batches), timeout=2)
        assert [part.content_delta for part in waiting] == ["waiting"]
        resume.set()
        assert [part.content_delta async for batch in batches for part in batch] == ["last"]

    asyncio.run(exercise())


async def _checkpoint_roundtrip(sessions, principal, lease, client):
    pytest.importorskip("langgraph.checkpoint.postgres.aio")
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from app.services.runtime_chat import run_chat_graph
    from app.services.runtime_checkpoints import (
        checkpoint_connection,
        load_chat_checkpoint,
        setup_checkpoints,
    )

    assert URL
    await setup_checkpoints(URL)
    thread = {"thread_id": str(lease.root_run_id), "checkpoint_ns": ""}
    try:
        async with checkpoint_connection(URL) as connection:
            answer = await run_chat_graph(
                sessions, principal, lease, client=client, checkpoint_connection=connection
            )
        async with checkpoint_connection(URL) as connection:
            saver = AsyncPostgresSaver(connection)
            orphan = empty_checkpoint()
            await saver.aput({"configurable": thread}, orphan, {}, {})
            latest = await saver.aget({"configurable": thread})
            assert latest and latest["id"] == orphan["id"]
            with pytest.raises(LookupError, match="turn_not_found"):
                await load_chat_checkpoint(connection, sessions, uuid4(), lease.turn_id)
            saved = await load_chat_checkpoint(connection, sessions, principal, lease.turn_id)
            assert saved["id"] != orphan["id"]
            assert saved["channel_values"]["answer"] == answer.content == "answer"
            assert saved["channel_values"]["turn_id"] == str(lease.turn_id)
            async with sessions.begin() as session:
                ref = await RuntimeRepository(session, principal).checkpoint_ref(lease.turn_id)
                assert ref == {**thread, "checkpoint_id": saved["id"]}
    finally:
        async with checkpoint_connection(URL) as connection:
            await AsyncPostgresSaver(connection).adelete_thread(thread["thread_id"])
    async with checkpoint_connection(URL) as connection:
        with pytest.raises(LookupError, match="checkpoint_not_found"):
            await load_chat_checkpoint(connection, sessions, principal, lease.turn_id)


async def _recover_after_output(sessions, principal, lease, client, outcome):
    pytest.importorskip("langgraph.checkpoint.postgres.aio")
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from app.services.runtime_chat import recover_chat_graph, run_chat_graph
    from app.services.runtime_checkpoints import (
        RunSaver, checkpoint_connection, load_chat_checkpoint, setup_checkpoints,
    )

    assert URL
    await setup_checkpoints(URL)
    original = RunSaver.aput

    async def crash(saver, config, checkpoint, metadata, new_versions):
        if "answer" in checkpoint["channel_values"]:
            raise RuntimeError("lost final checkpoint")
        return await original(saver, config, checkpoint, metadata, new_versions)

    async def recover(connection):
        return await recover_chat_graph(
            sessions, principal, lease.turn_id, agent_id="chat", agent_revision="v1",
            checkpoint_connection=connection,
        )

    try:
        async with checkpoint_connection(URL) as connection:
            if outcome == "recover":
                with patch.object(RunSaver, "aput", crash), pytest.raises(RuntimeError, match="lost final"):
                    await run_chat_graph(sessions, principal, lease, client=client, checkpoint_connection=connection)
            elif outcome == "unsealed":
                with patch.object(RuntimeRepository, "finish_attempt", side_effect=RuntimeError("abort")):
                    with pytest.raises(RuntimeError, match="abort"):
                        await run_chat_graph(sessions, principal, lease, client=client, checkpoint_connection=connection)
            else:
                await run_chat_graph(sessions, principal, lease, client=client, checkpoint_connection=connection)
            assert await recover(connection) is None
            saved = await load_chat_checkpoint(connection, sessions, principal, lease.turn_id)
            assert ("answer" in saved["channel_values"]) == (outcome in ("conflict", "already_saved"))
        async with sessions.begin() as session:
            turn = await session.get(Turn, lease.turn_id)
            turn.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            if outcome == "conflict":
                output = await session.scalar(select(Message).where(Message.parent_message_id == turn.input_message_id))
                output.content = "different"
        interrupted = outcome in ("unsealed", "conflict")
        async with checkpoint_connection(URL) as connection:
            assert await recover(connection) == ("interrupted" if interrupted else "completed")
            assert await recover(connection) is None
            after = await load_chat_checkpoint(connection, sessions, principal, lease.turn_id)
            assert (after["id"] != saved["id"]) == (outcome == "recover")
            if not interrupted:
                assert after["channel_values"]["answer"] == "answer"
        async with sessions.begin() as session:
            turn = await session.get(Turn, lease.turn_id)
            assert turn.lease_generation == 2 and turn.lease_owner is None
            page = await RuntimeRepository(session, principal).events(lease.turn_id, after=0, limit=20)
            kinds = [event.type for event in page.items]
            assert kinds.count("attempt.started") == kinds.count("attempt.finished") == 1
            assert kinds.count("message.finalized") == (0 if outcome == "unsealed" else 1)
            if interrupted:
                root = await session.get(Run, lease.root_run_id)
                assert root.status == "interrupted" and turn.closed_at is None
                assert "turn.closed" not in kinds
                if outcome == "unsealed":
                    assert page.items[kinds.index("attempt.finished")].data.status == "unknown"
            else:
                assert turn.result["usage"]["output_tokens"] == 2 and kinds.count("turn.closed") == 1
                outputs = await session.scalars(select(Message).where(Message.parent_message_id == turn.input_message_id))
                assert outputs.one().content == "answer"
        client.generate.assert_awaited_once()
    finally:
        async with checkpoint_connection(URL) as connection:
            await AsyncPostgresSaver(connection).adelete_thread(str(lease.root_run_id))


@pytest.mark.skipif(not URL, reason="requires migrated ORBIT_TEST_DATABASE_URL")
@pytest.mark.parametrize("case", ["expired", "locked", "concurrent"])
def test_chat_dispatch_contention(case):
    pytest.importorskip("langgraph.checkpoint.postgres")
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from app.services.llm_client import LLMStreamChunk
    from app.services.runtime_checkpoints import checkpoint_connection, setup_checkpoints
    from app.services.runtime_dispatch import dispatch_chat

    async def scenario():
        assert URL
        await setup_checkpoints(URL)
        engine = create_async_engine(URL, pool_size=6, max_overflow=0)
        sessions = async_sessionmaker(engine)
        principal = uuid4()
        receipts = []
        calls = []

        class Client:
            async def stream(self, **kwargs):
                calls.append(kwargs["messages"][-1].id)
                yield LLMStreamChunk(content_delta="answer", finish_reason="stop")

        async def dispatch():
            return await dispatch_chat(sessions, URL, Client())

        try:
            async with sessions.begin() as session:
                assert not await session.scalar(select(Turn.id).where(Turn.closed_at.is_(None)))
                session.add(User(id=principal, email=f"{principal}@example.org", password_hash="test"))
                await session.flush()
                session.add(LLMConfig(id=uuid4(), user_id=principal, name="test", provider="ollama",
                                      models=["original"], is_default=True))
            count = {"expired": 1, "locked": 2, "concurrent": 8}[case]
            for _ in range(count):
                receipts.append(await accept_turn(
                    sessions, principal, new_chat(), authorize=AsyncMock(), agent_revision="v1", budget=BUDGET,
                ))
            first = receipts[0].turn_id
            if case == "expired":
                async with sessions.begin() as session:
                    lease = await RuntimeRepository(session, principal).claim_root(
                        uuid4(), timedelta(seconds=30), agent_id="chat", agent_revision="v1", turn_id=first,
                    )
                    assert lease and lease.generation == 1
                async with sessions.begin() as session:
                    turn = await session.get(Turn, first)
                    turn.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                assert await dispatch()
            elif case == "locked":
                async with sessions.begin() as session:
                    await session.get(Turn, first, with_for_update=True)
                    assert await asyncio.wait_for(dispatch(), timeout=10)
                    assert not await session.scalar(select(Step.id).where(Step.run_id == receipts[0].root_run_id))
                assert await dispatch()
            else:
                results = await asyncio.gather(*(dispatch() for _ in range(count + 4)), return_exceptions=True)
                assert results.count(True) == count and results.count(False) == 4, results
            assert len(calls) == len(set(calls)) == count
            async with sessions.begin() as session:
                repo = RuntimeRepository(session, principal)
                for receipt in receipts:
                    view = await repo.snapshot(receipt.turn_id)
                    assert view.status == "completed" and view.messages[0].content == "answer"
                    assert len(view.steps) == len(view.steps[0].attempts) == 1
        finally:
            async with checkpoint_connection(URL) as connection:
                saver = AsyncPostgresSaver(connection)
                for receipt in receipts:
                    await saver.adelete_thread(str(receipt.root_run_id))
            async with sessions.begin() as session:
                await session.execute(delete(User).where(User.id == principal))
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.skipif(not URL, reason="requires migrated ORBIT_TEST_DATABASE_URL")
@pytest.mark.parametrize("outcome", [
    "completed", "failed", "unknown", "checkpoint", "rollback",
    "recover", "already_saved", "unsealed", "conflict", "dispatch", "stop", "disconnect", "missing_end",
])
def test_chat_graph_uses_leased_input_and_pinned_model(outcome):
    pytest.importorskip("langgraph.graph")
    from app.services.llm_client import LLMClient, LLMClientError, LLMCompletion
    from app.services.runtime_chat import run_chat_graph

    async def scenario():
        assert URL
        engine = create_async_engine(URL, pool_size=1, max_overflow=0)
        sessions = async_sessionmaker(engine)
        principal, config_id = uuid4(), uuid4()
        try:
            async with sessions.begin() as session:
                session.add(User(id=principal, email=f"{principal}@example.org", password_hash="test"))
                await session.flush()
                session.add(LLMConfig(
                    id=config_id, user_id=principal, name="test", provider="deepseek" if outcome == "missing_end" else "ollama",
                    provider_options={"reasoning_profiles": {"original": "deepseek"}} if outcome == "missing_end" else {},
                    models=["original"], is_default=True,
                ))
            receipt = await accept_turn(
                sessions, principal, new_chat(reasoning="high") if outcome == "missing_end" else new_chat(),
                authorize=AsyncMock(), agent_revision="v1", budget=BUDGET
            )
            if outcome in ("dispatch", "stop", "disconnect", "missing_end"):
                from app.repositories.conversation import ConversationRepository

                async with sessions.begin() as session:
                    conversations = ConversationRepository(session)
                    if outcome == "missing_end":
                        config = await session.get(LLMConfig, config_id)
                        config.provider_options = {"extra_body": {"thinking": {"type": "disabled"}}}
                    assert (await conversations.list_active(principal))[0].has_active_run
                    detail = await conversations.get_active(user_id=principal, conversation_id=receipt.conversation_id)
                    assert detail is not None and detail.has_active_run
                pytest.importorskip("langgraph.checkpoint.postgres")
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                from app.protocol.commands import CancelTurn
                from app.services.runtime_checkpoints import checkpoint_connection, setup_checkpoints
                from app.services.runtime_dispatch import dispatch_chat

                await setup_checkpoints(URL)
                client = AsyncMock(spec=LLMClient)
                threads = [receipt.root_run_id]

                async def stream(**kwargs):
                    from app.services.llm_client import LLMStreamChunk

                    if outcome == "missing_end":
                        options = kwargs["config"].provider_options
                        assert options["generation"]["reasoning_effort"] == "high"
                        assert options["extra_body"]["thinking"]["type"] == "enabled"
                    yield LLMStreamChunk(reasoning_delta="private", display_reasoning_delta="display one")
                    yield LLMStreamChunk(display_reasoning_delta=" two")
                    async with sessions.begin() as session:
                        thinking = await RuntimeRepository(session, principal).snapshot(receipt.turn_id)
                        assert thinking.messages[0].content == thinking.messages[0].reasoning_summary == ""
                        assert thinking.messages[0].status == "streaming"
                    yield LLMStreamChunk(reasoning_summary_delta="Public ")
                    yield LLMStreamChunk(reasoning_summary_delta="summary")
                    yield LLMStreamChunk(content_delta="ans")
                    async with sessions.begin() as session:
                        partial = await RuntimeRepository(session, principal).snapshot(receipt.turn_id)
                        assert partial.messages[0].content == "ans" and partial.messages[0].status == "streaming"
                    if outcome == "disconnect":
                        yield LLMStreamChunk(content_delta="w")
                        raise ConnectionError("private upstream error")
                    if outcome == "missing_end":
                        return
                    if outcome == "stop":
                        async with sessions.begin() as session:
                            await RuntimeRepository(session, principal).cancel_chat(CancelTurn.model_validate({
                                "version": 1, "command_id": uuid4(), "type": "turn.cancel",
                                "turn_id": receipt.turn_id, "expected_revision": 2, "data": {"reason": "stop"},
                            }))
                    yield LLMStreamChunk(content_delta="w")
                    yield LLMStreamChunk(content_delta="e")
                    yield LLMStreamChunk(content_delta="r", finish_reason="stop")
                    yield LLMStreamChunk(token_usage={"prompt_tokens": 4, "completion_tokens": 2})

                client.stream.side_effect = stream
                try:
                    for operation in ("new", "regenerate", "send"):
                        if operation != "new":
                            question = {"operation": operation, "conversation_id": receipt.conversation_id,
                                        "expected_path_revision": revision}
                            if operation == "regenerate":
                                question["source_message_id"] = output_id
                            else:
                                question.update(parent_message_id=output_id, content="next")
                            payload = new_chat().model_dump()
                            payload["data"]["input"] = question
                            receipt = await accept_turn(sessions, principal, CreateTurn.model_validate(payload),
                                                        authorize=AsyncMock(), agent_revision="v1", budget=BUDGET)
                            threads.append(receipt.root_run_id)
                        await dispatch_chat(sessions, URL, client)
                        async with sessions.begin() as session:
                            view = await RuntimeRepository(session, principal).snapshot(receipt.turn_id)
                            assert not (await ConversationRepository(session).list_active(principal))[0].has_active_run
                            page = await RuntimeRepository(session, principal).events(receipt.turn_id, after=0, limit=100)
                            deltas = [event.data for event in page.items if event.type == "message.delta"]
                            assert all(delta.message_id == view.messages[0].message_id for delta in deltas)
                            assert "".join(delta.delta for delta in deltas if delta.channel == "content") == view.messages[0].content
                            assert "".join(delta.delta for delta in deltas if delta.channel == "reasoning_summary") == "Public summary"
                            assert view.messages[0].reasoning_summary == "Public summary"
                            stored = await session.get(Message, view.messages[0].message_id)
                            assert stored.response_metadata["thinking_ms"] >= 0
                            assert stored.reasoning_content == ("display one two" if outcome == "missing_end" else "")
                            assert "display one" not in page.model_dump_json() + view.model_dump_json()
                            assert "private" not in page.model_dump_json() + view.model_dump_json()
                            if outcome in ("disconnect", "missing_end"):
                                expected = "answ" if outcome == "disconnect" else "ans"
                                assert view.status == "failed" and view.messages[0].content == expected
                                assert view.messages[0].status == "partial"
                                assert view.steps[0].attempts[0].status == "unknown"
                                break
                            if outcome == "stop":
                                assert view.status == "cancelled" and view.messages[0].content == "ans"
                                assert view.messages[0].status == "cancelled"
                                assert view.steps[0].attempts[0].status == "unknown"
                                break
                            assert view.status == "completed" and view.messages[0].content == "answer"
                            assert [delta.delta for delta in deltas if delta.channel == "content"] == ["ans", "wer"]
                            assert view.usage.input_tokens == 4 and view.usage.output_tokens == 2
                            output_id = view.messages[0].message_id
                            selected = await session.get(Conversation, receipt.conversation_id)
                            assert selected.active_leaf_message_id == output_id
                            revision = selected.path_revision
                    assert client.stream.call_count == len(threads)
                    if outcome == "dispatch":
                        async with sessions.begin() as session:
                            repo = RuntimeRepository(session, principal)
                            assert await repo.prune_chat_history() == 0
                            expired = await session.get(Turn, receipt.turn_id)
                            expired.closed_at = datetime.now(timezone.utc) - timedelta(days=8)
                            await session.flush()
                            assert await RuntimeRepository(session, uuid4()).prune_chat_history(apply=True) == 0
                            assert await repo.prune_chat_history() == 1
                            assert await repo.checkpoint_ref(receipt.turn_id)
                            assert await repo.prune_chat_history(apply=True) == 1
                            assert await repo.prune_chat_history(apply=True) == 0
                            assert (await repo.snapshot(receipt.turn_id)).messages[0].content == "answer"
                            with pytest.raises(LookupError):
                                await repo.checkpoint_ref(receipt.turn_id)
                        async with checkpoint_connection(URL) as connection:
                            saver = AsyncPostgresSaver(connection)
                            assert await saver.aget_tuple({"configurable": {"thread_id": str(threads[-1])}}) is None
                            assert await saver.aget_tuple({"configurable": {"thread_id": str(threads[0])}})
                finally:
                    async with checkpoint_connection(URL) as connection:
                        for thread in threads:
                            await AsyncPostgresSaver(connection).adelete_thread(str(thread))
                return
            async with sessions.begin() as session:
                repo = RuntimeRepository(session, principal)
                lease = await repo.claim_root(
                    uuid4(), timedelta(seconds=30), agent_id="chat", agent_revision="v1"
                )
                assert lease and lease.root_run_id == receipt.root_run_id
                config = await session.get(LLMConfig, config_id)
                config.models = ["different", "original"]
                conversation = await session.get(Conversation, receipt.conversation_id)
                other = await MessageRepository(session).create_user_message(
                    conversation_id=conversation.id, content="other branch"
                )
                other_id = other.id
                if outcome not in ("completed", "rollback"):
                    conversation.active_leaf_message_id = other_id

            client = AsyncMock(spec=LLMClient)
            with pytest.raises(LeaseLost):
                await run_chat_graph(sessions, principal, replace(lease, generation=0), client=client)
            with pytest.raises(LookupError, match="turn_not_found"):
                await run_chat_graph(sessions, uuid4(), lease, client=client)
            client.generate.assert_not_awaited()

            async def generate(*, config, messages, model):
                assert engine.sync_engine.pool.checkedout() == 0
                assert config.id == config_id and model == "original"
                assert [message.content for message in messages] == ["hello"]
                async with sessions.begin() as session:
                    status = await session.scalar(
                        select(StepAttempt.status).join(Step).where(Step.run_id == lease.root_run_id)
                    )
                    assert status == "running"
                if outcome == "failed":
                    raise LLMClientError("private provider details")
                if outcome == "unknown":
                    raise LLMClientError("private provider details") from asyncio.TimeoutError()
                return LLMCompletion(
                    content="answer", token_usage={"output_tokens": 2},
                    reasoning_content="private reasoning", response_metadata={"raw": "private provider details"},
                )

            client.generate.side_effect = generate
            if outcome in ("recover", "already_saved", "unsealed", "conflict"):
                await _recover_after_output(sessions, principal, lease, client, outcome)
                return
            if outcome == "rollback":
                with patch.object(RuntimeRepository, "finish_attempt", side_effect=RuntimeError("abort")):
                    with pytest.raises(RuntimeError, match="abort"):
                        await run_chat_graph(sessions, principal, lease, client=client)
                async with sessions.begin() as session:
                    turn = await session.get(Turn, receipt.turn_id)
                    parent = await session.get(Message, turn.input_message_id)
                    conversation = await session.get(Conversation, receipt.conversation_id)
                    assert conversation.active_leaf_message_id == parent.id
                    assert parent.active_child_message_id is None
                    assert await session.scalar(select(Message.id).where(
                        Message.conversation_id == conversation.id, Message.role == "assistant"
                    )) is None
                    attempt = await session.scalar(
                        select(StepAttempt).join(Step).where(Step.run_id == lease.root_run_id)
                    )
                    assert attempt.status == "running" and attempt.result_ref is None
                    page = await RuntimeRepository(session, principal).events(lease.turn_id, after=3, limit=10)
                    assert [event.type for event in page.items] == [
                        "step.created", "step.status_changed", "attempt.started",
                    ]
                client.generate.assert_awaited_once()
                return
            if outcome == "checkpoint":
                await _checkpoint_roundtrip(sessions, principal, lease, client)
            elif outcome == "completed":
                answer = await run_chat_graph(sessions, principal, lease, client=client)
                assert answer.content == "answer" and answer.token_usage == {"output_tokens": 2}
            else:
                with pytest.raises(LLMClientError):
                    await run_chat_graph(sessions, principal, lease, client=client)
            with pytest.raises(InvalidTransition):
                await run_chat_graph(sessions, principal, lease, client=client)
            async with sessions.begin() as session:
                step = (await session.scalars(select(Step).where(Step.run_id == lease.root_run_id))).one()
                assert step.call_key == "chat:model:1"
                expected = "completed" if outcome == "checkpoint" else outcome
                assert step.status == ("completed" if expected == "completed" else "failed")
                attempts = await session.scalars(select(StepAttempt).where(StepAttempt.step_id == step.id))
                attempt = attempts.one()
                assert attempt.status == expected and attempt.duration_ms >= 0
                if expected == "completed":
                    assert attempt.usage == {"input_tokens": None, "output_tokens": 2, "complete": False}
                else:
                    assert attempt.error["retryable"] is False
                    assert "private provider details" not in str(attempt.error)
                page = await RuntimeRepository(session, principal).events(lease.turn_id, after=3, limit=10)
                assert "private provider details" not in str(page.items)
                assert [event.type for event in page.items] == [
                    "step.created", "step.status_changed", "attempt.started",
                    "message.created", "message.finalized",
                    "attempt.finished", "step.status_changed",
                ]
                turn = await session.get(Turn, receipt.turn_id)
                conversation = await session.get(Conversation, turn.conversation_id)
                parent = await session.get(Message, turn.input_message_id)
                outputs = await session.scalars(select(Message).where(Message.parent_message_id == parent.id))
                output = outputs.one()
                assert output.role == "assistant" and output.status == step.status
                assert output.model == "original" and output.provider == "ollama"
                assert output.llm_config_id == config_id and not output.reasoning_content
                assert page.items[3].data.message_id == page.items[4].data.message_id == output.id
                assert page.items[4].data.content_ref == f"message:{output.id}"
                reader = RuntimeRepository(session, principal)
                snapshot = await reader.snapshot(turn.id)
                assert snapshot.through_seq == page.next_after and snapshot.status == "running"
                assert snapshot.steps[0].attempts[0].status == expected
                assert [item.message_id for item in snapshot.messages] == [output.id]
                assert snapshot.messages[0].content == output.content
                assert "private" not in snapshot.model_dump_json()
                summaries = await reader.active_turns(conversation.id)
                assert len(summaries) == 1 and summaries[0].output_message_ids == (output.id,)
                assert summaries[0].input_message_id == parent.id
                with pytest.raises(LookupError):
                    await RuntimeRepository(session, uuid4()).snapshot(turn.id)
                with pytest.raises(LookupError):
                    await RuntimeRepository(session, uuid4()).active_turns(conversation.id)
                assert "private provider details" not in str(output.response_metadata)
                if expected == "completed":
                    assert output.content == "answer" and output.token_usage == attempt.usage
                    assert attempt.result_ref == page.items[4].data.content_ref
                else:
                    assert not output.content and attempt.result_ref is None
                if outcome == "completed":
                    assert conversation.active_leaf_message_id == parent.active_child_message_id == output.id
                else:
                    assert conversation.active_leaf_message_id == other_id
                    assert parent.active_child_message_id is None
                config = await session.get(LLMConfig, config_id)
                config.models = ["different"]
            with pytest.raises(InvalidTransition, match="model_unavailable"):
                await run_chat_graph(sessions, principal, lease, client=client)
            async with sessions.begin() as session:
                config = await session.get(LLMConfig, config_id)
                config.models = ["original"]
                turn = await session.get(Turn, receipt.turn_id)
                turn.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            async with sessions.begin() as session:
                takeover = await RuntimeRepository(session, principal).claim_root(
                    uuid4(), timedelta(seconds=30), agent_id="chat", agent_revision="v1"
                )
                assert takeover is None
                repo = RuntimeRepository(session, principal)
                recovery = await repo.claim_chat_recovery(
                    lease.turn_id, uuid4(), timedelta(seconds=30), agent_id="chat", agent_revision="v2"
                )
                assert recovery is None
                recovery = await repo.claim_chat_recovery(
                    lease.turn_id, uuid4(), timedelta(seconds=30), agent_id="chat", agent_revision="v1"
                )
                assert recovery and recovery.generation == 2
                saved = await RuntimeRepository(session, principal, lease=recovery).reconcile_chat_attempt()
                if expected == "completed":
                    assert saved and saved[0] == "answer" and saved[1].output_tokens == 2
                else:
                    assert saved is None
            client.generate.assert_awaited_once()
        finally:
            async with sessions.begin() as session:
                await session.execute(delete(User).where(User.id == principal))
            await engine.dispose()

    asyncio.run(scenario())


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
                revision = conversation.path_revision
            from fastapi import FastAPI
            from httpx import ASGITransport, AsyncClient

            from app.api.v1 import runtime

            app = FastAPI()
            app.include_router(runtime.router)
            app.dependency_overrides[runtime.principal_id] = lambda: principal
            endpoint = "/runtime/v1/commands"
            with patch.object(runtime, "AsyncSessionLocal", sessions):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    edit = new_chat(operation="edit", conversation_id=conversation.id,
                                    source_message_id=message.id, expected_path_revision=revision,
                                    content="edited").model_dump(mode="json")
                    response = await client.post(endpoint, json=edit)
                    assert response.status_code == 202, response.text
                    assert (await client.post(endpoint, json=edit)).json() == response.json()
                    stale = dict(edit, command_id=str(uuid4()))
                    assert (await client.post(endpoint, json=stale)).status_code == 202
                    async with sessions.begin() as session:
                        current = await session.get(Conversation, conversation.id)
                        assert current.path_revision == revision + 1
                        selected = await session.get(Message, current.active_leaf_message_id)
                        assert selected.source_message_id == message.id
                        selected_turn = await session.scalar(select(Turn.id).where(Turn.input_message_id == selected.id))
                        assert str(selected_turn) == response.json()["turn_id"]
                    cancel = {"version": 1, "type": "turn.cancel", "command_id": str(uuid4()),
                              "turn_id": response.json()["turn_id"], "expected_revision": 2,
                              "data": {"reason": "stop"}}
                    conflict = await client.post(endpoint, json=cancel)
                    assert conflict.status_code == 409 and conflict.json()["details"]["revision"] == 1
                    cancel["expected_revision"] = 1
                    stopped = await client.post(endpoint, json=cancel)
                    assert stopped.status_code == 202, stopped.text
                    assert (await client.post(endpoint, json=cancel)).json() == stopped.json()
                    assert (await client.get("/runtime/v1/turns/" + cancel["turn_id"])).json()["status"] == "cancelled"
        finally:
            async with sessions.begin() as session:
                await session.execute(delete(User).where(User.id == principal))
            await engine.dispose()

    asyncio.run(scenario())