import asyncio
import json
import multiprocessing
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Run, RuntimeOutbox, StepAttempt, Turn, User
from app.protocol.commands import CreateTurn
from app.protocol.common import Usage
from app.protocol.events import (
    AttemptResult,
    RunChange,
    RunIdentity,
    StepChange,
    StepIdentity,
    TurnResult,
)
from app.protocol.lifecycle import InvalidTransition
from app.protocol.snapshots import Budget
from app.repositories.runtime import LeaseLost, RuntimeRepository
from app.services.runtime_stream import open_event_stream
from app.services.runtime_worker import RuntimeWorker

URL = os.getenv("ORBIT_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires migrated ORBIT_TEST_DATABASE_URL")
BUDGET = Budget(
    timeout_ms=1000,
    max_iterations=3,
    max_tool_calls=4,
    max_depth=2,
    max_concurrency=2,
    max_tokens=1000,
)


def command():
    return CreateTurn.model_validate(
        {
            "version": 1,
            "command_id": uuid4(),
            "type": "turn.create",
            "data": {"trigger": "api", "agent_id": "test", "input": {"query": "hello"}},
        }
    )


@asynccontextmanager
async def database():
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    users = [uuid4(), uuid4()]

    @asynccontextmanager
    async def transaction(user=0):
        async with sessions.begin() as session:
            yield RuntimeRepository(session, users[user])

    try:
        async with sessions.begin() as session:
            session.add_all(
                User(id=u, email=f"{u}@example.org", password_hash="test") for u in users
            )
        yield transaction
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(User).where(User.id.in_(users)))
        await engine.dispose()


def _crash_after_claim(user_id):
    async def crash(lease):
        os._exit(73)

    engine = create_async_engine(URL)
    worker = RuntimeWorker(
        async_sessionmaker(engine), user_id, agent_id="test", agent_revision="v1",
        execute=crash, ttl=timedelta(seconds=1),
    )
    asyncio.run(worker.run_once())


@pytest.mark.parametrize("crash", [False, True])
def test_competing_workers_commit_one_result(crash):
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
                user_id = repo.user_id
                sessions = async_sessionmaker(repo.session.bind)

            if crash:
                process = multiprocessing.get_context("spawn").Process(
                    target=_crash_after_claim, args=(user_id,)
                )
                process.start()
                try:
                    await asyncio.to_thread(process.join, 15)
                    assert process.exitcode == 73
                finally:
                    if process.is_alive():
                        process.kill()
                        await asyncio.to_thread(process.join)
                    process.close()
                async with tx() as repo:
                    turn = await repo.session.get(Turn, receipt.turn_id)
                    assert turn.lease_generation == 1 and turn.result is None
                    assert await repo.session.get(RuntimeOutbox, turn.id) is None

            calls = []
            stop = asyncio.Event()

            async def execute(lease):
                calls.append((lease.turn_id, lease.generation))
                stop.set()
                return Usage(input_tokens=1, output_tokens=2, complete=True)

            workers = [
                RuntimeWorker(sessions, user_id, agent_id="test", agent_revision="v1", execute=execute)
                for _ in range(4)
            ]
            await asyncio.wait_for(asyncio.gather(*(
                worker.run(stop, poll_seconds=0.05) for worker in workers
            )), timeout=8)
            assert calls == [(receipt.turn_id, 2 if crash else 1)]
            async with tx() as repo:
                turn = await repo.session.get(Turn, receipt.turn_id)
                assert turn.result["status"] == "completed" and turn.lease_owner is None
                page = await repo.events(receipt.turn_id, after=0, limit=10)
                assert [item.type for item in page.items] == [
                    "turn.created", "run.created", "run.status_changed", "run.status_changed", "turn.closed",
                ]

    asyncio.run(scenario())


