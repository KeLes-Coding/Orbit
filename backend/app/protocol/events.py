from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StrictBool, model_validator

from .common import (
    AttemptStatus,
    Count,
    Decision,
    ErrorDetail,
    FailurePolicy,
    FinalMessageStatus,
    One,
    Positive,
    ProtocolModel,
    Role,
    RunStatus,
    StepKind,
    StepStatus,
    Text,
    Timestamp,
    Trigger,
    Usage,
)
from .lifecycle import validate_edge


class TurnEvent(ProtocolModel):
    version: One
    event_id: UUID
    occurred_at: Timestamp
    turn_id: UUID
    seq: Annotated[Positive, Field(ge=2)]


class RunEvent(TurnEvent):
    run_id: UUID


class StepEvent(RunEvent):
    step_id: UUID


class TurnStart(ProtocolModel):
    root_run_id: UUID
    conversation_id: UUID | None
    trigger: Trigger
    revision: One


class TurnCreated(TurnEvent):
    type: Literal["turn.created"]
    seq: One
    data: TurnStart


class RunIdentity(ProtocolModel):
    agent_id: Text
    agent_revision: Text
    parent_run_id: UUID | None
    parent_step_id: UUID | None
    failure_policy: FailurePolicy | None = None

    @model_validator(mode="after")
    def check_parent(self):
        child = self.parent_run_id is not None
        if child != (self.parent_step_id is not None) or child != (self.failure_policy is not None):
            raise ValueError("only child runs require both parent IDs and failure policy")
        return self


class RunCreated(RunEvent):
    type: Literal["run.created"]
    data: RunIdentity

    @model_validator(mode="after")
    def check_parent(self):
        if self.run_id == self.data.parent_run_id:
            raise ValueError("a run cannot delegate to itself")
        return self


class RunChange(ProtocolModel):
    previous: RunStatus = Field(alias="from")
    to: RunStatus
    revision: Positive
    reason: Text | None = None
    error: ErrorDetail | None = None

    @model_validator(mode="after")
    def check_change(self):
        validate_edge(self.previous, self.to)
        if self.to == RunStatus.FAILED and self.error is None:
            raise ValueError("failed run requires an error")
        return self


class RunStatusChanged(RunEvent):
    type: Literal["run.status_changed"]
    data: RunChange


class StepIdentity(ProtocolModel):
    kind: StepKind
    name: Text
    iteration: Positive | None = None
    caused_by_step_id: UUID | None = None
    tool_call_id: Text | None = None
    input_summary: str | None = None

    @model_validator(mode="after")
    def check_origin(self):
        if (self.caused_by_step_id is None) != (self.tool_call_id is None):
            raise ValueError("model requests require both source step and tool call ID")
        if self.kind == StepKind.MODEL and self.caused_by_step_id is not None:
            raise ValueError("model step cannot be a tool request")
        if (self.kind == StepKind.MODEL or self.tool_call_id is not None) and not self.iteration:
            raise ValueError("model and requested operations require an iteration")
        return self


class StepCreated(StepEvent):
    type: Literal["step.created"]
    data: StepIdentity


class StepChange(ProtocolModel):
    previous: StepStatus = Field(alias="from")
    to: StepStatus
    error: ErrorDetail | None = None
    output_summary: str | None = None

    @model_validator(mode="after")
    def check_change(self):
        validate_edge(self.previous, self.to)
        if self.to == StepStatus.FAILED and self.error is None:
            raise ValueError("failed step requires an error")
        return self


class StepStatusChanged(StepEvent):
    type: Literal["step.status_changed"]
    data: StepChange


class AttemptStart(ProtocolModel):
    attempt: Positive


class AttemptStarted(StepEvent):
    type: Literal["attempt.started"]
    data: AttemptStart


class AttemptResult(AttemptStart):
    status: Literal["completed", "failed", "cancelled", "unknown"]
    duration_ms: Count
    usage: Usage | None = None
    error: ErrorDetail | None = None
    result_ref: Text | None = None

    @model_validator(mode="after")
    def check_result(self):
        validate_edge(AttemptStatus.RUNNING, AttemptStatus(self.status))
        if self.status in {"failed", "unknown"} and self.error is None:
            raise ValueError("failed or unknown attempt requires an error")
        return self


class AttemptFinished(StepEvent):
    type: Literal["attempt.finished"]
    data: AttemptResult


class Progress(ProtocolModel):
    summary: Text
    current: Count | None = None
    total: Count | None = None

    @model_validator(mode="after")
    def check_range(self):
        if self.current is not None and self.total is not None and self.current > self.total:
            raise ValueError("progress exceeds total")
        return self


class StepProgress(StepEvent):
    type: Literal["step.progress"]
    data: Progress


class ApprovalRequest(ProtocolModel):
    request_id: UUID
    action_summary: Text
    arguments_digest: Text
    expires_at: Timestamp
    revision: Positive


class ApprovalRequested(StepEvent):
    type: Literal["approval.requested"]
    data: ApprovalRequest


class ApprovalResolution(ProtocolModel):
    request_id: UUID
    decision: Decision | Literal["expired", "cancelled"]
    revision: Positive


class ApprovalResolved(StepEvent):
    type: Literal["approval.resolved"]
    data: ApprovalResolution


class MessageIdentity(ProtocolModel):
    message_id: UUID
    role: Role


class MessageCreated(RunEvent):
    type: Literal["message.created"]
    data: MessageIdentity


class TextDelta(ProtocolModel):
    message_id: UUID
    channel: Literal["content", "reasoning_summary"]
    delta: str = Field(min_length=1)


class MessageDelta(RunEvent):
    type: Literal["message.delta"]
    data: TextDelta


class FinalMessage(ProtocolModel):
    message_id: UUID
    status: FinalMessageStatus
    content_ref: Text


class MessageFinalized(RunEvent):
    type: Literal["message.finalized"]
    data: FinalMessage


class ArtifactVersion(ProtocolModel):
    artifact_id: UUID
    revision: Positive
    media_type: Text
    title: Text


class ArtifactPublished(RunEvent):
    type: Literal["artifact.published"]
    data: ArtifactVersion


class TurnResult(ProtocolModel):
    status: Literal["completed", "failed", "cancelled"]
    revision: Positive
    usage: Usage
    warnings: tuple[ErrorDetail, ...]


class TurnClosed(TurnEvent):
    type: Literal["turn.closed"]
    data: TurnResult


Event = Annotated[
    TurnCreated
    | RunCreated
    | RunStatusChanged
    | StepCreated
    | StepStatusChanged
    | AttemptStarted
    | AttemptFinished
    | StepProgress
    | ApprovalRequested
    | ApprovalResolved
    | MessageCreated
    | MessageDelta
    | MessageFinalized
    | ArtifactPublished
    | TurnClosed,
    Field(discriminator="type"),
]


class EventPage(ProtocolModel):
    items: tuple[Event, ...]
    next_after: Count
    has_more: StrictBool

    @model_validator(mode="after")
    def check_sequence(self):
        if len({item.event_id for item in self.items}) != len(self.items):
            raise ValueError("duplicate event ID")
        if self.items and self.next_after != self.items[-1].seq:
            raise ValueError("cursor must match the last event")
        for previous, current in zip(self.items, self.items[1:]):
            if current.turn_id != previous.turn_id or current.seq != previous.seq + 1:
                raise ValueError("events must be contiguous within one turn")
        if any(isinstance(item, TurnClosed) for item in self.items[:-1]) or (
            self.items and isinstance(self.items[-1], TurnClosed) and self.has_more
        ):
            raise ValueError("events cannot follow turn.closed")
        return self
