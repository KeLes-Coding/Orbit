from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .common import (
    Count,
    ErrorDetail,
    FailurePolicy,
    FinalMessageStatus,
    Positive,
    ProtocolModel,
    RunStatus,
    StepKind,
    StepStatus,
    Text,
    Timestamp,
    Usage,
)
from .events import (
    ApprovalRequest,
    ArtifactVersion,
    AttemptResult,
    AttemptStart,
    MessageIdentity,
    RunIdentity,
    StepIdentity,
)
from .lifecycle import RUN_TRANSITIONS, STEP_TRANSITIONS


class Budget(ProtocolModel):
    timeout_ms: Positive
    max_iterations: Positive
    max_tool_calls: Count
    max_depth: Count
    max_concurrency: Positive
    max_tokens: Positive


class RunSnapshot(RunIdentity):
    turn_id: UUID
    run_id: UUID
    status: RunStatus
    budget: Budget
    usage: Usage
    started_at: Timestamp | None = None
    finished_at: Timestamp | None = None
    wait_reason: Text | None = None
    allowed_actions: tuple[
        Literal["turn.cancel", "run.cancel", "turn.retry", "turn.resume", "approval.respond"], ...
    ]
    error: ErrorDetail | None = None

    @model_validator(mode="after")
    def check_state(self):
        if self.run_id == self.parent_run_id:
            raise ValueError("run cannot be its own parent")
        if self.status == RunStatus.FAILED and not self.error:
            raise ValueError("failed run requires an error")
        if self.status == RunStatus.WAITING and not self.wait_reason:
            raise ValueError("waiting run requires a reason")
        if self.finished_at and RUN_TRANSITIONS[self.status]:
            raise ValueError("active run cannot have finished")
        if self.started_at and self.finished_at and self.finished_at < self.started_at:
            raise ValueError("run ends before it starts")
        return self


class RunningAttempt(AttemptStart):
    status: Literal["running"]


AttemptSnapshot = Annotated[RunningAttempt | AttemptResult, Field(discriminator="status")]


class StepSnapshot(StepIdentity):
    step_id: UUID
    run_id: UUID
    status: StepStatus
    attempts: tuple[AttemptSnapshot, ...]
    output_summary: str | None = None
    error: ErrorDetail | None = None

    @model_validator(mode="after")
    def check_attempts(self):
        for index, attempt in enumerate(self.attempts, start=1):
            if attempt.attempt != index:
                raise ValueError("attempt numbers must be contiguous from 1")
            if index < len(self.attempts) and attempt.status not in {"failed", "unknown"}:
                raise ValueError("only failed or reconciled unknown attempts may precede retries")
            if attempt.status == "running" and (
                index != len(self.attempts)
                or self.status not in {StepStatus.RUNNING, StepStatus.WAITING}
            ):
                raise ValueError("only the last attempt of an active step may be running")
        if self.status == StepStatus.PENDING and self.attempts:
            raise ValueError("pending step already has attempts")
        if self.status == StepStatus.RETRYING and (
            not self.attempts or self.attempts[-1].status not in {"failed", "unknown"}
        ):
            raise ValueError("retrying step requires a previous unsuccessful attempt")
        if self.status == StepStatus.FAILED and not self.error:
            raise ValueError("failed step requires an error")
        if self.status == StepStatus.COMPLETED and (
            not self.attempts or self.attempts[-1].status != "completed"
        ):
            raise ValueError("successful attempt required")
        return self


class PendingApproval(ApprovalRequest):
    run_id: UUID
    step_id: UUID


class MessageSnapshot(MessageIdentity):
    run_id: UUID
    status: Literal["streaming"] | FinalMessageStatus
    content: str
    reasoning_summary: str = ""


class ArtifactSnapshot(ArtifactVersion):
    run_id: UUID


class TurnHead(ProtocolModel):
    turn_id: UUID
    root_run_id: UUID
    status: RunStatus
    revision: Positive
    through_seq: Positive


