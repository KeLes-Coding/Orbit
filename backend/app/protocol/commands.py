from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from .common import Decision, One, Positive, ProtocolModel, RunStatus, Text, Timestamp
from .lifecycle import RUN_TRANSITIONS, InvalidTransition


class ModelSelection(ProtocolModel):
    llm_config_id: UUID | None = None
    model: Text | None = None
    reasoning: Literal["off", "on", "low", "medium", "high", "max", "budget"] | None = None
    thinking_budget: int | None = Field(default=None, strict=True, ge=1024, le=7168)


class Question(ModelSelection):
    content: str = ""
    file_ids: tuple[UUID, ...] = ()

    @model_validator(mode="after")
    def require_input(self):
        if not self.content.strip() and not self.file_ids:
            raise ValueError("content or file_ids required")
        return self


class NewChat(Question):
    operation: Literal["new"]
    chat_mode: Literal["chat", "rag", "agent", "tool"] = "chat"
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class PathAnchor(ProtocolModel):
    conversation_id: UUID
    expected_path_revision: Positive


class SendChat(Question, PathAnchor):
    operation: Literal["send"]
    parent_message_id: UUID | None


class EditChat(Question, PathAnchor):
    operation: Literal["edit"]
    source_message_id: UUID


class RegenerateChat(ModelSelection, PathAnchor):
    operation: Literal["regenerate"]
    source_message_id: UUID


class ChatRequest(ProtocolModel):
    agent_id: Text
    trigger: Literal["chat"]
    input: Annotated[
        NewChat | SendChat | EditChat | RegenerateChat, Field(discriminator="operation")
    ]


class AgentRequest(ProtocolModel):
    agent_id: Text
    trigger: Literal["api", "schedule"]
    input: dict[str, JsonValue]


class CommandEnvelope(ProtocolModel):
    version: One
    command_id: UUID


class CreateTurn(CommandEnvelope):
    type: Literal["turn.create"]
    data: Annotated[ChatRequest | AgentRequest, Field(discriminator="trigger")]


class ControlCommand(CommandEnvelope):
    turn_id: UUID
    expected_revision: Positive


class Cancellation(ProtocolModel):
    reason: Text


class RunCancellation(Cancellation):
    run_id: UUID


class CancelTurn(ControlCommand):
    type: Literal["turn.cancel"]
    data: Cancellation


class CancelRun(ControlCommand):
    type: Literal["run.cancel"]
    data: RunCancellation


class ResumePoint(ProtocolModel):
    resume_point_id: UUID


class ResumeTurn(ControlCommand):
    type: Literal["turn.resume"]
    data: ResumePoint


class ApprovalDecision(ProtocolModel):
    request_id: UUID
    decision: Decision


class RespondApproval(ControlCommand):
    type: Literal["approval.respond"]
    data: ApprovalDecision


class RetrySource(ProtocolModel):
    source_turn_id: UUID


class RetryTurn(ControlCommand):
    type: Literal["turn.retry"]
    data: RetrySource

    @model_validator(mode="after")
    def match_source(self):
        if self.data.source_turn_id != self.turn_id:
            raise ValueError("retry must target its source turn")
        return self


Command = Annotated[
    CreateTurn | CancelTurn | CancelRun | ResumeTurn | RespondApproval | RetryTurn,
    Field(discriminator="type"),
]


class CommandReceipt(ProtocolModel):
    command_id: UUID
    turn_id: UUID
    root_run_id: UUID
    conversation_id: UUID | None
    revision: Positive
    accepted_at: Timestamp


def validate_control(
    command: ControlCommand, *, turn_id: UUID, revision: int, status: RunStatus
) -> None:
    """Check turn-level preconditions after authorization and receipt lookup."""
    if command.turn_id != turn_id:
        raise InvalidTransition("wrong turn")
    if command.expected_revision != revision:
        raise InvalidTransition("revision_conflict")
    if isinstance(command, RetryTurn):
        if RUN_TRANSITIONS[status]:
            raise InvalidTransition("retry requires a terminal turn")
        return
    if not RUN_TRANSITIONS[status] or status == RunStatus.CANCELLING:
        raise InvalidTransition("turn is closed or cancelling")
    if isinstance(command, ResumeTurn) and status != RunStatus.INTERRUPTED:
        raise InvalidTransition("resume requires an interrupted turn")