def test_worker_recovers_from_disconnect_before_completion():
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
                user_id = repo.user_id
            engine = create_async_engine(URL, pool_size=1, max_overflow=0, pool_pre_ping=False)
            stop = asyncio.Event()
            calls = []

            async def execute(lease):
                calls.append(lease.generation)
                if lease.generation == 1:
                    async with engine.connect() as connection:
                        raw = await connection.get_raw_connection()
                        driver = raw.driver_connection
                    driver.terminate()
                else:
                    stop.set()
                return Usage(input_tokens=1, output_tokens=1, complete=True)

            worker = RuntimeWorker(
                async_sessionmaker(engine), user_id, agent_id="test", agent_revision="v1",
                execute=execute, ttl=timedelta(seconds=1),
            )
            try:
                await asyncio.wait_for(worker.run(stop, poll_seconds=0.05), timeout=6)
                assert calls == [1, 2]
                async with tx() as repo:
                    turn = await repo.session.get(Turn, receipt.turn_id)
                    assert turn.result["status"] == "completed" and turn.lease_generation == 2
                    page = await repo.events(receipt.turn_id, after=0, limit=10)
                    assert [item.type for item in page.items].count("turn.closed") == 1
            finally:
                await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_failure_or_cancellation_wins(cancel):
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
                sessions = async_sessionmaker(repo.session.bind)
                user_id = repo.user_id

            async def execute(lease):
                if not cancel:
                    raise RuntimeError("private executor details")
                async with tx() as controller:
                    await controller.change_run(
                        lease.turn_id, lease.root_run_id,
                        RunChange.model_validate({"from": "running", "to": "cancelling", "revision": 3}),
                    )
                return Usage(input_tokens=0, output_tokens=0, complete=True)

            worker = RuntimeWorker(sessions, user_id, agent_id="test", agent_revision="v1", execute=execute)
            assert await worker.run_once() is not cancel
            assert not await worker.run_once()
            async with tx() as repo:
                turn = await repo.session.get(Turn, receipt.turn_id)
                root = await repo.session.get(Run, receipt.root_run_id)
                assert turn.lease_owner is None and turn.lease_expires_at is None
                if cancel:
                    assert root.status == "cancelling" and turn.closed_at is None
                else:
                    assert root.status == "failed" and turn.result["status"] == "failed"
                    assert root.error["code"] == "executor_failed"
                    assert "private executor details" not in str(root.error)

    asyncio.run(scenario())


def test_worker_crash_heartbeat_and_takeover():
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
                sessions = async_sessionmaker(repo.session.bind, expire_on_commit=False)
                user_id = repo.user_id
            started = asyncio.Event()
            stop = asyncio.Event()
            calls = []

            async def execute(lease):
                calls.append(lease.generation)
                if lease.generation == 1:
                    started.set()
                    await stop.wait()
                stop.set()
                return Usage(input_tokens=1, output_tokens=2, complete=True)

            def worker():
                return RuntimeWorker(
                    sessions, user_id, agent_id="test", agent_revision="v1", execute=execute,
                    ttl=timedelta(seconds=1),
                )

            first = asyncio.create_task(worker().run(stop))
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                async with tx() as repo:
                    initial = (await repo.session.get(Turn, receipt.turn_id)).lease_expires_at
                await asyncio.sleep(1.1)
                async with tx() as repo:
                    assert (await repo.session.get(Turn, receipt.turn_id)).lease_expires_at > initial
                assert not await worker().run_once()
            finally:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            async with tx() as repo:
                await repo.session.execute(update(Turn).where(Turn.id == receipt.turn_id).values(
                    lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=5)
                ))
            await asyncio.wait_for(worker().run(stop), timeout=3)
            assert calls == [1, 2]
            async with tx() as repo:
                turn = await repo.session.get(Turn, receipt.turn_id)
                assert turn.result["status"] == "completed" and turn.lease_owner is None
                assert turn.lease_generation == 2 and turn.lease_expires_at is None
                page = await repo.events(turn.id, after=0, limit=10)
                assert [item.type for item in page.items] == [
                    "turn.created", "run.created", "run.status_changed", "run.status_changed", "turn.closed",
                ]

    asyncio.run(scenario())


