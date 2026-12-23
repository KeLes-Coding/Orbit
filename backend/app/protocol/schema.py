"""Run `python -m app.protocol.schema` to emit one self-contained JSON Schema."""

import json

from pydantic import TypeAdapter

from .commands import Command, CommandReceipt
from .common import ErrorResponse
from .events import Event, EventPage
from .snapshots import ActiveTurnSummary, RunSnapshot, StepSnapshot, TurnSnapshot


CONTRACTS = {
    "Command": Command,
    "CommandReceipt": CommandReceipt,
    "ErrorResponse": ErrorResponse,
    "Event": Event,
    "EventPage": EventPage,
    "ActiveTurns": tuple[ActiveTurnSummary, ...],
    "TurnSnapshot": TurnSnapshot,
    "RunSnapshot": RunSnapshot,
    "StepSnapshot": StepSnapshot,
}


def export_schema() -> dict:
    roots, schema = TypeAdapter.json_schemas(
        [(name, "validation", TypeAdapter(model)) for name, model in CONTRACTS.items()],
        title="Orbit Runtime Protocol v1",
    )
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["oneOf"] = [{"title": name, **definition} for (name, _), definition in roots.items()]
    return schema


if __name__ == "__main__":
    print(json.dumps(export_schema(), indent=2, ensure_ascii=False))
