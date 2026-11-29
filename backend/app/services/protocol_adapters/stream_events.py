"""Transport-neutral text, tool and lifecycle events for a streamed turn."""

from dataclasses import dataclass
from typing import Any

from .turn import Finish, Usage


@dataclass(frozen=True)
class Begin:
    response_id: str
    created_at: int | None = None
    usage: Usage | None = None


@dataclass(frozen=True)
class ToolHeader:
    call_id: str
    name: str


@dataclass(frozen=True)
class OpenBlock:
    key: int
    tool: ToolHeader | None = None


@dataclass(frozen=True)
class Fragment:
    key: int
    value: str


@dataclass(frozen=True)
class CloseBlock:
    key: int
    arguments: str | None = None


@dataclass(frozen=True)
class End:
    finish: Finish
    usage: Usage | None
    native_usage: dict[str, Any] | None


StreamEvent = Begin | OpenBlock | Fragment | CloseBlock | End
