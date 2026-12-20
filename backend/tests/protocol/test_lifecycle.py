import pytest

from app.protocol.common import AttemptStatus as A
from app.protocol.common import FailurePolicy
from app.protocol.common import RunStatus as R
from app.protocol.common import StepStatus as S
from app.protocol.lifecycle import (
    ChildRun,
    InvalidTransition,
    RunFacts,
    validate_dispatch,
    validate_edge,
    validate_run_transition,
    validate_step_transition,
)


def test_parallel_research_blocks_only_when_all_paths_wait():
    awaiting = ChildRun(R.WAITING)
    parallel = RunFacts(children=(ChildRun(R.RUNNING), awaiting))
    with pytest.raises(InvalidTransition):
        validate_run_transition(R.RUNNING, R.WAITING, parallel)
    blocked = RunFacts(children=(ChildRun(R.COMPLETED), awaiting))
    validate_run_transition(R.RUNNING, R.WAITING, blocked)
    with pytest.raises(InvalidTransition):
        validate_run_transition(R.WAITING, R.RUNNING, blocked)
    validate_run_transition(R.WAITING, R.RUNNING, RunFacts(runnable_path=True))


def test_completion_checks_policy_and_open_work():
    for facts in (
        RunFacts(children=(ChildRun(R.FAILED),)),
        RunFacts(children=(ChildRun(R.RUNNING, FailurePolicy.BEST_EFFORT),)),
        RunFacts(pending_waits=True),
        RunFacts(open_outputs=True),
        RunFacts(open_attempts=True),
        RunFacts(open_steps=True),
    ):
        with pytest.raises(InvalidTransition):
            validate_run_transition(R.RUNNING, R.COMPLETED, facts)
    optional = RunFacts(children=(ChildRun(R.FAILED, FailurePolicy.BEST_EFFORT),))
    validate_run_transition(R.RUNNING, R.COMPLETED, optional)


def test_cancellation_wins_against_late_completion():
    validate_run_transition(R.RUNNING, R.CANCELLING, RunFacts(open_attempts=True))
    with pytest.raises(InvalidTransition):
        validate_dispatch(R.CANCELLING, budget_available=True)
    with pytest.raises(InvalidTransition):
        validate_run_transition(R.CANCELLING, R.COMPLETED, RunFacts())
    with pytest.raises(InvalidTransition):
        validate_run_transition(R.CANCELLING, R.CANCELLED, RunFacts(open_attempts=True))
    validate_run_transition(R.CANCELLING, R.CANCELLED, RunFacts())
    with pytest.raises(InvalidTransition):
        validate_edge(R.COMPLETED, R.CANCELLING)


def test_unknown_effect_blocks_resume_and_blind_retry():
    validate_edge(A.RUNNING, A.UNKNOWN)
    with pytest.raises(InvalidTransition):
        validate_step_transition(S.RUNNING, S.RETRYING, last_attempt=A.UNKNOWN)
    with pytest.raises(InvalidTransition):
        validate_run_transition(
            R.INTERRUPTED, R.RUNNING, RunFacts(recovery_verified=True, unresolved_effects=True)
        )
    validate_run_transition(R.INTERRUPTED, R.RUNNING, RunFacts(recovery_verified=True))


def test_approval_before_dispatch_and_retry():
    with pytest.raises(InvalidTransition):
        validate_step_transition(S.WAITING, S.RUNNING, last_attempt=None, wait_resolved=True)
    validate_step_transition(S.WAITING, S.PENDING, last_attempt=None, wait_resolved=True)
    validate_step_transition(S.RUNNING, S.RETRYING, last_attempt=A.FAILED, retry_allowed=True)
    with pytest.raises(InvalidTransition, match="budget_exceeded"):
        validate_dispatch(R.RUNNING, budget_available=False)


@pytest.mark.parametrize(
    "status",
    [
        R.COMPLETED,
        R.FAILED,
        R.CANCELLED,
        S.COMPLETED,
        S.FAILED,
        S.CANCELLED,
        A.COMPLETED,
        A.FAILED,
        A.CANCELLED,
        A.UNKNOWN,
    ],
)
def test_terminal_states_never_reopen(status):
    for target in type(status):
        with pytest.raises(InvalidTransition):
            validate_edge(status, target)


def test_same_string_different_domains_is_not_a_transition():
    with pytest.raises(InvalidTransition):
        validate_edge(R.RUNNING, S.COMPLETED)