def test_lease_takeover_fences_old_generation():
    async def scenario():
        async with database() as tx:
            owner = uuid4()
            ttl = timedelta(seconds=30)

            async def claim(repo, revision="v1"):
                return await repo.claim_root(owner, ttl, agent_id="test", agent_revision=revision)

            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
            async with tx() as repo:
                assert await claim(repo, "v2") is None
                first = await claim(repo)
                assert first and first.generation == 1
                async with tx() as rival:
                    assert await claim(rival) is None
            async with tx() as repo:
                assert await claim(repo) is None
                await RuntimeRepository(repo.session, repo.user_id, lease=first).renew_lease(ttl)
                await repo.session.execute(update(Turn).where(Turn.id == receipt.turn_id).values(
                    lease_expires_at=datetime.now(timezone.utc) - ttl
                ))
            async with tx() as repo:
                with pytest.raises(LeaseLost):
                    await RuntimeRepository(repo.session, repo.user_id, lease=first).renew_lease(ttl)
                second = await claim(repo)
                assert second and second.generation == 2 and second.revision == first.revision
            async with tx() as repo:
                stale = RuntimeRepository(repo.session, repo.user_id, lease=first)
                with pytest.raises(LeaseLost):
                    await stale.change_run(first.turn_id, first.root_run_id, RunChange.model_validate(
                        {"from": "running", "to": "completed", "revision": 3}
                    ))
                page = await repo.events(receipt.turn_id, after=0, limit=10)
                assert [item.type for item in page.items] == ["turn.created", "run.created", "run.status_changed"]

    asyncio.run(scenario())


def test_dispatch_survives_lost_notification_and_rollback():
    async def scenario():
        async with database() as tx:
            request = command()
            async with tx() as repo:
                receipt = await repo.create_turn(request, agent_revision="v1", budget=BUDGET)
                async with tx() as other:
                    assert await other.lock_next_dispatch() is None
            async with tx(1) as other_user:
                assert await other_user.lock_next_dispatch() is None
            with pytest.raises(RuntimeError, match="lost worker"):
                async with tx() as repo:
                    turn = await repo.lock_next_dispatch()
                    assert turn and turn.id == receipt.turn_id
                    async with tx() as other:
                        assert await other.lock_next_dispatch() is None
                    await repo.change_run(
                        turn.id, turn.root_run_id,
                        RunChange.model_validate({"from": "pending", "to": "running", "revision": 2}),
                    )
                    raise RuntimeError("lost worker")
            async with tx() as repo:
                turn = await repo.lock_next_dispatch()
                assert turn and turn.id == receipt.turn_id and turn.revision == 1
                await repo.change_run(
                    turn.id, turn.root_run_id,
                    RunChange.model_validate({"from": "pending", "to": "running", "revision": 2}),
                )
            async with tx() as repo:
                assert await repo.create_turn(request, agent_revision="v1", budget=BUDGET) == receipt
                assert await repo.session.get(RuntimeOutbox, receipt.turn_id) is None
                assert await repo.lock_next_dispatch() is None

    asyncio.run(scenario())


def test_cancel_pending_root_removes_dispatch():
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
                assert await repo.session.get(RuntimeOutbox, receipt.turn_id) is not None
                await repo.change_run(
                    receipt.turn_id,
                    receipt.root_run_id,
                    RunChange.model_validate({"from": "pending", "to": "cancelled", "revision": 2}),
                    result=TurnResult.model_validate({
                        "status": "cancelled", "revision": 2, "warnings": [],
                        "usage": {"input_tokens": None, "output_tokens": None, "complete": False},
                    }),
                )
            async with tx() as repo:
                assert await repo.session.get(RuntimeOutbox, receipt.turn_id) is None
                assert await repo.lock_next_dispatch() is None

    asyncio.run(scenario())


def test_concurrent_acceptance_and_isolation():
    async def scenario():
        async with database() as tx:
            cmd = command()

            async def submit(user=0):
                async with tx(user) as repo:
                    return await repo.create_turn(cmd, agent_revision="v1", budget=BUDGET)

            first, replay = await asyncio.gather(submit(), submit())
            assert first == replay
            assert (await submit(1)).turn_id != first.turn_id
            async with tx(1) as repo:
                with pytest.raises(LookupError):
                    await repo.events(first.turn_id, after=0, limit=5)
            async with tx() as repo:
                conflict = command().model_copy(update={"command_id": cmd.command_id})
                conflict.data.input["query"] = "different"
                with pytest.raises(InvalidTransition, match="idempotency_conflict"):
                    await repo.lock_command(conflict)
                page = await repo.events(first.turn_id, after=0, limit=1)
                assert page.items[0].type == "turn.created" and page.has_more
                page = await repo.events(first.turn_id, after=page.next_after, limit=3)
                assert [item.type for item in page.items] == ["run.created"]
                assert not page.has_more and page.next_after == 2
                with pytest.raises(InvalidTransition, match="cursor_ahead"):
                    await repo.events(first.turn_id, after=3, limit=1)
            with pytest.raises(RuntimeError, match="rollback"):
                async with tx() as repo:
                    other = command()
                    aborted = await repo.create_turn(other, agent_revision="v1", budget=BUDGET)
                    raise RuntimeError("rollback")
            async with tx() as repo:
                assert await repo.lock_command(other) is None
                assert await repo.session.get(Turn, aborted.turn_id) is None

    asyncio.run(scenario())


