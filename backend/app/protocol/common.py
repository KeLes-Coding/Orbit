from datetime import timedelta
from enum import Enum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StringConstraints,
    model_validator,
)

MAX_SAFE_INTEGER = 2**53 - 1
Positive = Annotated[int, Field(strict=True, gt=0, le=MAX_SAFE_INTEGER)]
Count = Annotated[int, Field(strict=True, ge=0, le=MAX_SAFE_INTEGER)]
Text = Annotated[str, StringConstraints(pattern=r"\S")]
Trigger = Literal["chat", "api", "schedule"]
Decision = Literal["approve", "reject"]
Role = Literal["assistant", "user", "system", "tool"]
FinalMessageStatus = Literal["completed", "partial", "failed", "cancelled"]


def require_utc(value: AwareDatetime) -> AwareDatetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("expected UTC timestamp")
    return value


def timestamp_input(value: object) -> object:
    if isinstance(value, (int, float)) or (isinstance(value, str) and "T" not in value):
        raise ValueError("expected RFC 3339 timestamp")
    return value


Timestamp = Annotated[
    AwareDatetime,
    BeforeValidator(timestamp_input),
    AfterValidator(require_utc),
    Field(json_schema_extra={"pattern": r"T.*(?:[Zz]|[+-]00:00)$"}),
]


def require_one(value: object) -> object:
    if type(value) is not int or value != 1:
        raise ValueError("expected integer 1")
    return value


One = Annotated[Literal[1], BeforeValidator(require_one)]


class ProtocolModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)


class RunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    INTERRUPTED = "interrupted"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class StepKind(str, Enum):
    MODEL = "model"
    TOOL = "tool"
    DELEGATE = "delegate"


class FailurePolicy(str, Enum):
    REQUIRED = "required"
    BEST_EFFORT = "best_effort"


class ErrorDetail(ProtocolModel):
    code: Text
    message: Text
    retryable: StrictBool
    details: dict[str, JsonValue] | None = None


class ErrorResponse(ErrorDetail):
    request_id: UUID


class Usage(ProtocolModel):
    input_tokens: Count | None
    output_tokens: Count | None
    complete: StrictBool

    @model_validator(mode="after")
    def validate_counts(self):
        if self.complete and None in (self.input_tokens, self.output_tokens):
            raise ValueError("complete usage requires both token counts")
        return self
