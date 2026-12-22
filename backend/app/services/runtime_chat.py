"""Single-model graph for a leased Runtime chat turn."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import timedelta
from time import monotonic_ns
from typing import TYPE_CHECKING, TypedDict
from uuid import UUID, uuid4

from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.protocol.common import ErrorDetail, Usage
from app.protocol.events import AttemptResult, RunChange, StepIdentity, TurnResult
from app.repositories.runtime import CHAT_MODEL_CALL_KEY, RuntimeRepository, WorkerLease
from app.services.llm_client import LLMClient, LLMCompletion, LLMStreamChunk

if TYPE_CHECKING:
    from psycopg import AsyncConnection


class ChatInput(TypedDict):
    turn_id: str


class ChatOutput(TypedDict):
    answer: str


class ChatState(ChatInput, ChatOutput):
    pass


async def _stream_batches(source: AsyncIterator[LLMStreamChunk]):
    loop = asyncio.get_running_loop()
    batch: list[LLMStreamChunk] = []
    started = thinking = False
    deadline = 0.0
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(source))
            if batch:
                remaining = deadline - loop.time()
                if remaining <= 0 or not (await asyncio.wait({pending}, timeout=remaining))[0]:
                    yield batch
                    batch = []
                    continue
            try:
                chunk = await pending
            except StopAsyncIteration:
                if batch:
                    yield batch
                return
            except Exception:
                if batch:
                    yield batch
                raise
            finally:
                pending = None
            if not batch:
                deadline = loop.time() + 0.05
            batch.append(chunk)
            signal = chunk.reasoning_delta or chunk.reasoning_summary_delta or chunk.display_reasoning_delta
            if (not started and chunk.content_delta) or (not thinking and signal) or len(batch) >= 64:
                started = started or bool(chunk.content_delta)
                thinking = thinking or bool(signal)
                yield batch
                batch = []
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        if hasattr(source, "aclose"):
            await source.aclose()


def _usage(completion: LLMCompletion) -> Usage:
    def count(key: str, fallback: str) -> int | None:
        value = completion.token_usage.get(key, completion.token_usage.get(fallback))
        return value if type(value) is int and value >= 0 else None

    inputs = count("input_tokens", "prompt_tokens")
    outputs = count("output_tokens", "completion_tokens")
    return Usage(
        input_tokens=inputs, output_tokens=outputs,
        complete=inputs is not None and outputs is not None,
    )


def _chat_graph(model, saver):
    graph = StateGraph(ChatState, input_schema=ChatInput, output_schema=ChatOutput)
    graph.add_node("model", model)
    graph.add_edge(START, "model")
    graph.add_edge("model", END)
    return graph.compile(checkpointer=saver)


async def run_chat_graph(
    sessions: async_sessionmaker[AsyncSession],
    user_id: UUID,
    lease: WorkerLease,
    *,
    client: LLMClient,
    stream: bool = False,
    checkpoint_connection: "AsyncConnection | None" = None,
) -> LLMCompletion:
    saver = None
    if checkpoint_connection is not None:
        from app.services.runtime_checkpoints import RunSaver

        saver = RunSaver(checkpoint_connection, sessions, user_id, lease)

    async with sessions.begin() as session:
        repo = RuntimeRepository(session, user_id, lease=lease)
        config, messages, selected = await repo.chat_context(lease.turn_id)
        step_id = await repo.create_step(
            lease.turn_id, lease.root_run_id, CHAT_MODEL_CALL_KEY,
            StepIdentity(kind="model", name="chat", iteration=1),
        )
        session.expunge_all()

    completion: LLMCompletion | None = None

    async def model(state: ChatInput) -> ChatOutput:
        nonlocal completion
        if state["turn_id"] != str(lease.turn_id):
            raise ValueError("checkpoint_turn_mismatch")
        async with sessions.begin() as session:
            repo = RuntimeRepository(session, user_id, lease=lease)
            attempt = await repo.start_attempt(lease.turn_id, step_id)

        started = monotonic_ns()

        async def finish(result: AttemptResult) -> None:
            async with sessions.begin() as session:
                repo = RuntimeRepository(session, user_id, lease=lease)
                await repo.finish_chat_attempt(
                    step_id, result, provider=config.provider,
                    content=completion.content if completion is not None else None,
                )

        try:
            if stream:
                parts: list[str] = []
                usage = {}
                finish_reason = None
                thinking = False
                source = client.stream(config=config, messages=messages, model=selected)
                async with aclosing(_stream_batches(source)) as batches:
                    async for batch in batches:
                        for chunk in batch:
                            usage.update(chunk.token_usage)
                            finish_reason = chunk.finish_reason or finish_reason
                        content = "".join(chunk.content_delta for chunk in batch)
                        summary = "".join(chunk.reasoning_summary_delta for chunk in batch)
                        display = ""
                        if config.provider == "deepseek":
                            display = "".join(chunk.display_reasoning_delta for chunk in batch)
                        signal = not thinking and any(chunk.reasoning_delta for chunk in batch)
                        record = not parts and (display or summary or signal)
                        if not record and not content:
                            continue
                        async with sessions.begin() as session:
                            repo = RuntimeRepository(session, user_id, lease=lease)
                            if record:
                                await repo.record_thinking(step_id, config.provider, summary, display)
                                thinking = True
                            if content:
                                await repo.append_chat(step_id, config.provider, content)
                                parts.append(content)
                if config.provider == "deepseek" and not finish_reason:
                    raise ConnectionError("missing_stream_end")
                if finish_reason in {"length", "content_filter", "insufficient_system_resource", "tool_calls"}:
                    raise ValueError("incomplete_model_output")
                completion = LLMCompletion(content="".join(parts), token_usage=usage)
            else:
                completion = await client.generate(config=config, messages=messages, model=selected)
            if not completion.content:
                raise ValueError("empty_model_output")
        except (Exception, asyncio.CancelledError) as exc:
            uncertain = (asyncio.CancelledError, asyncio.TimeoutError, ConnectionError)
            unknown = isinstance(exc, uncertain) or isinstance(exc.__cause__, uncertain)
            await finish(AttemptResult(
                attempt=attempt,
                status="unknown" if unknown else "failed",
                duration_ms=(monotonic_ns() - started) // 1_000_000,
                error=ErrorDetail(
                    code="model_outcome_unknown" if unknown else "model_call_failed",
                    message="Model outcome unknown" if unknown else "Model call failed",
                    retryable=False,
                ),
            ))
            raise
        await finish(AttemptResult(
            attempt=attempt, status="completed", usage=_usage(completion),
            duration_ms=(monotonic_ns() - started) // 1_000_000,
        ))
        return {"answer": completion.content}

    await _chat_graph(model, saver).ainvoke(
        {"turn_id": str(lease.turn_id)},
        config={"configurable": {"thread_id": str(lease.root_run_id)}},
        durability="sync" if saver else None,
    )
    if completion is None:
        raise RuntimeError("missing_chat_completion")
    return completion


async def _restore_answer(saver, ref: dict[str, str], turn_id: UUID, answer: str) -> bool:
    async def no_replay(state: ChatInput) -> ChatOutput:
        raise RuntimeError("model_replay_forbidden")

    graph = _chat_graph(no_replay, saver)
    config = {"configurable": ref}
    state = await graph.aget_state(config)
    if state.values.get("turn_id") != str(turn_id):
        return False
    if "answer" not in state.values and state.next == ("model",):
        updated = await graph.aupdate_state(config, {"answer": answer}, as_node="model")
        state = await graph.aget_state(updated)
    return (
        not state.next and state.values.get("turn_id") == str(turn_id)
        and state.values.get("answer") == answer
    )


async def recover_chat_graph(
    sessions: async_sessionmaker[AsyncSession],
    user_id: UUID,
    turn_id: UUID,
    *,
    agent_id: str,
    agent_revision: str,
    checkpoint_connection: "AsyncConnection",
    lease: WorkerLease | None = None,
) -> str | None:
    from app.services.runtime_checkpoints import RunSaver

    async with sessions.begin() as session:
        if lease is None:
            lease = await RuntimeRepository(session, user_id).claim_chat_recovery(
                turn_id, uuid4(), timedelta(seconds=30), agent_id=agent_id, agent_revision=agent_revision
            )
            if lease is None:
                return None
        elif lease.turn_id != turn_id:
            raise ValueError("checkpoint_turn_mismatch")
        repo = RuntimeRepository(session, user_id, lease=lease)
        saved = await repo.reconcile_chat_attempt()
        try:
            ref = await repo.checkpoint_ref(turn_id)
        except LookupError:
            ref = None

    result = None
    reason = "chat_result_unverified"
    if saved is not None and ref is not None:
        answer, usage = saved
        saver = RunSaver(checkpoint_connection, sessions, user_id, lease)
        if await _restore_answer(saver, ref, turn_id, answer):
            result = TurnResult(status="completed", revision=lease.revision + 1, usage=usage, warnings=())
            reason = None
    target = "completed" if result else "interrupted"
    change = RunChange.model_validate({
        "from": "running", "to": target, "revision": lease.revision + 1, "reason": reason,
    })
    async with sessions.begin() as session:
        repo = RuntimeRepository(session, user_id, lease=lease)
        await repo.change_run(turn_id, lease.root_run_id, change, result=result)
    return target