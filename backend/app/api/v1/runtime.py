from contextlib import contextmanager
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import AsyncSessionLocal, get_db_session
from app.models.user import User
from app.protocol.commands import CancelTurn, ChatRequest, Command, CommandReceipt, CreateTurn, NewChat
from app.protocol.events import EventPage
from app.protocol.lifecycle import InvalidTransition
from app.protocol.snapshots import ActiveTurnSummary, Budget, RunSnapshot, StepSnapshot, TurnSnapshot
from app.repositories.runtime import RuntimeRepository
from app.services.runtime import accept_turn
from app.services.runtime_stream import open_event_stream, stream_cursor

class RuntimeRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def dispatch(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                status, code = 422, "invalid_request"
            except StarletteHTTPException as exc:
                status = exc.status_code
                code = "unauthenticated" if status == 401 else str(exc.detail)
            body = {"code": code, "message": code, "retryable": False, "request_id": str(uuid4())}
            if hasattr(request.state, "revision"):
                body["details"] = {"revision": request.state.revision}
            return JSONResponse(body, status_code=status)

        return dispatch


router = APIRouter(prefix="/runtime/v1", tags=["runtime"], route_class=RuntimeRoute)


async def principal_id(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UUID:
    identity = user.id
    await session.rollback()
    return identity


Principal = Annotated[UUID, Depends(principal_id)]


@contextmanager
def runtime_errors():
    try:
        yield
    except InvalidTransition as exc:
        raise HTTPException(410 if str(exc) == "cursor_expired" else 409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, "not_found") from exc
    except ValueError as exc:
        if str(exc) in {"model_unavailable", "unsupported_reasoning", "invalid_thinking_budget",
                        "invalid_reasoning_profile", "invalid_reasoning_profiles", "invalid_provider_options"}:
            raise HTTPException(422, str(exc)) from exc
        if str(exc) != "invalid cursor":
            raise
        raise HTTPException(422, "invalid_cursor") from exc


async def authorize_chat(session: AsyncSession, user_id: UUID, command: CreateTurn) -> None:
    data = command.data
    if not isinstance(data, ChatRequest) or data.agent_id != "chat":
        raise HTTPException(403, "unsupported_agent")
    if isinstance(data.input, NewChat):
        if data.input.chat_mode != "chat":
            raise HTTPException(422, "unsupported_chat_mode")
    else:
        from app.repositories.conversation import ConversationRepository

        if not await ConversationRepository(session).get_active(
            user_id=user_id, conversation_id=data.input.conversation_id
        ):
            raise HTTPException(404, "not_found")


@router.post("/commands", status_code=202)
async def commands(request: Request, command: Command, user_id: Principal) -> CommandReceipt:
    with runtime_errors():
        if isinstance(command, CreateTurn):
            return await accept_turn(
                AsyncSessionLocal, user_id, command, authorize=authorize_chat, agent_revision="v1",
                budget=Budget(timeout_ms=120000, max_iterations=1, max_tool_calls=0, max_depth=0,
                              max_concurrency=1, max_tokens=8192),
            )
        if isinstance(command, CancelTurn):
            async with AsyncSessionLocal.begin() as session:
                repo = RuntimeRepository(session, user_id)
                try:
                    return await repo.cancel_chat(command)
                except InvalidTransition as exc:
                    if str(exc) == "revision_conflict":
                        request.state.revision = (await repo.snapshot(command.turn_id)).revision
                    raise
        raise HTTPException(422, "unsupported_command")


@router.get("/turns")
async def active_turns(conversation_id: UUID, active: Literal["true"], user_id: Principal) -> list[ActiveTurnSummary]:
    with runtime_errors():
        async with AsyncSessionLocal.begin() as session:
            return await RuntimeRepository(session, user_id).active_turns(conversation_id)


@router.get("/turns/{turn_id}")
async def snapshot(turn_id: UUID, user_id: Principal) -> TurnSnapshot:
    with runtime_errors():
        async with AsyncSessionLocal.begin() as session:
            return await RuntimeRepository(session, user_id).snapshot(turn_id)


@router.get("/runs/{run_id}")
async def run_snapshot(run_id: UUID, user_id: Principal) -> RunSnapshot:
    with runtime_errors():
        async with AsyncSessionLocal.begin() as session:
            return await RuntimeRepository(session, user_id).run_snapshot(run_id)


@router.get("/steps/{step_id}")
async def step_snapshot(step_id: UUID, user_id: Principal) -> StepSnapshot:
    with runtime_errors():
        async with AsyncSessionLocal.begin() as session:
            return await RuntimeRepository(session, user_id).step_snapshot(step_id)


@router.get("/turns/{turn_id}/events")
async def events(
    turn_id: UUID, user_id: Principal, after: str = "0", limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> EventPage:
    with runtime_errors():
        cursor = stream_cursor(after, None)
        async with AsyncSessionLocal.begin() as session:
            return await RuntimeRepository(session, user_id).events(turn_id, after=cursor, limit=limit)


@router.get("/turns/{turn_id}/stream", response_class=StreamingResponse)
async def stream(
    turn_id: UUID, user_id: Principal, after: str = "0",
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    with runtime_errors():
        frames = await open_event_stream(
            AsyncSessionLocal, user_id, turn_id, after=after, last_event_id=last_event_id, poll_seconds=0.15
        )
    return StreamingResponse(
        frames, media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )