"""Transactional Runtime v1 storage. The caller owns the transaction and authorization."""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid4

from pydantic import TypeAdapter
from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Conversation,
    LLMConfig,
    Message,
    Run,
    RuntimeEvent,
    RuntimeOutbox,
    RuntimeReceipt,
    Step,
    StepAttempt,
    Turn,
)
from app.models.runtime import CheckpointRef, RuntimeOutput
from app.protocol.commands import CancelTurn, Command, CommandReceipt, CreateTurn, ModelSelection, validate_control
from app.protocol.common import (
    AttemptStatus,
    ErrorDetail,
    FailurePolicy,
    ProtocolModel,
    RunStatus,
    StepKind,
    StepStatus,
    Usage,
)
from app.protocol.events import (
    AttemptResult,
    AttemptStart,
    Event,
    EventPage,
    FinalMessage,
    MessageIdentity,
    RunChange,
    RunIdentity,
    StepChange,
    StepIdentity,
    TextDelta,
    TurnResult,
    TurnStart,
)
from app.protocol.lifecycle import (
    RUN_TRANSITIONS,
    STEP_TRANSITIONS,
    ChildRun,
    InvalidTransition,
    RunFacts,
    validate_run_transition,
    validate_step_transition,
)
from app.protocol.snapshots import (
    ActiveTurnSummary, Budget, MessageSnapshot, RunningAttempt, RunSnapshot, StepSnapshot, TurnSnapshot,
)
from app.repositories.conversation import ConversationRepository, MessageRepository
from app.repositories.llm_config import LLMConfigRepository
from app.services.llm.reasoning import apply_reasoning

EVENT = TypeAdapter(Event)
CHAT_MODEL_CALL_KEY = "chat:model:1"


def _digest(command: Command) -> str:
    payload = command.model_dump(mode="json")
    if payload["type"] == "turn.create" and payload["data"]["trigger"] == "chat":
        question = payload["data"]["input"]
        for key in ("reasoning", "thinking_budget"):
            if question.get(key) is None:
                question.pop(key, None)
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class WorkerLease:
    turn_id: UUID
    root_run_id: UUID
    owner: UUID
    generation: int
    revision: int


class LeaseLost(InvalidTransition):
    pass


class RuntimeRepository:
    def __init__(self, session: AsyncSession, user_id: UUID, *, lease: WorkerLease | None = None) -> None:
        self.session = session
        self.user_id = user_id
        self.lease = lease

    async def lock_command(self, command: Command) -> CommandReceipt | None:
        # Serialize even the first submission, before a receipt or conversation exists.
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"runtime:{self.user_id}:{command.command_id}"},
        )
        row = await self.session.get(RuntimeReceipt, (self.user_id, command.command_id))
        if row is None:
            return None
        if row.request_digest != _digest(command):
            raise InvalidTransition("idempotency_conflict")
        return CommandReceipt.model_validate(row.response)

    async def save_receipt(self, command: Command, turn_id: UUID) -> CommandReceipt:
        turn = await self._turn(turn_id, read=True)
        receipt = CommandReceipt(
            command_id=command.command_id,
            turn_id=turn.id,
            root_run_id=turn.root_run_id,
            conversation_id=turn.conversation_id,
            revision=turn.revision,
            accepted_at=datetime.now(timezone.utc),
        )
        self.session.add(
            RuntimeReceipt(
                principal_id=self.user_id,
                command_id=command.command_id,
                turn_id=turn.id,
                request_digest=_digest(command),
                response=receipt.model_dump(mode="json"),
                accepted_at=receipt.accepted_at,
            )
        )
        await self.session.flush()
        return receipt

    async def _turn(self, turn_id: UUID, *, read: bool = False, cancel: bool = False) -> Turn:
        statement = (
            select(Turn)
            .where(Turn.id == turn_id, Turn.user_id == self.user_id)
            .with_for_update(read=read)
            .execution_options(populate_existing=True)
        )
        turn = await self.session.scalar(statement)
        if turn is None:
            raise LookupError("turn_not_found")
        if not read and self.lease is not None:
            if (
                self.lease.turn_id != turn.id
                or self.lease.owner != turn.lease_owner
                or self.lease.generation != turn.lease_generation
                or turn.lease_expires_at is None
                or turn.lease_expires_at <= await self.session.scalar(select(func.clock_timestamp()))
            ):
                raise LeaseLost("lease_lost")
        elif not read and turn.lease_owner is not None and not cancel:
            raise LeaseLost("lease_required")
        if not read and turn.closed_at is not None:
            raise InvalidTransition("turn_closed")
        return turn

    async def _run(self, turn: Turn, run_id: UUID) -> Run:
        run = await self.session.scalar(
            select(Run)
            .where(Run.id == run_id, Run.turn_id == turn.id)
            .execution_options(populate_existing=True)
        )
        if run is None:
            raise LookupError("run_not_found")
        return run

    async def _step(self, turn: Turn, step_id: UUID) -> Step:
        step = await self.session.scalar(
            select(Step)
            .join(Run, Step.run_id == Run.id)
            .where(Step.id == step_id, Run.turn_id == turn.id)
            .execution_options(populate_existing=True)
        )
        if step is None:
            raise LookupError("step_not_found")
        return step

    async def _emit(
        self,
        turn: Turn,
        kind: str,
        data: ProtocolModel,
        run_id: UUID | None = None,
        step_id: UUID | None = None,
    ) -> datetime:
        frame = {
            "version": 1,
            "event_id": uuid4(),
            "turn_id": turn.id,
            "seq": turn.through_seq + 1,
            "occurred_at": datetime.now(timezone.utc),
            "type": kind,
            "data": data,
        }
        if run_id is not None:
            frame["run_id"] = run_id
        if step_id is not None:
            frame["step_id"] = step_id
        event = EVENT.validate_python(frame)
        turn.through_seq = event.seq
        frame["data"] = event.data.model_dump(mode="json", exclude_unset=True)
        self.session.add(RuntimeEvent(**frame))
        await self.session.flush()
        return event.occurred_at

    async def create_turn(
        self,
        command: CreateTurn,
        *,
        agent_revision: str,
        budget: Budget,
        conversation_id: UUID | None = None,
        input_message_id: UUID | None = None,
        model_selection: ModelSelection | None = None,
        path_revision: int | None = None,
    ) -> CommandReceipt:
        existing = await self.lock_command(command)
        if existing is not None:
            return existing
        request = command.data
        if request.trigger == "chat":
            anchor = getattr(request.input, "conversation_id", conversation_id)
            if not conversation_id or not input_message_id or anchor != conversation_id:
                raise ValueError("chat requires a resolved input path")
        if conversation_id is not None:
            conversation = await self.session.scalar(
                select(Conversation.id).where(
                    Conversation.id == conversation_id,
                    Conversation.user_id == self.user_id,
                    Conversation.archived_at.is_(None),
                )
            )
            if conversation is None:
                raise LookupError("conversation_not_found")
        if input_message_id is not None and not await self.session.scalar(
            select(Message.id).where(
                Message.id == input_message_id,
                Message.conversation_id == conversation_id,
            )
        ):
            raise LookupError("message_not_found")
        identity = RunIdentity(
            agent_id=request.agent_id,
            agent_revision=agent_revision,
            parent_run_id=None,
            parent_step_id=None,
        )
        turn_input = request.model_dump(mode="json")["input"]
        if model_selection is not None:
            if request.trigger != "chat" or not model_selection.llm_config_id or not model_selection.model:
                raise ValueError("invalid chat model selection")
            turn_input.update(model_selection.model_dump(mode="json"))
            turn_input.setdefault("chat_mode", "chat")
            turn_input["selected_path_revision"] = path_revision
        turn = Turn(
            id=uuid4(),
            user_id=self.user_id,
            root_run_id=uuid4(),
            conversation_id=conversation_id,
            input_message_id=input_message_id,
            trigger=request.trigger,
            input=turn_input,
            budget=budget.model_dump(mode="json"),
        )
        self.session.add(turn)
        await self.session.flush()
        await self._emit(
            turn,
            "turn.created",
            TurnStart(
                root_run_id=turn.root_run_id,
                conversation_id=conversation_id,
                trigger=request.trigger,
                revision=1,
            ),
        )
        await self._insert_run(turn, turn.root_run_id, identity)
        self.session.add(RuntimeOutbox(turn_id=turn.id))
        return await self.save_receipt(command, turn.id)

    async def lock_next_dispatch(self) -> Turn | None:
        return await self.session.scalar(
            select(Turn)
            .join(RuntimeOutbox, RuntimeOutbox.turn_id == Turn.id)
            .join(Run, Run.id == Turn.root_run_id)
            .where(Turn.user_id == self.user_id, Turn.closed_at.is_(None), Run.status == "pending")
            .order_by(RuntimeOutbox.created_at, RuntimeOutbox.turn_id)
            .limit(1)
            .with_for_update(of=(Turn, RuntimeOutbox), skip_locked=True)
            .execution_options(populate_existing=True)
        )

    async def claim_root(
        self, owner: UUID, ttl: timedelta, *, agent_id: str, agent_revision: str,
        turn_id: UUID | None = None,
    ) -> WorkerLease | None:
        if ttl <= timedelta(0) or self.lease is not None:
            raise ValueError("invalid_claim")
        pending = and_(Run.status == "pending", RuntimeOutbox.turn_id.is_not(None))
        expired = and_(
            Run.status == "running",
            Turn.lease_expires_at <= func.statement_timestamp(),
            ~select(Step.id).where(Step.run_id == Run.id).exists(),
        )
        turn = await self.session.scalar(
            select(Turn)
            .join(Run, Run.id == Turn.root_run_id)
            .outerjoin(RuntimeOutbox, RuntimeOutbox.turn_id == Turn.id)
            .where(
                Turn.user_id == self.user_id, Turn.closed_at.is_(None),
                Run.agent_id == agent_id, Run.agent_revision == agent_revision,
                or_(pending, expired),
                Turn.id == turn_id if turn_id is not None else True,
            )
            .order_by(Turn.created_at, Turn.id)
            .limit(1)
            .with_for_update(of=Turn, skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if turn is None:
            return None
        if turn.lease_owner is None:
            await self.change_run(
                turn.id, turn.root_run_id,
                RunChange.model_validate({"from": "pending", "to": "running", "revision": turn.revision + 1}),
            )
        return await self._assign_lease(turn, owner, ttl)

    async def _assign_lease(self, turn: Turn, owner: UUID, ttl: timedelta) -> WorkerLease:
        turn.lease_expires_at = await self.session.scalar(select(func.clock_timestamp() + ttl))
        turn.lease_generation += 1
        turn.lease_owner = owner
        await self.session.flush()
        return WorkerLease(turn.id, turn.root_run_id, owner, turn.lease_generation, turn.revision)

    @staticmethod
    async def claim_next_chat(
        session: AsyncSession, owner: UUID, ttl: timedelta,
    ) -> tuple[UUID, WorkerLease, bool] | None:
        has_steps = select(Step.id).where(Step.run_id == Run.id).exists()
        recoverable = select(Step.id).where(
            Step.run_id == Run.id, Step.call_key == CHAT_MODEL_CALL_KEY, Step.kind == "model",
        ).exists()
        candidate = (await session.execute(
            select(Turn.id, Turn.user_id, has_steps)
            .select_from(Turn).join(Run, Run.id == Turn.root_run_id)
            .outerjoin(RuntimeOutbox, RuntimeOutbox.turn_id == Turn.id)
            .where(
                Turn.trigger == "chat", Turn.input["chat_mode"].astext == "chat",
                Turn.input["operation"].astext.in_(("new", "send", "edit", "regenerate")),
                Run.agent_id == "chat", Run.agent_revision == "v1", Turn.closed_at.is_(None),
                or_(and_(Run.status == "pending", RuntimeOutbox.turn_id.is_not(None), ~has_steps),
                    and_(Run.status == "running", Turn.lease_expires_at <= func.statement_timestamp(),
                         or_(~has_steps, recoverable))),
            )
            .order_by(Turn.created_at, Turn.id).limit(1)
            .with_for_update(of=Turn, skip_locked=True)
        )).first()
        if candidate is None:
            return None
        turn_id, principal, recovery = candidate
        repo = RuntimeRepository(session, principal)
        if recovery:
            lease = await repo.claim_chat_recovery(turn_id, owner, ttl, agent_id="chat", agent_revision="v1")
        else:
            lease = await repo.claim_root(owner, ttl, agent_id="chat", agent_revision="v1", turn_id=turn_id)
        return (principal, lease, recovery) if lease else None

    async def claim_chat_recovery(
        self, turn_id: UUID, owner: UUID, ttl: timedelta, *, agent_id: str, agent_revision: str
    ) -> WorkerLease | None:
        if ttl <= timedelta(0) or self.lease is not None:
            raise ValueError("invalid_claim")
        turn = await self.session.scalar(
            select(Turn)
            .join(Run, Run.id == Turn.root_run_id)
            .join(Step, Step.run_id == Run.id)
            .where(
                Turn.id == turn_id, Turn.user_id == self.user_id, Turn.closed_at.is_(None),
                Turn.trigger == "chat", Turn.input["operation"].astext.in_(("new", "send", "edit", "regenerate")),
                Turn.input["chat_mode"].astext == "chat",
                Turn.lease_expires_at <= func.statement_timestamp(), Run.status == "running",
                Run.agent_id == agent_id, Run.agent_revision == agent_revision,
                Step.call_key == CHAT_MODEL_CALL_KEY, Step.kind == "model",
            )
            .with_for_update(of=Turn, skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if turn is None:
            return None
        return await self._assign_lease(turn, owner, ttl)

    async def reconcile_chat_attempt(self) -> tuple[str, Usage] | None:
        if self.lease is None or self.lease.generation < 2:
            raise LeaseLost("lease_required")
        turn = await self._turn(self.lease.turn_id)
        step = await self.session.scalar(select(Step).where(
            Step.run_id == turn.root_run_id, Step.call_key == CHAT_MODEL_CALL_KEY
        ))
        if step is None:
            return None
        attempt = await self._latest(step)
        if attempt is None:
            return None
        if attempt.status == "running" and step.status == "running":
            await self._seal_open_output(turn, cancelled=False)
            error = ErrorDetail(code="model_outcome_unknown", message="Model outcome unknown", retryable=False)
            elapsed = datetime.now(timezone.utc) - attempt.started_at
            await self.finish_attempt(
                turn.id, step.id,
                AttemptResult(attempt=attempt.attempt, status="unknown", error=error,
                              duration_ms=max(0, int(elapsed.total_seconds() * 1000))),
                StepChange.model_validate({"from": "running", "to": "failed", "error": error}),
            )
            return None
        if step.status != "completed" or attempt.status != "completed" or not attempt.result_ref:
            return None
        try:
            message_id = UUID(attempt.result_ref.removeprefix("message:"))
        except ValueError:
            return None
        if attempt.result_ref != f"message:{message_id}" or not attempt.usage:
            return None
        sealed = await self.session.scalar(select(RuntimeEvent.event_id).where(
            RuntimeEvent.turn_id == turn.id,
            RuntimeEvent.run_id == turn.root_run_id,
            RuntimeEvent.type == "message.finalized",
            RuntimeEvent.data["message_id"].astext == str(message_id),
            RuntimeEvent.data["content_ref"].astext == attempt.result_ref,
            RuntimeEvent.data["status"].astext == "completed",
        ))
        if sealed is None:
            return None
        message = await self.session.scalar(
            select(Message).join(Conversation, Conversation.id == Message.conversation_id).where(
                Conversation.user_id == self.user_id, Conversation.archived_at.is_(None),
                Message.id == message_id, Message.conversation_id == turn.conversation_id,
                Message.parent_message_id == turn.input_message_id, Message.role == "assistant",
                Message.status == "completed", Message.model == turn.input["model"],
                Message.llm_config_id == UUID(turn.input["llm_config_id"]),
            )
        )
        if message is None or not message.content or message.token_usage != attempt.usage:
            return None
        try:
            usage = Usage.model_validate(attempt.usage)
        except ValueError:
            return None
        return message.content, usage

    async def chat_context(self, turn_id: UUID) -> tuple[LLMConfig, list[Message], str]:
        if self.lease is None:
            raise LeaseLost("lease_required")
        turn = await self._turn(turn_id)
        if self.lease.root_run_id != turn.root_run_id:
            raise LeaseLost("lease_lost")
        if turn.lease_generation > 1 and await self.session.scalar(
            select(Step.id).where(Step.run_id == turn.root_run_id).limit(1)
        ):
            raise InvalidTransition("chat_recovery_required")
        if (
            turn.trigger != "chat"
            or turn.input.get("operation") not in ("new", "send", "edit", "regenerate")
            or turn.input.get("chat_mode") != "chat"
            or turn.conversation_id is None
            or turn.input_message_id is None
        ):
            raise InvalidTransition("unsupported_chat_input")
        conversation = await ConversationRepository(self.session).get_active(
            user_id=self.user_id, conversation_id=turn.conversation_id
        )
        if conversation is None:
            raise LookupError("conversation_not_found")
        messages = await MessageRepository(self.session).list_path_to_message(
            conversation_id=conversation.id, message_id=turn.input_message_id
        )
        if (
            not messages
            or messages[-1].id != turn.input_message_id
            or messages[-1].role != "user"
            or messages[-1].status != "completed"
        ):
            raise LookupError("message_not_found")
        config = await LLMConfigRepository(self.session).get_active(
            user_id=self.user_id, config_id=UUID(turn.input["llm_config_id"])
        )
        if config is None or not config.is_enabled:
            raise LookupError("llm_config_not_found")
        model = turn.input["model"]
        if not model or model not in config.models:
            raise InvalidTransition("model_unavailable")
        if await self.session.scalar(select(Step.id).where(
            Step.run_id == turn.root_run_id, Step.call_key == CHAT_MODEL_CALL_KEY
        )):
            raise InvalidTransition("chat_recovery_required")
        if "resolved_reasoning" in turn.input:
            self.session.expunge(config)
            config.provider_options = apply_reasoning(config.provider, config.provider_options or {}, turn.input["resolved_reasoning"])
        return config, messages, model

    async def save_checkpoint_ref(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> None:
        if self.lease is None:
            raise LeaseLost("lease_required")
        turn = await self._turn(self.lease.turn_id)
        if self.lease.root_run_id != turn.root_run_id or thread_id != str(turn.root_run_id):
            raise InvalidTransition("checkpoint_thread_mismatch")
        await self.session.merge(CheckpointRef(
            run_id=turn.root_run_id, thread_id=thread_id,
            checkpoint_ns=checkpoint_ns, checkpoint_id=checkpoint_id,
        ))
        await self.session.flush()

    async def checkpoint_ref(self, turn_id: UUID, namespace: str = "") -> dict[str, str]:
        turn = await self._turn(turn_id, read=True)
        ref = await self.session.get(CheckpointRef, (turn.root_run_id, namespace))
        if ref is None or ref.thread_id != str(turn.root_run_id):
            raise LookupError("checkpoint_ref_not_found")
        return {
            "thread_id": ref.thread_id,
            "checkpoint_ns": ref.checkpoint_ns,
            "checkpoint_id": ref.checkpoint_id,
        }

    async def renew_lease(self, ttl: timedelta) -> None:
        if self.lease is None or ttl <= timedelta(0):
            raise ValueError("invalid_renewal")
        turn = await self._turn(self.lease.turn_id)
        turn.lease_expires_at = await self.session.scalar(select(func.clock_timestamp() + ttl))
        await self.session.flush()

    async def _insert_run(self, turn: Turn, run_id: UUID, identity: RunIdentity) -> None:
        self.session.add(Run(id=run_id, turn_id=turn.id, **identity.model_dump()))
        await self.session.flush()
        await self._emit(turn, "run.created", identity, run_id)

    async def create_child(self, turn_id: UUID, identity: RunIdentity) -> UUID:
        turn = await self._turn(turn_id)
        if identity.parent_step_id is None:
            raise InvalidTransition("delegate required")
        step = await self._step(turn, identity.parent_step_id)
        if step.run_id != identity.parent_run_id or step.kind != StepKind.DELEGATE:
            raise InvalidTransition("invalid delegate")
        existing = await self.session.scalar(select(Run).where(Run.parent_step_id == step.id))
        if existing:
            if any(getattr(existing, k) != v for k, v in identity.model_dump().items()):
                raise InvalidTransition("delegate_conflict")
            return existing.id
        await self._require_running(turn, step.run_id)
        if step.status != StepStatus.RUNNING:
            raise InvalidTransition("inactive delegate")
        run_id = uuid4()
        await self._insert_run(turn, run_id, identity)
        return run_id

    async def _require_running(self, turn: Turn, run_id: UUID) -> None:
        run = await self._run(turn, run_id)
        while True:
            if run.status != RunStatus.RUNNING:
                raise InvalidTransition("run not dispatchable")
            if run.parent_run_id is None:
                return
            run = await self._run(turn, run.parent_run_id)

    async def change_run(
        self,
        turn_id: UUID,
        run_id: UUID,
        change: RunChange,
        *,
        result: TurnResult | None = None,
    ) -> None:
        turn = await self._turn(turn_id, cancel=change.to == RunStatus.CANCELLING)
        run = await self._run(turn, run_id)
        if change.previous != run.status or change.revision != turn.revision + 1:
            raise InvalidTransition("revision_conflict")
        closing = not RUN_TRANSITIONS[change.to]
        if closing and run_id == turn.root_run_id:
            if not result or result.status != change.to or result.revision != change.revision:
                raise InvalidTransition("matching turn result required")
        elif result is not None:
            raise InvalidTransition("only a terminal root closes the turn")
        if run.parent_run_id and change.to == RunStatus.RUNNING:
            await self._require_running(turn, run.parent_run_id)
        children = await self.session.execute(
            select(Run.status, Run.failure_policy).where(Run.parent_run_id == run.id)
        )
        statuses = set(await self.session.scalars(select(Step.status).where(Step.run_id == run.id)))
        facts = RunFacts(
            children=tuple(ChildRun(RunStatus(s), FailurePolicy(p)) for s, p in children),
            open_steps=any(STEP_TRANSITIONS[StepStatus(s)] for s in statuses),
            runnable_path=bool(statuses & {"pending", "running", "retrying"}),
        )
        validate_run_transition(change.previous, change.to, facts)
        if run_id == turn.root_run_id and change.to != RunStatus.RUNNING:
            turn.lease_owner = None
            turn.lease_expires_at = None
        if run_id == turn.root_run_id and change.previous == RunStatus.PENDING:
            await self.session.execute(delete(RuntimeOutbox).where(RuntimeOutbox.turn_id == turn.id))
        turn.revision = change.revision
        run.status = change.to.value
        run.reason = change.reason
        run.error = change.error.model_dump(mode="json") if change.error else None
        at = await self._emit(turn, "run.status_changed", change, run.id)
        if change.to == RunStatus.RUNNING and run.started_at is None:
            run.started_at = at
        if closing:
            run.finished_at = at
        if result:
            turn.result = result.model_dump(mode="json")
            turn.closed_at = await self._emit(turn, "turn.closed", result)
        await self.session.flush()

    async def create_step(
        self,
        turn_id: UUID,
        run_id: UUID,
        call_key: str,
        identity: StepIdentity,
    ) -> UUID:
        turn = await self._turn(turn_id)
        if not call_key.strip():
            raise ValueError("empty call key")
        fields = identity.model_dump()
        existing = await self.session.scalar(
            select(Step)
            .where(Step.run_id == run_id, Step.call_key == call_key)
            .join(Run, Run.id == Step.run_id)
            .where(Run.turn_id == turn.id)
        )
        if existing:
            if any(getattr(existing, key) != value for key, value in fields.items()):
                raise InvalidTransition("call_key_conflict")
            return existing.id
        await self._require_running(turn, run_id)
        if identity.caused_by_step_id:
            source = await self._step(turn, identity.caused_by_step_id)
            if (
                source.run_id != run_id
                or source.kind != StepKind.MODEL
                or source.iteration != identity.iteration
            ):
                raise InvalidTransition("invalid tool origin")
        step = Step(id=uuid4(), run_id=run_id, call_key=call_key, **fields)
        self.session.add(step)
        await self.session.flush()
        await self._emit(turn, "step.created", identity, run_id, step.id)
        return step.id

    async def _latest(self, step: Step) -> StepAttempt | None:
        return await self.session.scalar(
            select(StepAttempt)
            .where(StepAttempt.step_id == step.id)
            .order_by(StepAttempt.attempt.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )

    async def start_attempt(self, turn_id: UUID, step_id: UUID) -> int:
        turn = await self._turn(turn_id)
        step = await self._step(turn, step_id)
        await self._require_running(turn, step.run_id)
        previous = await self._latest(step)
        validate_step_transition(
            StepStatus(step.status),
            StepStatus.RUNNING,
            last_attempt=AttemptStatus(previous.status) if previous else None,
        )
        number = previous.attempt + 1 if previous else 1
        change = StepChange.model_validate({"from": step.status, "to": "running"})
        step.status = "running"
        await self._emit(turn, "step.status_changed", change, step.run_id, step.id)
        at = await self._emit(
            turn, "attempt.started", AttemptStart(attempt=number), step.run_id, step.id
        )
        self.session.add(StepAttempt(step_id=step_id, attempt=number, started_at=at))
        await self.session.flush()
        return number

    async def _open_output(self, turn: Turn) -> Message | None:
        return await self.session.scalar(
            select(Message).join(RuntimeOutput, RuntimeOutput.message_id == Message.id)
            .where(RuntimeOutput.run_id == turn.root_run_id, Message.conversation_id == turn.conversation_id,
                   Message.status == "streaming").with_for_update(of=Message)
        )

    async def _seal_open_output(self, turn: Turn, *, cancelled: bool) -> None:
        message = await self._open_output(turn)
        if message is None:
            return
        messages = MessageRepository(self.session)
        self._end_thinking(message)
        metadata = message.response_metadata
        if cancelled:
            await messages.cancel_assistant_message(message=message, content=message.content, response_metadata=metadata,
                                                    reasoning_content=message.reasoning_content)
        else:
            await messages.partial_assistant_message(message=message, content=message.content, error="Model outcome unknown",
                                                     response_metadata=metadata, reasoning_content=message.reasoning_content)
        await self._emit(turn, "message.finalized", FinalMessage(
            message_id=message.id, status=message.status, content_ref=f"message:{message.id}",
        ), turn.root_run_id)

    async def _chat_output(self, step_id: UUID, provider: str) -> tuple[Turn, Message]:
        if self.lease is None:
            raise LeaseLost("lease_required")
        turn = await self._turn(self.lease.turn_id)
        step = await self._step(turn, step_id)
        if (
            step.run_id != turn.root_run_id
            or step.call_key != CHAT_MODEL_CALL_KEY
            or step.status != "running"
            or turn.trigger != "chat"
            or turn.conversation_id is None
            or turn.input_message_id is None
        ):
            raise InvalidTransition("invalid_chat_step")
        existing = await self._open_output(turn)
        if existing is not None:
            return turn, existing
        conversation = await ConversationRepository(self.session).get_active(
            user_id=self.user_id, conversation_id=turn.conversation_id, for_update=True
        )
        if conversation is None:
            raise LookupError("conversation_not_found")
        messages = MessageRepository(self.session)
        parent = await messages.get_by_id_for_update(
            conversation_id=conversation.id, message_id=turn.input_message_id
        )
        if parent is None or parent.role != "user":
            raise LookupError("message_not_found")
        regenerate = turn.input["operation"] == "regenerate"
        source = UUID(turn.input["source_message_id"]) if regenerate else None
        selected = turn.input.get("selected_path_revision", conversation.path_revision) == conversation.path_revision
        if not regenerate:
            selected = selected and conversation.active_leaf_message_id == parent.id and parent.active_child_message_id is None
        message = await messages.create_assistant_placeholder(
            conversation_id=conversation.id, parent_message=parent, select_child=selected,
            source_message_id=source, revision_type="regenerate" if regenerate else "normal",
            llm_config_id=UUID(turn.input["llm_config_id"]), provider=provider, model=turn.input["model"],
        )
        self.session.add(RuntimeOutput(message_id=message.id, run_id=step.run_id))
        if selected:
            await messages.set_conversation_active_leaf(conversation=conversation, message=message)
        await self._emit(
            turn, "message.created", MessageIdentity(message_id=message.id, role="assistant"), step.run_id
        )
        return turn, message

    async def record_thinking(self, step_id: UUID, provider: str, summary: str, display: str = "") -> None:
        turn, message = await self._chat_output(step_id, provider)
        if display and message.provider == "deepseek":
            message.reasoning_content = (message.reasoning_content or "") + display
        metadata = dict(message.response_metadata or {})
        metadata.setdefault("thinking_started_at", datetime.now(timezone.utc).isoformat())
        if summary:
            metadata["reasoning_summary"] = metadata.get("reasoning_summary", "") + summary
            await self._emit(turn, "message.delta", TextDelta(
                message_id=message.id, channel="reasoning_summary", delta=summary,
            ), turn.root_run_id)
        message.response_metadata = metadata

    @staticmethod
    def _end_thinking(message: Message) -> None:
        metadata = message.response_metadata or {}
        if "thinking_started_at" in metadata and "thinking_ms" not in metadata:
            elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(metadata["thinking_started_at"])
            message.response_metadata = {**metadata, "thinking_ms": max(0, int(elapsed.total_seconds() * 1000))}

    async def append_chat(self, step_id: UUID, provider: str, delta: str) -> None:
        turn, message = await self._chat_output(step_id, provider)
        self._end_thinking(message)
        message.content = (message.content or "") + delta
        await self._emit(turn, "message.delta", TextDelta(
            message_id=message.id, channel="content", delta=delta,
        ), turn.root_run_id)

    async def finish_chat_attempt(
        self, step_id: UUID, result: AttemptResult, *, provider: str, content: str | None,
    ) -> None:
        completed = result.status == "completed"
        if (completed and not content) or (not completed and result.error is None):
            raise InvalidTransition("invalid_chat_output")
        turn, message = await self._chat_output(step_id, provider)
        messages = MessageRepository(self.session)
        self._end_thinking(message)
        metadata = message.response_metadata or {}
        ref = f"message:{message.id}"
        if completed:
            await messages.complete_assistant_message(
                message=message, content=content or "",
                reasoning_content=message.reasoning_content,
                token_usage=result.usage.model_dump() if result.usage else {}, response_metadata=metadata,
            )
            result = result.model_copy(update={"result_ref": ref})
        else:
            assert result.error is not None
            if message.content:
                await messages.partial_assistant_message(message=message, content=message.content, error=result.error.message,
                                                         response_metadata=metadata, reasoning_content=message.reasoning_content)
            else:
                await messages.fail_assistant_message(message=message, error=result.error.message)
                message.response_metadata = {**metadata, **message.response_metadata}
        await self._emit(
            turn, "message.finalized",
            FinalMessage(message_id=message.id, status=message.status, content_ref=ref), turn.root_run_id,
        )
        change = StepChange.model_validate({"from": "running", "to": "completed" if completed else "failed", "error": result.error})
        await self.finish_attempt(turn.id, step_id, result, change)

    async def finish_attempt(
        self,
        turn_id: UUID,
        step_id: UUID,
        result: AttemptResult,
        change: StepChange,
        *,
        retry_allowed: bool = False,
    ) -> None:
        turn = await self._turn(turn_id)
        step = await self._step(turn, step_id)
        attempt = await self._latest(step)
        if not attempt or attempt.attempt != result.attempt or attempt.status != "running":
            raise InvalidTransition("attempt not running")
        if step.status != change.previous or change.to == StepStatus.WAITING:
            raise InvalidTransition("invalid step transition")
        if change.to in (StepStatus.COMPLETED, StepStatus.RETRYING):
            await self._require_running(turn, step.run_id)
        if step.kind == StepKind.DELEGATE:
            child_status = await self.session.scalar(
                select(Run.status).where(Run.parent_step_id == step.id)
            )
            if child_status and RUN_TRANSITIONS[RunStatus(child_status)]:
                raise InvalidTransition("delegate child still active")
        validate_step_transition(
            change.previous,
            change.to,
            last_attempt=AttemptStatus(result.status),
            retry_allowed=retry_allowed,
        )
        attempt.status = result.status
        attempt.duration_ms = result.duration_ms
        attempt.result_ref = result.result_ref
        attempt.usage = result.usage.model_dump(mode="json") if result.usage else None
        attempt.error = result.error.model_dump(mode="json") if result.error else None
        attempt.finished_at = datetime.now(timezone.utc)
        await self._emit(turn, "attempt.finished", result, step.run_id, step.id)
        await self._record_step_change(turn, step, change)

    async def end_idle_step(self, turn_id: UUID, step_id: UUID, change: StepChange) -> None:
        turn = await self._turn(turn_id)
        step = await self._step(turn, step_id)
        if step.status != change.previous or change.to not in (
            StepStatus.FAILED,
            StepStatus.CANCELLED,
        ):
            raise InvalidTransition("expected failure or cancellation")
        last = await self._latest(step)
        validate_step_transition(
            change.previous, change.to, last_attempt=AttemptStatus(last.status) if last else None
        )
        await self._record_step_change(turn, step, change)

    async def _record_step_change(self, turn: Turn, step: Step, change: StepChange) -> None:
        step.status = change.to.value
        step.output_summary = change.output_summary
        step.error = change.error.model_dump(mode="json") if change.error else None
        await self._emit(turn, "step.status_changed", change, step.run_id, step.id)

    async def cancel_chat(self, command: CancelTurn) -> CommandReceipt:
        turn = await self.session.scalar(
            select(Turn).where(Turn.id == command.turn_id, Turn.user_id == self.user_id, Turn.trigger == "chat")
            .with_for_update().execution_options(populate_existing=True)
        )
        if turn is None:
            raise LookupError("turn_not_found")
        root = await self._run(turn, turn.root_run_id)
        if root.agent_id != "chat" or await self.session.scalar(select(Run.id).where(Run.parent_run_id == root.id)):
            raise InvalidTransition("unsupported_agent")
        existing = await self.lock_command(command)
        if existing is not None:
            return existing
        validate_control(command, turn_id=turn.id, revision=turn.revision, status=RunStatus(root.status))
        if root.status != "pending":
            await self.change_run(turn.id, root.id, RunChange.model_validate({
                "from": root.status, "to": "cancelling", "revision": turn.revision + 1,
                "reason": command.data.reason,
            }))
        await self._seal_open_output(turn, cancelled=True)
        snapshot = await self.snapshot(turn.id)
        for step in snapshot.steps:
            if not STEP_TRANSITIONS[step.status]:
                continue
            change = StepChange.model_validate({"from": step.status, "to": "cancelled"})
            if step.attempts and isinstance(step.attempts[-1], RunningAttempt):
                attempt = await self.session.get(StepAttempt, (step.step_id, step.attempts[-1].attempt))
                assert attempt is not None
                elapsed = datetime.now(timezone.utc) - attempt.started_at
                result = AttemptResult(
                    attempt=step.attempts[-1].attempt, status="unknown",
                    duration_ms=max(0, int(elapsed.total_seconds() * 1000)),
                    error=ErrorDetail(code="cancelled_in_flight", message="Outcome unknown", retryable=False),
                )
                await self.finish_attempt(turn.id, step.step_id, result, change)
            else:
                await self.end_idle_step(turn.id, step.step_id, change)
        revision = turn.revision + 1
        await self.change_run(turn.id, root.id, RunChange.model_validate({
            "from": root.status, "to": "cancelled", "revision": revision, "reason": command.data.reason,
        }), result=TurnResult(status="cancelled", revision=revision, usage=snapshot.usage, warnings=()))
        return await self.save_receipt(command, turn.id)

    async def active_turns(self, conversation_id: UUID) -> list[ActiveTurnSummary]:
        conversation = await ConversationRepository(self.session).get_active(
            user_id=self.user_id, conversation_id=conversation_id
        )
        if conversation is None:
            raise LookupError("conversation_not_found")
        rows = (await self.session.execute(
            select(Turn, Run.status)
            .join(Run, Run.id == Turn.root_run_id)
            .where(Turn.user_id == self.user_id, Turn.conversation_id == conversation_id, Turn.closed_at.is_(None))
            .order_by(Turn.created_at, Turn.id)
            .with_for_update(of=Turn, read=True)
            .execution_options(populate_existing=True)
        )).all()
        if not rows:
            return []
        outputs = await self.session.execute(
            select(Run.turn_id, Message.id)
            .join(RuntimeOutput, RuntimeOutput.run_id == Run.id)
            .join(Message, Message.id == RuntimeOutput.message_id)
            .where(Run.turn_id.in_([turn.id for turn, _ in rows]), Message.conversation_id == conversation_id)
            .order_by(Message.sequence_no)
        )
        ids: dict[UUID, list[UUID]] = defaultdict(list)
        for turn_id, message_id in outputs:
            ids[turn_id].append(message_id)
        return [ActiveTurnSummary(
            turn_id=turn.id, root_run_id=turn.root_run_id, status=status,
            revision=turn.revision, through_seq=turn.through_seq,
            input_message_id=turn.input_message_id, output_message_ids=tuple(ids[turn.id]),
            pending_approval_count=0,
        ) for turn, status in rows]

    async def run_snapshot(self, run_id: UUID) -> RunSnapshot:
        turn_id = await self.session.scalar(
            select(Turn.id).join(Run, Run.turn_id == Turn.id)
            .where(Turn.user_id == self.user_id, Run.id == run_id)
        )
        if turn_id is None:
            raise LookupError("run_not_found")
        return next(run for run in (await self.snapshot(turn_id)).runs if run.run_id == run_id)

    async def step_snapshot(self, step_id: UUID) -> StepSnapshot:
        turn_id = await self.session.scalar(
            select(Turn.id).join(Run, Run.turn_id == Turn.id).join(Step, Step.run_id == Run.id)
            .where(Turn.user_id == self.user_id, Step.id == step_id)
        )
        if turn_id is None:
            raise LookupError("step_not_found")
        return next(step for step in (await self.snapshot(turn_id)).steps if step.step_id == step_id)

    async def snapshot(self, turn_id: UUID) -> TurnSnapshot:
        turn = await self._turn(turn_id, read=True)
        runs = (await self.session.scalars(
            select(Run).where(Run.turn_id == turn_id)
            .order_by(Run.parent_run_id.is_not(None), Run.id).execution_options(populate_existing=True)
        )).all()
        steps = (await self.session.scalars(
            select(Step).join(Run, Run.id == Step.run_id).where(Run.turn_id == turn_id)
            .order_by(Step.run_id, Step.iteration, Step.id).execution_options(populate_existing=True)
        )).all()
        attempts = await self.session.scalars(
            select(StepAttempt).join(Step).join(Run, Run.id == Step.run_id)
            .where(Run.turn_id == turn_id).order_by(StepAttempt.step_id, StepAttempt.attempt)
            .execution_options(populate_existing=True)
        )
        by_step: dict[UUID, list[RunningAttempt | AttemptResult]] = defaultdict(list)
        for row in attempts:
            schema = RunningAttempt if row.status == "running" else AttemptResult
            by_step[row.step_id].append(schema.model_validate(row, from_attributes=True))
        by_run: dict[UUID, list[Usage | None]] = defaultdict(list)
        step_views = []
        for step in steps:
            history = by_step[step.id]
            if step.kind == "model":
                by_run[step.run_id].extend(
                    item.usage if isinstance(item, AttemptResult) else None for item in history
                )
            step_views.append(StepSnapshot(
                **StepIdentity.model_validate(step, from_attributes=True).model_dump(),
                step_id=step.id, run_id=step.run_id, status=step.status, attempts=tuple(history),
                output_summary=step.output_summary, error=step.error,
            ))

        def totals(values: list[Usage | None]) -> Usage:
            inputs = [item.input_tokens for item in values if item and item.input_tokens is not None]
            outputs = [item.output_tokens for item in values if item and item.output_tokens is not None]
            return Usage(
                input_tokens=sum(inputs) if inputs else None,
                output_tokens=sum(outputs) if outputs else None,
                complete=bool(values) and all(item is not None and item.complete for item in values),
            )

        usage = (Usage.model_validate(turn.result["usage"]) if turn.result else
                 totals([item for values in by_run.values() for item in values]))
        run_views = tuple(RunSnapshot(
            **RunIdentity.model_validate(run, from_attributes=True).model_dump(),
            turn_id=turn.id, run_id=run.id, status=run.status, budget=Budget.model_validate(turn.budget),
            usage=usage if run.id == turn.root_run_id else totals(by_run[run.id]),
            started_at=run.started_at, finished_at=run.finished_at, error=run.error,
            wait_reason=run.reason if run.status == "waiting" else None,
            allowed_actions=("turn.cancel",) if run.id == turn.root_run_id and turn.trigger == "chat"
            and run.agent_id == "chat" and run.status in ("pending", "running", "waiting", "interrupted")
            and len(runs) == 1 else (),
        ) for run in runs)
        outputs = await self.session.execute(
                 select(RuntimeOutput.run_id, Message.id, Message.role, Message.status, Message.content,
                     Message.response_metadata["reasoning_summary"].as_string())
            .join(Run, Run.id == RuntimeOutput.run_id).join(Message, Message.id == RuntimeOutput.message_id)
            .where(Run.turn_id == turn_id, Message.conversation_id == turn.conversation_id)
            .order_by(Message.sequence_no)
        )
        messages = tuple(MessageSnapshot(
            run_id=run_id, message_id=message_id, role=role, status=status, content=content,
            reasoning_summary=summary or "",
        ) for run_id, message_id, role, status, content, summary in outputs)
        return TurnSnapshot(
            turn_id=turn.id, root_run_id=turn.root_run_id, status=run_views[0].status,
            revision=turn.revision, through_seq=turn.through_seq, runs=run_views, steps=tuple(step_views),
            messages=messages, pending_approvals=(), artifacts=(), usage=usage,
        )

    async def events(self, turn_id: UUID, *, after: int, limit: int) -> EventPage:
        page, _ = await self.event_batch(turn_id, after=after, limit=limit)
        return page

    async def event_batch(self, turn_id: UUID, *, after: int, limit: int) -> tuple[EventPage, bool]:
        if type(after) is not int or type(limit) is not int or after < 0 or limit < 1:
            raise ValueError("invalid cursor or limit")
        turn = await self._turn(turn_id, read=True)
        if after > turn.through_seq:
            raise InvalidTransition("cursor_ahead")
        rows = await self.session.scalars(
            select(RuntimeEvent)
            .where(RuntimeEvent.turn_id == turn_id, RuntimeEvent.seq > after)
            .order_by(RuntimeEvent.seq)
            .limit(limit)
        )
        items = tuple(EVENT.validate_python(row, from_attributes=True) for row in rows)
        if after < turn.through_seq and (not items or items[0].seq != after + 1):
            raise InvalidTransition("cursor_expired")
        cursor = items[-1].seq if items else after
        page = EventPage(items=items, next_after=cursor, has_more=cursor < turn.through_seq)
        return page, turn.closed_at is not None and not page.has_more

    async def prune_chat_history(self, *, apply: bool = False) -> int:
        candidates = select(Turn.id, Turn.root_run_id).where(
            Turn.user_id == self.user_id,
            Turn.trigger == "chat", Turn.input["chat_mode"].astext == "chat",
            Turn.closed_at <= func.now() - timedelta(days=7),
            or_(
                select(RuntimeEvent.turn_id).where(RuntimeEvent.turn_id == Turn.id).exists(),
                select(CheckpointRef.run_id).where(CheckpointRef.run_id == Turn.root_run_id).exists(),
                text("EXISTS (SELECT 1 FROM orbit_langgraph.checkpoints "
                     "WHERE thread_id = CAST(runtime_turns.root_run_id AS text))"),
            ),
        ).order_by(Turn.closed_at, Turn.id).limit(100)
        if apply:
            candidates = candidates.with_for_update(skip_locked=True)
        rows = (await self.session.execute(candidates)).all()
        if not apply or not rows:
            return len(rows)
        roots = [row.root_run_id for row in rows]
        threads = [str(root) for root in roots]
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            await self.session.execute(
                text(f"DELETE FROM orbit_langgraph.{table} WHERE thread_id = ANY(CAST(:threads AS text[]))"),
                {"threads": threads},
            )
        await self.session.execute(delete(CheckpointRef).where(CheckpointRef.run_id.in_(roots)))
        await self.session.execute(delete(RuntimeEvent).where(RuntimeEvent.turn_id.in_([row.id for row in rows])))
        return len(rows)

    async def prune_events(self) -> None:
        expired = select(Turn.id).where(
            Turn.user_id == self.user_id, Turn.closed_at <= func.now() - timedelta(days=7)
        )
        await self.session.execute(delete(RuntimeEvent).where(RuntimeEvent.turn_id.in_(expired)))
