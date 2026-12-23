import asyncio
from collections.abc import AsyncIterator
from time import monotonic
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.protocol.events import EventPage
from app.repositories.runtime import RuntimeRepository


def stream_cursor(after: str, last_event_id: str | None) -> int:
    value = last_event_id if last_event_id is not None else after
    if not value.isascii() or not value.isdecimal():
        raise ValueError("invalid cursor")
    digits = value.lstrip("0")
    return int(digits or "0") if len(digits) <= 19 else 2**63


async def open_event_stream(
    sessions: async_sessionmaker[AsyncSession],
    user_id: UUID,
    turn_id: UUID,
    *,
    after: str = "0",
    last_event_id: str | None = None,
    page_size: int = 100,
    poll_seconds: float = 1.0,
) -> AsyncIterator[str]:
    if poll_seconds <= 0:
        raise ValueError("invalid poll interval")

    async def read(cursor: int) -> tuple[EventPage, bool]:
        async with sessions.begin() as session:
            return await RuntimeRepository(session, user_id).event_batch(
                turn_id, after=cursor, limit=page_size
            )

    async def frames(page: EventPage, done: bool) -> AsyncIterator[str]:
        last_write = monotonic()
        while True:
            for event in page.items:
                data = event.model_dump_json(by_alias=True)
                yield f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"
                last_write = monotonic()
            if done:
                return
            if not page.items:
                if monotonic() - last_write >= 15:
                    yield ": keep-alive\n\n"
                    last_write = monotonic()
                await asyncio.sleep(poll_seconds)
            page, done = await read(page.next_after)

    return frames(*await read(stream_cursor(after, last_event_id)))