class ActiveTurnSummary(TurnHead):
    input_message_id: UUID | None
    output_message_ids: tuple[UUID, ...]
    pending_approval_count: Count

    @model_validator(mode="after")
    def check_active(self):
        if not RUN_TRANSITIONS[self.status]:
            raise ValueError("active summary cannot contain a closed turn")
        return self


class TurnSnapshot(TurnHead):
    runs: tuple[RunSnapshot, ...]
    steps: tuple[StepSnapshot, ...]
    pending_approvals: tuple[PendingApproval, ...]
    messages: tuple[MessageSnapshot, ...]
    artifacts: tuple[ArtifactSnapshot, ...]
    usage: Usage

    @model_validator(mode="after")
    def check_tree(self):
        runs = {run.run_id: run for run in self.runs}
        steps = {step.step_id: step for step in self.steps}
        if len(runs) != len(self.runs) or len(steps) != len(self.steps):
            raise ValueError("duplicate run or step ID")
        root = runs.get(self.root_run_id)
        if not root or root.parent_run_id is not None or root.status != self.status:
            raise ValueError("turn must reflect its root run")

        delegated = set()
        connected = {self.root_run_id}
        for run in self.runs:
            if run.turn_id != self.turn_id:
                raise ValueError("run belongs to another turn")
            if run is root:
                continue
            parent = runs.get(run.parent_run_id)
            step = steps.get(run.parent_step_id)
            if (
                not parent
                or not step
                or step.kind != StepKind.DELEGATE
                or step.run_id != parent.run_id
            ):
                raise ValueError("child requires a delegate step on its parent")
            if step.step_id in delegated:
                raise ValueError("one child per delegate step")
            delegated.add(step.step_id)
            if RUN_TRANSITIONS[run.status]:
                if not RUN_TRANSITIONS[parent.status] or not STEP_TRANSITIONS[step.status]:
                    raise ValueError("closed parent or delegation has active child")
                if parent.status == RunStatus.WAITING and run.status != RunStatus.WAITING:
                    raise ValueError("waiting parent cannot have a progressing child")
            if (
                parent.status == RunStatus.COMPLETED
                and run.status != RunStatus.COMPLETED
                and run.failure_policy == FailurePolicy.REQUIRED
            ):
                raise ValueError("required child did not succeed")
            path = set()
            node = run
            while node.run_id not in connected:
                if node.run_id in path or node.parent_run_id not in runs:
                    raise ValueError("disconnected or cyclic run tree")
                path.add(node.run_id)
                node = runs[node.parent_run_id]
            connected.update(path)

        calls = set()
        for step in self.steps:
            owner = runs.get(step.run_id)
            if not owner or (not RUN_TRANSITIONS[owner.status] and STEP_TRANSITIONS[step.status]):
                raise ValueError("missing owner or open step on a closed run")
            if step.caused_by_step_id is not None:
                source = steps.get(step.caused_by_step_id)
                if (
                    not source
                    or source.run_id != step.run_id
                    or source.kind != StepKind.MODEL
                    or source.iteration != step.iteration
                ):
                    raise ValueError("invalid model step reference")
                key = (source.step_id, step.tool_call_id)
                if key in calls:
                    raise ValueError("duplicate model tool call")
                calls.add(key)
        if len({a.request_id for a in self.pending_approvals}) != len(self.pending_approvals):
            raise ValueError("duplicate approval request")
        if len({m.message_id for m in self.messages}) != len(self.messages):
            raise ValueError("duplicate message")
        if len({(a.artifact_id, a.revision) for a in self.artifacts}) != len(self.artifacts):
            raise ValueError("duplicate artifact version")
        for approval in self.pending_approvals:
            waiting = steps.get(approval.step_id)
            if (
                not waiting
                or waiting.run_id != approval.run_id
                or waiting.status != StepStatus.WAITING
            ):
                raise ValueError("approval requires a waiting step")
        for message in self.messages:
            producer = runs.get(message.run_id)
            if not producer or (
                message.status == "streaming" and not RUN_TRANSITIONS[producer.status]
            ):
                raise ValueError("missing producer or open output on a closed run")
        if any(item.run_id not in runs for item in self.artifacts):
            raise ValueError("missing artifact producer")
        return self