async def running(repo, cmd):
    receipt = await repo.create_turn(cmd, agent_revision="v1", budget=BUDGET)
    await repo.change_run(
        receipt.turn_id,
        receipt.root_run_id,
        RunChange.model_validate({"from": "pending", "to": "running", "revision": 2}),
    )
    return receipt


def test_stream_replay_and_disconnect():
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await repo.create_turn(command(), agent_revision="v1", budget=BUDGET)
                turn = receipt.turn_id
                sessions = async_sessionmaker(repo.session.bind)
                principal = repo.user_id
                snapshot = await repo.snapshot(turn)
            for invalid in ("-1", "", " 1", "1.0", "+1", "０"):
                with pytest.raises(ValueError):
                    await open_event_stream(sessions, principal, turn, last_event_id=invalid)
            with pytest.raises(LookupError):
                await open_event_stream(sessions, uuid4(), turn)
            with pytest.raises(InvalidTransition, match="cursor_ahead"):
                await open_event_stream(sessions, principal, turn, after="3")
            stream = await open_event_stream(sessions, principal, turn, page_size=1)
            assert (await anext(stream)).startswith("id: 1\n")
            await stream.aclose()
            live = await open_event_stream(sessions, principal, turn, after=str(snapshot.through_seq), poll_seconds=0.01)
            async with tx() as repo:
                assert (await repo.snapshot(turn)).status == "pending"
                await repo.change_run(
                    turn, receipt.root_run_id,
                    RunChange.model_validate({"from": "pending", "to": "running", "revision": 2}),
                )
            frame = await asyncio.wait_for(anext(live), 2)
            assert frame.startswith("id: 3\nevent: run.status_changed\n") and frame.endswith("\n\n")
            assert json.loads(frame.split("data: ")[1])["data"]["from"] == "pending"
            await live.aclose()
            replay = await open_event_stream(sessions, principal, turn, after="99", last_event_id="1", page_size=1)
            assert (await anext(replay)).startswith("id: 2\n")
            assert await anext(replay) == frame
            await replay.aclose()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_retry_close_and_retention(monkeypatch):
    async def scenario():
        async with database() as tx:
            cmd = command()
            async with tx() as repo:
                receipt = await running(repo, cmd)
                turn, run = receipt.turn_id, receipt.root_run_id
                identity = StepIdentity(kind="model", name="choose", iteration=1)
                step = await repo.create_step(turn, run, "choose:1", identity)
                assert await repo.create_step(turn, run, "choose:1", identity) == step
                assert await repo.start_attempt(turn, step) == 1
                retry = StepChange.model_validate({"from": "running", "to": "retrying"})
                failure = AttemptResult.model_validate(
                    {
                        "attempt": 1,
                        "status": "failed",
                        "duration_ms": 20,
                        "error": {"code": "timeout", "message": "timeout", "retryable": True},
                    }
                )
                with pytest.raises(InvalidTransition):
                    await repo.finish_attempt(turn, step, failure, retry)
                await repo.finish_attempt(turn, step, failure, retry, retry_allowed=True)
                assert await repo.start_attempt(turn, step) == 2
                snapshot = await repo.snapshot(turn)
                assert [item.status for item in snapshot.steps[0].attempts] == ["failed", "running"]
                await repo.finish_attempt(
                    turn,
                    step,
                    AttemptResult(attempt=2, status="completed", duration_ms=10),
                    StepChange.model_validate({"from": "running", "to": "completed"}),
                )
                await repo.change_run(
                    turn,
                    run,
                    RunChange.model_validate({"from": "running", "to": "completed", "revision": 3}),
                    result=TurnResult.model_validate(
                        {
                            "status": "completed",
                            "revision": 3,
                            "warnings": [],
                            "usage": {
                                "input_tokens": None,
                                "output_tokens": None,
                                "complete": False,
                            },
                        }
                    ),
                )
            async with tx() as repo:
                with pytest.raises(InvalidTransition, match="turn_closed"):
                    await repo.start_attempt(turn, step)
                final = await repo.snapshot(turn)
                assert final.status == "completed" and final.through_seq == 14
                sessions = async_sessionmaker(repo.session.bind)
                principal = repo.user_id
            stream = await open_event_stream(sessions, principal, turn, after="12", page_size=1)
            assert [item.splitlines()[0] async for item in stream] == ["id: 13", "id: 14"]
            from fastapi import FastAPI
            from httpx import ASGITransport, AsyncClient

            from app.api.v1 import runtime

            app = FastAPI()
            app.include_router(runtime.router)
            monkeypatch.setattr(runtime, "AsyncSessionLocal", sessions)
            path = f"/runtime/v1/turns/{turn}"
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                assert (await client.get(path)).status_code in (401, 403)
                app.dependency_overrides[runtime.principal_id] = lambda: principal
                assert (await client.get(path)).json()["through_seq"] == 14
                assert (await client.get(f"/runtime/v1/runs/{run}")).json()["status"] == "completed"
                assert len((await client.get(f"/runtime/v1/steps/{step}")).json()["attempts"]) == 2
                assert (await client.get(path + "/events?after=12&limit=1")).json()["next_after"] == 13
                assert (await client.get(path + "/events?after=-1")).status_code == 422
                assert (await client.get(path + "/stream?after=15")).status_code == 409
                response = await client.get(path + "/stream?after=15", headers={"Last-Event-ID": "13"})
                assert response.headers["content-type"].startswith("text/event-stream")
                assert response.text.startswith("id: 14\nevent: turn.closed\n")
                app.dependency_overrides[runtime.principal_id] = uuid4
                assert (await client.get(f"/runtime/v1/steps/{step}")).status_code == 404
                assert (await client.get(f"/runtime/v1/runs/{run}")).status_code == 404
                assert (await client.get(path)).status_code == 404
                app.dependency_overrides[runtime.principal_id] = lambda: principal
            async with tx() as repo:
                attempts = await repo.session.scalars(
                    select(StepAttempt.status)
                    .where(StepAttempt.step_id == step)
                    .order_by(StepAttempt.attempt)
                )
                assert list(attempts) == ["failed", "completed"]
                await repo.prune_events()
                page = await repo.events(turn, after=0, limit=100)
                assert [e.seq for e in page.items] == list(range(1, 15))
                assert page.items[-1].type == "turn.closed"
                assert (await repo.events(turn, after=14, limit=1)).next_after == 14
                await repo.session.execute(
                    update(Turn)
                    .where(Turn.id == turn)
                    .values(closed_at=datetime.now(timezone.utc) - timedelta(days=8))
                )
                await repo.prune_events()
                with pytest.raises(InvalidTransition, match="cursor_expired"):
                    await repo.events(turn, after=0, limit=1)
                assert await repo.lock_command(cmd) == receipt
                assert (await repo.session.get(Turn, turn)).result["status"] == "completed"
                assert await repo.snapshot(turn) == final
            with pytest.raises(InvalidTransition, match="cursor_expired"):
                await open_event_stream(sessions, principal, turn, after="13")
            stream = await open_event_stream(sessions, principal, turn, after="14")
            assert [item async for item in stream] == []
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                assert (await client.get(path + "/stream?after=13")).status_code == 410

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_parallel_steps_and_delegate_constraints():
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await running(repo, command())
                turn, run = receipt.turn_id, receipt.root_run_id

            async def create(key):
                async with tx() as repo:
                    return await repo.create_step(
                        turn, run, key, StepIdentity(kind="delegate", name=key)
                    )

            left, right = await asyncio.gather(create("left"), create("right"))
            assert left != right
            async with tx() as repo:
                page = await repo.events(turn, after=3, limit=5)
                assert [event.seq for event in page.items] == [4, 5]
                await repo.start_attempt(turn, left)
                identity = RunIdentity(
                    agent_id="worker",
                    agent_revision="v1",
                    parent_run_id=run,
                    parent_step_id=left,
                    failure_policy="required",
                )
                child = await repo.create_child(turn, identity)
                assert await repo.create_child(turn, identity) == child
                other = await running(repo, command())
                with pytest.raises(LookupError):
                    await repo.start_attempt(other.turn_id, right)
                with pytest.raises(InvalidTransition, match="delegate_conflict"):
                    await repo.create_child(
                        turn, identity.model_copy(update={"agent_revision": "v2"})
                    )
            with pytest.raises(IntegrityError):
                async with tx() as repo:
                    repo.session.add(
                        Run(id=uuid4(), turn_id=turn, agent_id="extra", agent_revision="v1")
                    )
            with pytest.raises(IntegrityError):
                async with tx() as repo:
                    repo.session.add(
                        StepAttempt(step_id=left, attempt=2, started_at=datetime.now(timezone.utc))
                    )

    asyncio.run(scenario())


