import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from app.protocol.commands import Command, validate_control
from app.protocol.common import RunStatus
from app.protocol.events import Event, EventPage
from app.protocol.lifecycle import InvalidTransition
from app.protocol.schema import CONTRACTS, export_schema
from app.protocol.snapshots import TurnSnapshot

command = TypeAdapter(Command)
event = TypeAdapter(Event)
TURN, ROOT, STEP, CHILD = (str(uuid4()) for _ in range(4))
BASE = {"version": 1, "command_id": str(uuid4())}
FRAME = {
    "version": 1,
    "event_id": str(uuid4()),
    "occurred_at": "2026-12-19T10:30:00Z",
    "turn_id": TURN,
    "seq": 2,
    "run_id": ROOT,
}
USAGE = {"input_tokens": None, "output_tokens": None, "complete": False}
WIRE = json.loads(Path(__file__).with_name("wire.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", CONTRACTS)
def test_shared_wire_examples(name):
    adapter = TypeAdapter(CONTRACTS[name])
    valid = WIRE[name]["valid"]
    adapter.validate_json(json.dumps(valid))
    for patch in WIRE[name]["invalid"]:
        invalid = patch if isinstance(valid, list) else {**valid, **patch}
        with pytest.raises(ValidationError):
            adapter.validate_json(json.dumps(invalid))


def chat(**fields):
    return command.validate_python(
        {
            **BASE,
            "type": "turn.create",
            "data": {"agent_id": "chat", "trigger": "chat", "input": fields},
        }
    )


def test_chat_anchors_and_payloads():
    anchor = {"conversation_id": str(uuid4()), "expected_path_revision": 2}
    chat(operation="new", file_ids=[str(uuid4())])
    chat(operation="send", **anchor, parent_message_id=None, content="hello")
    chat(operation="edit", **anchor, source_message_id=str(uuid4()), content="edited")
    chat(operation="regenerate", **anchor, source_message_id=str(uuid4()))
    for invalid in (
        {"operation": "new", "content": "  "},
        dict(operation="new", content="hi", **anchor),
        dict(operation="send", **anchor, content="no explicit parent"),
        dict(operation="regenerate", **anchor, source_message_id=str(uuid4()), content="override"),
    ):
        with pytest.raises(ValidationError):
            chat(**invalid)


def test_retry_requires_matching_closed_turn_and_current_revision():
    raw = {**BASE, "type": "turn.retry", "turn_id": TURN, "expected_revision": 5}
    with pytest.raises(ValidationError):
        command.validate_python({**raw, "data": {"source_turn_id": ROOT}})
    retry = command.validate_python({**raw, "data": {"source_turn_id": TURN}})
    with pytest.raises(InvalidTransition, match="revision_conflict"):
        validate_control(retry, turn_id=retry.turn_id, revision=6, status=RunStatus.FAILED)
    with pytest.raises(InvalidTransition):
        validate_control(retry, turn_id=retry.turn_id, revision=5, status=RunStatus.RUNNING)
    validate_control(retry, turn_id=retry.turn_id, revision=5, status=RunStatus.FAILED)


def test_event_scope_transition_and_wire_alias():
    data = {"from": "running", "to": "waiting", "revision": 3}
    raw = {**FRAME, "type": "run.status_changed", "data": data}
    decoded = event.validate_json(json.dumps(raw))
    assert json.loads(decoded.model_dump_json(exclude_unset=True))["data"] == data
    for patch in (
        {"data": {**data, "from": "completed"}},
        {"data": {**data, "to": "failed"}},
        {"step_id": STEP},
        {"seq": 0},
        {"seq": 1},
        {"seq": 2**53},
        {"version": True},
        {"occurred_at": "2026-01-01T00:00:00"},
        {"type": "attempt.started", "data": {"attempt": 1}},
    ):
        with pytest.raises(ValidationError):
            event.validate_python({**raw, **patch})


def test_replay_rejects_gaps_cross_turn_duplicates_and_events_after_close():
    start = {**FRAME, "type": "attempt.started", "step_id": STEP, "data": {"attempt": 1}}
    close = {
        **FRAME,
        "event_id": str(uuid4()),
        "type": "turn.closed",
        "seq": 3,
        "data": {"status": "failed", "revision": 3, "warnings": [], "usage": USAGE},
    }
    del close["run_id"]
    EventPage(items=[start, close], next_after=3, has_more=False)
    for patch in ({"seq": 4}, {"turn_id": ROOT}, {"event_id": start["event_id"]}):
        with pytest.raises(ValidationError):
            EventPage(
                items=[start, {**close, **patch}], next_after=patch.get("seq", 3), has_more=False
            )
    with pytest.raises(ValidationError):
        EventPage(items=[close], next_after=3, has_more=True)


def test_snapshot_checks_run_tree_attempt_history_and_tool_correlation():
    root = {
        "turn_id": TURN,
        "run_id": ROOT,
        "agent_id": "main",
        "agent_revision": "v1",
        "parent_step_id": None,
        "parent_run_id": None,
        "status": "running",
        "budget": {
            "timeout_ms": 1000,
            "max_iterations": 5,
            "max_tool_calls": 5,
            "max_depth": 2,
            "max_concurrency": 3,
            "max_tokens": 1000,
        },
        "usage": USAGE,
        "allowed_actions": [],
    }
    child = {
        **root,
        "run_id": CHILD,
        "parent_run_id": ROOT,
        "parent_step_id": STEP,
        "failure_policy": "required",
    }
    delegate = {
        "step_id": STEP,
        "run_id": ROOT,
        "kind": "delegate",
        "name": "research",
        "status": "running",
        "attempts": [{"attempt": 1, "status": "running"}],
    }
    model = {
        "step_id": str(uuid4()),
        "run_id": CHILD,
        "kind": "model",
        "name": "choose",
        "iteration": 1,
        "status": "completed",
        "attempts": [{"attempt": 1, "status": "completed", "duration_ms": 12}],
    }
    tool = {
        "step_id": str(uuid4()),
        "run_id": CHILD,
        "kind": "tool",
        "name": "read",
        "iteration": 1,
        "caused_by_step_id": model["step_id"],
        "tool_call_id": "call-1",
        "status": "running",
        "attempts": [
            {
                "attempt": 1,
                "status": "failed",
                "duration_ms": 100,
                "error": {"code": "timeout", "message": "timeout", "retryable": True},
            },
            {"attempt": 2, "status": "running"},
        ],
    }
    snapshot = {
        "turn_id": TURN,
        "root_run_id": ROOT,
        "status": "running",
        "revision": 2,
        "through_seq": 18,
        "runs": [root, child],
        "steps": [delegate, model, tool],
        "messages": [],
        "pending_approvals": [],
        "artifacts": [],
        "usage": USAGE,
    }
    TurnSnapshot.model_validate(snapshot)
    for patch in (
        {"status": "completed"},
        {
            "status": "waiting",
            "runs": [{**root, "status": "waiting", "wait_reason": "input"}, child],
        },
        {"runs": [root, {**child, "parent_step_id": str(uuid4())}]},
        {"steps": [delegate, model, tool, {**tool, "step_id": str(uuid4())}]},
        {"steps": [delegate, model, {**tool, "attempts": tool["attempts"][1:]}]},
        {
            "steps": [
                delegate,
                model,
                {**tool, "attempts": [model["attempts"][0], tool["attempts"][1]]},
            ]
        },
        {"steps": [delegate, model, {**tool, "iteration": 2}]},
    ):
        with pytest.raises(ValidationError):
            TurnSnapshot.model_validate({**snapshot, **patch})


def test_approval_waits_on_step_not_necessarily_the_whole_turn():
    raw = {
        **BASE,
        "type": "approval.respond",
        "turn_id": TURN,
        "expected_revision": 2,
        "data": {"request_id": str(uuid4()), "decision": "approve"},
    }
    approve = command.validate_python(raw)
    validate_control(approve, turn_id=approve.turn_id, revision=2, status=RunStatus.RUNNING)
    with pytest.raises(ValidationError):
        command.validate_python({**raw, "data": {**raw["data"], "decision": "expired"}})
    with pytest.raises(InvalidTransition):
        validate_control(approve, turn_id=approve.turn_id, revision=2, status=RunStatus.CANCELLING)


def test_export_resolves_discriminators_and_references():
    schema = export_schema()
    roots = {entry["title"]: entry for entry in schema["oneOf"]}
    for name in ("Command", "Event"):
        discriminator = roots[name]["discriminator"]
        assert discriminator["propertyName"] == "type"
        for tag, ref in discriminator["mapping"].items():
            model = schema["$defs"][ref.split("/")[-1]]
            assert model["properties"]["type"]["const"] == tag
    assert "from" in schema["$defs"]["RunChange"]["required"]
