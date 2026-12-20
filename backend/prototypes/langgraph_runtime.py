"""P0.4: run with python -m pytest -s prototypes/langgraph_runtime.py (Python 3.11+)."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from multiprocessing import get_context
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.protocol.common import RunStatus
from app.protocol.lifecycle import InvalidTransition, RunFacts, validate_run_transition


def thread():
    return {"configurable": {"thread_id": str(uuid4())}}


class Chat(TypedDict, total=False):
    path: list[str]
    answer: str


def chat(saver):
    graph = StateGraph(Chat)
    graph.add_node("model", lambda state: {"answer": state["path"][-1].upper()})
    graph.add_edge(START, "model")
    graph.add_edge("model", END)
    return graph.compile(checkpointer=saver)


def test_independent_roots_and_context_cost(tmp_path):
    db = str(tmp_path / "chat.db")
    a, b, followup = thread(), thread(), thread()
    with SqliteSaver.from_conn_string(db) as saver, ThreadPoolExecutor(2) as pool:
        graph = chat(saver)
        calls = [
            pool.submit(graph.invoke, {"path": ["shared", leaf]}, config, durability="sync")
            for leaf, config in [("a", a), ("b", b)]
        ]
        for call in calls:
            call.result()

    with SqliteSaver.from_conn_string(db) as saver:
        graph = chat(saver)
        selected = graph.get_state(a)
        assert selected.values == {"path": ["shared", "a"], "answer": "A"}
        assert graph.get_state(b).values == {"path": ["shared", "b"], "answer": "B"}
        path = [*selected.values["path"], selected.values["answer"], "next"]
        result = graph.invoke({"path": path}, followup, durability="sync")
        assert result == {"path": ["shared", "a", "A", "next"], "answer": "NEXT"}
        assert graph.get_state(a).config == selected.config

        # Count serialized payload bytes, not database pages, indexes or WAL.
        sizes = []
        for length in (0, 65536):
            config = thread()
            graph.invoke({"path": ["x" * length, "ask"]}, config, durability="sync")
            size = saver.conn.execute(
                """SELECT (SELECT sum(length(checkpoint)) FROM checkpoints WHERE thread_id=:id)
                        + (SELECT sum(length(value)) FROM writes WHERE thread_id=:id)""",
                {"id": config["configurable"]["thread_id"]},
            ).fetchone()[0]
            sizes.append(size)
        assert sizes[1] > sizes[0]
        print(f"64 KiB additional input: {sizes[1] - sizes[0]} extra serialized bytes")


class Approvals(TypedDict, total=False):
    task: str
    left: str
    right: str


class LeftDecision(TypedDict):
    left: str


class RightDecision(TypedDict):
    right: str


def approval_branch(name, output, decisions):
    def approve(state):
        answer = interrupt({"branch": name, "task": state["task"]})
        decisions.append((name, answer))
        return {name: answer}

    # Returning the entire input would make both children write the shared task channel.
    child = StateGraph(Approvals, output_schema=output)
    child.add_node("approve", approve)
    child.add_edge(START, "approve")
    child.add_edge("approve", END)
    return child.compile()


def parallel(saver, decisions):
    graph = StateGraph(Approvals)
    for name, output in [("left", LeftDecision), ("right", RightDecision)]:
        graph.add_node(name, approval_branch(name, output, decisions))
        graph.add_edge(START, name)
        graph.add_edge(name, END)
    return graph.compile(checkpointer=saver)


def test_resume_one_subgraph_at_a_time(tmp_path):
    db = str(tmp_path / "parallel.db")
    config = thread()
    decisions = []
    with SqliteSaver.from_conn_string(db) as saver:
        graph = parallel(saver, decisions)
        graph.invoke({"task": "review"}, config, durability="sync")
        state = graph.get_state(config, subgraphs=True)
        ids = {item.value["branch"]: item.id for item in state.interrupts}
        assert set(ids) == {"left", "right"} and len(set(ids.values())) == 2
        refs = {task.name: task.state.config["configurable"] for task in state.tasks}
        assert len({ref["checkpoint_ns"] for ref in refs.values()}) == 2
        for ref in refs.values():
            assert ref["thread_id"] == config["configurable"]["thread_id"]
            assert ref["checkpoint_id"] and ref["checkpoint_ns"]

    for branch, answer in [("right", "reject"), ("left", "approve")]:
        with SqliteSaver.from_conn_string(db) as saver:
            assert saver.get({"configurable": refs[branch]}) is not None
            graph = parallel(saver, decisions)
            graph.invoke(Command(resume={ids[branch]: answer}), config, durability="sync")
            state = graph.get_state(config)
            if branch == "right":
                assert decisions == [("right", "reject")]
                assert [item.id for item in state.interrupts] == [ids["left"]]
    assert decisions == [("right", "reject"), ("left", "approve")]
    assert not state.next and not state.interrupts
    assert state.values == {"task": "review", "left": "approve", "right": "reject"}


class Write(TypedDict, total=False):
    key: str
    receipt: str


def execute(directory: Path, config, key: str, crash=None):
    def stop_at(point):
        if crash == point:
            os._exit(75)  # Only in the disposable worker, without flushing Python state.

    with (
        SqliteSaver.from_conn_string(str(directory / "graph.db")) as saver,
        closing(sqlite3.connect(directory / "orbit.db", check_same_thread=False)) as orbit,
        closing(sqlite3.connect(directory / "external.db", check_same_thread=False)) as tool,
    ):
        orbit.execute("CREATE TABLE IF NOT EXISTS steps (key TEXT PRIMARY KEY, status, receipt)")
        tool.execute("CREATE TABLE IF NOT EXISTS effects (key, receipt)")

        def write(state):
            key = state["key"]
            status, receipt = orbit.execute(
                "SELECT status, receipt FROM steps WHERE key=?", (key,)
            ).fetchone()
            if receipt is not None:
                return {"receipt": receipt}
            if status != "ready":
                with orbit:
                    orbit.execute("UPDATE steps SET status='unknown' WHERE key=?", (key,))
                validate_run_transition(
                    RunStatus.INTERRUPTED,
                    RunStatus.RUNNING,
                    RunFacts(recovery_verified=True, unresolved_effects=True),
                )
                raise AssertionError("unverified write replayed")
            with orbit:
                orbit.execute("UPDATE steps SET status='sent' WHERE key=?", (key,))
            receipt = str(uuid4())
            with tool:
                tool.execute("INSERT INTO effects VALUES (?, ?)", (key, receipt))
            stop_at("effect")
            with orbit:
                orbit.execute(
                    "UPDATE steps SET status='saved', receipt=? WHERE key=?", (receipt, key)
                )
            stop_at("result")
            return {"receipt": receipt}

        builder = StateGraph(Write)
        builder.add_node("write", write)
        builder.add_edge(START, "write")
        builder.add_edge("write", END)
        graph = builder.compile(checkpointer=saver)
        with orbit:
            orbit.execute("INSERT OR IGNORE INTO steps VALUES (?, 'ready', NULL)", (key,))
        stop_at("intent")
        state = graph.get_state(config)
        if not state.values or state.next:
            graph.invoke(None if state.values else {"key": key}, config, durability="sync")
            state = graph.get_state(config)
        stop_at("checkpoint")
        assert not state.next and state.values["key"] == key
        with orbit:
            updated = orbit.execute(
                """UPDATE steps SET status='completed'
                   WHERE key=? AND status IN ('saved','completed') AND receipt=?""",
                (key, state.values["receipt"]),
            )
            if not updated.rowcount:
                orbit.execute("UPDATE steps SET status='interrupted' WHERE key=?", (key,))
        if not updated.rowcount:
            raise InvalidTransition("checkpoint result cannot be verified")
        return state.values


@pytest.mark.parametrize("point", ["intent", "effect", "result", "checkpoint", "missing_proof"])
def test_process_loss(tmp_path, point):
    config = thread()
    key = f"{uuid4()}:write:1"
    crash = "checkpoint" if point == "missing_proof" else point
    worker = get_context("spawn").Process(target=execute, args=(tmp_path, config, key, crash))
    worker.start()
    worker.join(30)
    if worker.is_alive():
        worker.terminate()
        worker.join()
        pytest.fail("crash point not reached")
    assert worker.exitcode == 75
    with (
        closing(sqlite3.connect(tmp_path / "orbit.db")) as orbit,
        closing(sqlite3.connect(tmp_path / "external.db")) as tool,
    ):
        with SqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            checkpoint = saver.get(config)
            if crash == "intent":
                assert checkpoint is None
            else:
                assert ("receipt" in checkpoint["channel_values"]) == (crash == "checkpoint")
        if point == "missing_proof":
            with orbit:
                orbit.execute("UPDATE steps SET receipt=NULL")
            with pytest.raises(InvalidTransition, match="cannot be verified"):
                execute(tmp_path, config, key)
            assert orbit.execute("SELECT status FROM steps").fetchone() == ("interrupted",)
        elif point == "effect":
            for _ in range(2):
                with pytest.raises(InvalidTransition, match="external effects"):
                    execute(tmp_path, config, key)
            assert orbit.execute("SELECT status, receipt FROM steps").fetchall() == [
                ("unknown", None)
            ]
        else:
            result = execute(tmp_path, config, key)
            assert execute(tmp_path, config, key) == result
            assert orbit.execute("SELECT key, status, receipt FROM steps").fetchall() == [
                (result["key"], "completed", result["receipt"])
            ]
            assert tool.execute("SELECT receipt FROM effects").fetchone() == (result["receipt"],)
        assert tool.execute("SELECT count(*) FROM effects").fetchone() == (1,)