def test_cancelling_rejects_late_success_and_can_drain_idle_steps():
    async def scenario():
        async with database() as tx, tx() as repo:
            receipt = await running(repo, command())
            turn, run = receipt.turn_id, receipt.root_run_id
            identity = StepIdentity(kind="tool", name="lookup")
            active = await repo.create_step(turn, run, "a", identity)
            pending = await repo.create_step(turn, run, "b", identity)
            await repo.start_attempt(turn, active)
            await repo.change_run(
                turn,
                run,
                RunChange.model_validate({"from": "running", "to": "cancelling", "revision": 3}),
            )
            late = AttemptResult(attempt=1, status="completed", duration_ms=15)
            with pytest.raises(InvalidTransition):
                await repo.finish_attempt(
                    turn,
                    active,
                    late,
                    StepChange.model_validate({"from": "running", "to": "completed"}),
                )
            await repo.finish_attempt(
                turn,
                active,
                late,
                StepChange.model_validate({"from": "running", "to": "cancelled"}),
            )
            await repo.end_idle_step(
                turn, pending, StepChange.model_validate({"from": "pending", "to": "cancelled"})
            )
            await repo.change_run(
                turn,
                run,
                RunChange.model_validate({"from": "cancelling", "to": "cancelled", "revision": 4}),
                result=TurnResult.model_validate(
                    {
                        "status": "cancelled",
                        "revision": 4,
                        "warnings": [],
                        "usage": {"input_tokens": None, "output_tokens": None, "complete": False},
                    }
                ),
            )
            page = await repo.events(turn, after=0, limit=50)
            assert page.items[-1].data.status == "cancelled"
            assert not any(
                e.type == "step.status_changed" and e.data.to == "completed" for e in page.items
            )

    asyncio.run(scenario())


