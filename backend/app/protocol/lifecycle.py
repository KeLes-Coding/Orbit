"""Validate an edge in isolation, or a transition against locked execution facts."""

from dataclasses import dataclass

from .common import AttemptStatus, FailurePolicy, RunStatus, StepStatus

R = RunStatus
S = StepStatus
A = AttemptStatus

RUN_TRANSITIONS = {
    R.PENDING: {R.RUNNING, R.CANCELLED, R.FAILED},
    R.RUNNING: {R.WAITING, R.INTERRUPTED, R.CANCELLING, R.COMPLETED, R.FAILED},
    R.WAITING: {R.RUNNING, R.CANCELLING, R.FAILED},
    R.INTERRUPTED: {R.RUNNING, R.CANCELLING, R.FAILED},
    R.CANCELLING: {R.CANCELLED},
    R.COMPLETED: set(),
    R.FAILED: set(),
    R.CANCELLED: set(),
}
STEP_TRANSITIONS = {
    S.PENDING: {S.RUNNING, S.WAITING, S.FAILED, S.CANCELLED},
    S.RUNNING: {S.WAITING, S.RETRYING, S.COMPLETED, S.FAILED, S.CANCELLED},
    S.WAITING: {S.PENDING, S.RUNNING, S.FAILED, S.CANCELLED},
    S.RETRYING: {S.RUNNING, S.FAILED, S.CANCELLED},
    S.COMPLETED: set(),
    S.FAILED: set(),
    S.CANCELLED: set(),
}
ATTEMPT_TRANSITIONS = {
    A.RUNNING: {A.COMPLETED, A.FAILED, A.CANCELLED, A.UNKNOWN},
    A.COMPLETED: set(),
    A.FAILED: set(),
    A.CANCELLED: set(),
    A.UNKNOWN: set(),
}


class InvalidTransition(ValueError):
    """A lifecycle invariant would be violated."""


def validate_edge(
    current: RunStatus | StepStatus | AttemptStatus,
    target: RunStatus | StepStatus | AttemptStatus,
) -> None:
    # str enums from different domains compare equal when their values match.
    tables = {R: RUN_TRANSITIONS, S: STEP_TRANSITIONS, A: ATTEMPT_TRANSITIONS}
    if type(current) not in tables or type(target) is not type(current):
        raise InvalidTransition("mismatched state domains")
    if target not in tables[type(current)][current]:
        raise InvalidTransition(f"illegal transition: {current.value} -> {target.value}")


@dataclass(frozen=True)
class ChildRun:
    status: RunStatus
    policy: FailurePolicy = FailurePolicy.REQUIRED


@dataclass(frozen=True)
class RunFacts:
    children: tuple[ChildRun, ...] = ()
    open_steps: bool = False
    open_attempts: bool = False
    open_outputs: bool = False
    pending_waits: bool = False
    runnable_path: bool = False
    recovery_verified: bool = False
    unresolved_effects: bool = False

    @property
    def can_progress(self) -> bool:
        return self.runnable_path or any(
            child.status in {R.PENDING, R.RUNNING, R.CANCELLING} for child in self.children
        )

    @property
    def waiting(self) -> bool:
        return self.pending_waits or any(c.status == R.WAITING for c in self.children)

    @property
    def required_failed(self) -> bool:
        return any(
            c.policy == FailurePolicy.REQUIRED and c.status in {R.FAILED, R.CANCELLED}
            for c in self.children
        )


def validate_run_transition(current: RunStatus, target: RunStatus, facts: RunFacts) -> None:
    if not isinstance(current, RunStatus) or not isinstance(target, RunStatus):
        raise InvalidTransition("run states required")
    validate_edge(current, target)
    if not RUN_TRANSITIONS[target]:
        if any(RUN_TRANSITIONS[c.status] for c in facts.children) or any(
            (facts.open_steps, facts.open_attempts, facts.open_outputs, facts.pending_waits)
        ):
            raise InvalidTransition("close descendants, attempts, waits and outputs first")
        if target == R.COMPLETED and (
            facts.required_failed or facts.unresolved_effects or facts.runnable_path
        ):
            raise InvalidTransition("required work failed or remains unresolved")
    if target == R.WAITING and (
        facts.can_progress
        or not facts.waiting
        or facts.required_failed
        or any(c.status == R.INTERRUPTED for c in facts.children)
    ):
        raise InvalidTransition("waiting requires all remaining paths to be blocked on input")
    if current == R.WAITING and target == R.RUNNING and not facts.can_progress:
        raise InvalidTransition("no runnable path")
    if (
        current == R.INTERRUPTED
        and target == R.RUNNING
        and (not facts.recovery_verified or facts.unresolved_effects)
    ):
        raise InvalidTransition("recovery point or external effects not verified")


def validate_step_transition(
    current: StepStatus,
    target: StepStatus,
    *,
    last_attempt: AttemptStatus | None,
    wait_resolved: bool = False,
    retry_allowed: bool = False,
) -> None:
    if not isinstance(current, StepStatus) or not isinstance(target, StepStatus):
        raise InvalidTransition("step states required")
    validate_edge(current, target)
    if (
        current == S.WAITING
        and target in {S.RUNNING, S.PENDING}
        and (not wait_resolved or (target == S.PENDING) != (last_attempt is None))
    ):
        raise InvalidTransition("resolve the wait and restore the previous execution phase")
    if target == S.RETRYING and (last_attempt not in {A.FAILED, A.UNKNOWN} or not retry_allowed):
        raise InvalidTransition("retry requires a retryable outcome and policy authorization")
    if current == S.RETRYING and target == S.RUNNING and last_attempt not in {A.FAILED, A.UNKNOWN}:
        raise InvalidTransition("previous attempt has not reached a retryable outcome")
    if not STEP_TRANSITIONS[target] and last_attempt == A.RUNNING:
        raise InvalidTransition("attempt still running")
    if target == S.COMPLETED and last_attempt != A.COMPLETED:
        raise InvalidTransition("successful attempt required")


def validate_dispatch(run: RunStatus, *, budget_available: bool) -> None:
    if run is not R.RUNNING:
        raise InvalidTransition("only running agents can dispatch work")
    if not budget_available:
        raise InvalidTransition("budget_exceeded")
