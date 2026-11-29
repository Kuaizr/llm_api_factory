"""Typed, transport-neutral values for a stateless text and function-tool turn."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from .messages_chat import UnsupportedProtocolFeature


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    text: str


OutputBlock = Text | ToolCall
Block = OutputBlock | ToolResult


@dataclass(frozen=True)
class Turn:
    role: Literal["user", "assistant"]
    blocks: tuple[Block, ...]


@dataclass(frozen=True)
class Tool:
    name: str
    parameters: dict[str, Any]
    description: str | None = None
    strict: bool | None = None


@dataclass(frozen=True)
class ToolChoice:
    mode: Literal["auto", "none", "required", "named"]
    name: str | None = None


@dataclass(frozen=True)
class TurnRequest:
    turns: tuple[Turn, ...]
    instructions: tuple[Text, ...] = ()
    tools: tuple[Tool, ...] | None = None
    tool_choice: ToolChoice | None = None
    parallel_tool_calls: bool | None = None
    max_tokens: int | None = None
    temperature: int | float | None = None
    top_p: int | float | None = None
    stream: bool | None = None
    stop_sequences: tuple[str, ...] = ()


class Finish(str, Enum):
    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"


@dataclass(frozen=True)
class Usage:
    """The input total includes its cached-read and cache-creation subsets."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int | None = None
    cache_creation_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class TurnReply:
    response_id: str
    blocks: tuple[OutputBlock, ...]
    finish: Finish
    usage: Usage
    created_at: int | None = None


def validate_history(turns: tuple[Turn, ...]) -> None:
    """Require complete call/result groups and unambiguous IDs across inline history."""
    pending: set[str] = set()
    issued: set[str] = set()
    if not turns:
        raise UnsupportedProtocolFeature("history: expected a conversation turn")
    for turn in turns:
        if not turn.blocks:
            raise UnsupportedProtocolFeature("history: expected nonempty turn content")
        if turn.role == "assistant" and pending:
            raise UnsupportedProtocolFeature("history: unanswered calls before next assistant turn")
        for block in turn.blocks:
            if isinstance(block, ToolCall):
                if turn.role != "assistant":
                    raise UnsupportedProtocolFeature("history: tool calls require an assistant turn")
                if block.call_id in issued:
                    raise UnsupportedProtocolFeature("history: duplicate tool call ID")
                issued.add(block.call_id)
                pending.add(block.call_id)
            elif isinstance(block, ToolResult):
                if turn.role != "user" or block.call_id not in pending:
                    raise UnsupportedProtocolFeature("history: orphan or duplicate tool result")
                pending.remove(block.call_id)
            elif turn.role == "user" and pending:
                raise UnsupportedProtocolFeature("history: tool results must precede subsequent user text")
    if pending:
        raise UnsupportedProtocolFeature("history: unanswered calls; supply every tool result inline")


def validate_reply(blocks: tuple[OutputBlock, ...], finish: Finish) -> None:
    calls: set[str] = set()
    for block in blocks:
        if isinstance(block, ToolCall):
            if block.call_id in calls:
                raise UnsupportedProtocolFeature("output: duplicate tool call ID")
            calls.add(block.call_id)
    if calls and finish == Finish.LENGTH:
        raise UnsupportedProtocolFeature("finish: token-truncated function calls cannot be translated")
    if bool(calls) != (finish == Finish.TOOL_CALLS):
        raise UnsupportedProtocolFeature("finish: inconsistent tool call finish and output")