def test_cancel_and_completion_have_one_winner():
    async def scenario():
        async with database() as tx:
            async with tx() as repo:
                receipt = await running(repo, command())
            turn, run = receipt.turn_id, receipt.root_run_id

            async def submit(target):
                change = RunChange.model_validate({"from": "running", "to": target, "revision": 3})
                result = None
                if target == "completed":
                    result = TurnResult.model_validate(
                        {
                            "status": target,
                            "revision": 3,
                            "warnings": [],
                            "usage": {"input_tokens": 1, "output_tokens": 2, "complete": True},
                        }
                    )
                try:
                    async with tx() as repo:
                        await repo.change_run(turn, run, change, result=result)
                except InvalidTransition as exc:
                    assert str(exc) in ("turn_closed", "revision_conflict")
                    return None
                return target

            outcomes = await asyncio.gather(submit("cancelling"), submit("completed"))
            assert outcomes.count(None) == 1
            winner = next(item for item in outcomes if item)
            async with tx() as repo:
                page = await repo.events(turn, after=3, limit=10)
                assert page.items[0].data.to == winner
                assert len(page.items) == (2 if winner == "completed" else 1)
                assert (await repo.session.get(Run, run)).status == winner
                with pytest.raises(InvalidTransition):
                    await repo.create_step(
                        turn, run, "late", StepIdentity(kind="tool", name="late")
                    )

    asyncio.run(scenario())
