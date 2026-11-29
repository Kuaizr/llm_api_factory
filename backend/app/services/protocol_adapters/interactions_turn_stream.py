"""Google Interactions 3.6.1 native stream reader and writer for neutral events."""

import json
import time
from dataclasses import dataclass, field
from typing import Any

from . import interactions_turn as _codec
from .interactions_chat import created_to_chat, created_to_interactions, response_steps
from .interactions_stream import _EVENT_FIELDS, _LIFECYCLE_FIELDS, _USAGE_COUNTERS, _event, _fields, _text_content
from .messages_responses_stream import _Budget, _array, _count, _dump_arguments, _fail, _json, _object, _text
from .stream_events import Begin, CloseBlock, End, Fragment, OpenBlock, StreamEvent, ToolHeader

_JSON = dict[str, Any]
_MAX_STEPS = 256
_MAX_TOOLS = 128


@dataclass
class _Step:
    key: int
    tool: ToolHeader | None
    fragments: list[str] = field(default_factory=list)
    initial_arguments: bool = False
    closed: bool = False
    snapshot: _JSON | None = None

    def content(self) -> _JSON:
        text = "".join(self.fragments)
        if self.tool is None:
            return {"type": "model_output", "content": [{"type": "text", "text": text}]}
        return {"type": "function_call", "id": self.tool.call_id, "name": self.tool.name,
                "arguments": _object(_json(text))}


class InteractionsReader:
    """Validate step deltas, cumulative usage and the native completed event."""

    def __init__(self) -> None:
        self.id: str | None = None
        self.steps: list[_Step] = []
        self.first_index: int | None = None
        self.calls: set[str] = set()
        self.budget = _Budget()
        self.usage: dict[str, int] | None = None
        self.advisory_status: str | None = None

    def _usage(self, raw: Any) -> None:
        if raw is not None:
            value = _object(raw)
            if self.usage is None:
                self.usage = {}
            for name in _USAGE_COUNTERS:
                if value.get(name) is not None:
                    self.usage[name] = _count(value[name])

    def _lifecycle(self, raw: Any) -> _JSON:
        value = _object(raw)
        _fields(value, _LIFECYCLE_FIELDS)
        if value.get("agent") is not None or value.get("continuation_token") is not None:
            _fail("Agent or resumable Interactions cannot be translated.")
        if value.get("object") not in (None, "interaction"):
            _fail("Invalid Interactions resource type.")
        ident = _text(value.get("id"), nonempty=True)
        if self.id is not None and ident != self.id:
            _fail("Interaction ID changed mid-stream.")
        self._usage(value.get("usage"))
        return value

    def _fragment(self, step: _Step, text: str) -> list[StreamEvent]:
        if not text:
            return []
        self.budget.add(step.fragments, text)
        return [Fragment(step.key, text)]

    def _start(self, index: int, raw: Any) -> list[StreamEvent]:
        if self.first_index is None:
            self.first_index = index
        key = len(self.steps)
        if index != self.first_index + key or index >= _MAX_STEPS:
            _fail("Interaction step indices are out of order or exceed the translation limit.")
        value = _object(raw)
        kind = value.get("type")
        if kind == "model_output":
            _fields(value, {"type", "content", "error"})
            if value.get("error") is not None:
                _fail("Failed Interaction model output cannot be translated.")
            step = _Step(key, None)
            self.steps.append(step)
            output: list[StreamEvent] = [OpenBlock(key)]
            for text in _text_content(value.get("content")):
                output.extend(self._fragment(step, text))
            return output
        if kind != "function_call":
            _fail("Unsupported Interaction step type.")
        _fields(value, {"type", "id", "name", "arguments"})
        ident = _text(value.get("id"), nonempty=True)
        name = _text(value.get("name"), nonempty=True)
        if ident in self.calls or len(self.calls) >= _MAX_TOOLS:
            _fail("Interaction function call IDs are duplicated or exceed the translation limit.")
        self.calls.add(ident)
        self.budget.retain(ident)
        self.budget.retain(name)
        arguments = _object(value.get("arguments"))
        tool = ToolHeader(ident, name)
        step = _Step(key, tool, initial_arguments=bool(arguments))
        self.steps.append(step)
        return [OpenBlock(key, tool), *self._fragment(step, _dump_arguments(arguments) if arguments else "")]

    def _existing(self, index: int) -> _Step:
        relative = index - (self.first_index or 0)
        if not 0 <= relative < len(self.steps) or self.steps[relative].closed:
            _fail("Interaction event refers to a missing or closed step.")
        return self.steps[relative]

    def _delta(self, step: _Step, raw: Any) -> list[StreamEvent]:
        obj = _object(raw)
        if step.tool is None and obj.get("type") == "text":
            _fields(obj, {"type", "text"})
            return self._fragment(step, _text(obj.get("text")))
        if step.tool is not None and obj.get("type") == "arguments_delta" and not step.initial_arguments:
            _fields(obj, {"type", "arguments"})
            return self._fragment(step, _text(obj["arguments"]) if obj.get("arguments") is not None else "")
        _fail("Unsupported Interaction step delta or opaque signature.")

    def _stop(self, step: _Step) -> list[StreamEvent]:
        step.closed = True
        final: list[StreamEvent] = []
        arguments: str | None = None
        if step.tool is not None:
            if not step.fragments:
                final.extend(self._fragment(step, "{}"))
            arguments = "".join(step.fragments)
            _object(_json(arguments))
        final.append(CloseBlock(step.key, arguments))
        return final

    def _verify(self, step: _Step, raw: Any) -> None:
        value = _object(raw)
        expected = step.content()
        if value.get("type") != expected["type"]:
            _fail("Interaction terminal step disagrees with the streamed step type.")
        if step.tool is None:
            _fields(value, {"type", "content", "error"})
            if value.get("error") is not None or "".join(_text_content(value.get("content"))) != expected["content"][0]["text"]:
                _fail("Interaction terminal step disagrees with streamed text.")
        else:
            _fields(value, {"type", "id", "name", "arguments"})
            actual_args = json.dumps(_object(value.get("arguments")), sort_keys=True)
            expected_args = json.dumps(expected["arguments"], sort_keys=True)
            if value.get("id") != step.tool.call_id or value.get("name") != step.tool.name or actual_args != expected_args:
                _fail("Interaction terminal step disagrees with streamed function arguments or identity.")

    def _end(self, resource: _JSON) -> list[StreamEvent]:
        status = resource.get("status")
        if any(not step.closed for step in self.steps) or (self.advisory_status is not None and self.advisory_status != status):
            _fail("Interaction completed before all steps closed or contradicted its status update.")
        finish = _codec.finish_from_interactions(status, bool(self.calls))
        offset = 0
        if resource.get("steps") is not None:
            raw = _array(resource["steps"])
            if len(raw) > _MAX_STEPS:
                _fail("Interaction terminal snapshot exceeds the step count limit.")
            snapshots = response_steps(raw) if raw else []
            offset = len(raw) - len(snapshots)
            if len(snapshots) != len(self.steps):
                _fail("Interaction terminal snapshot has missing or unexpected steps.")
            for step, snapshot in zip(self.steps, snapshots):
                self._verify(step, snapshot)
        if self.first_index not in (None, 0, offset):
            _fail("Nonzero Interaction step index lacks a matching terminal input prefix.")
        if self.usage is None or "total_tokens" not in self.usage:
            _fail("The Interaction ended without final token usage.")
        return [End(finish, _codec.usage_from_interactions(self.usage), self.usage)]

    def feed(self, event: str, payload: _JSON) -> list[StreamEvent]:
        kind = _text(payload.get("event_type"))
        if event not in ("", "message", kind):
            _fail("Interaction SSE event name disagrees with its payload type.")
        if payload.get("event_id") is not None:
            _text(payload["event_id"], nonempty=True)
        if kind == "interaction.created":
            _fields(payload, _EVENT_FIELDS | {"interaction"})
            resource = self._lifecycle(payload.get("interaction"))
            if self.id is not None or resource.get("status") not in ("queued", "in_progress") or resource.get("steps") not in (None, []):
                _fail("Invalid initial Interaction state.")
            self.id = resource["id"]
            return [Begin(self.id, created_to_chat(resource["created"]) if resource.get("created") is not None else None)]
        if self.id is None:
            _fail("Missing interaction.created in the upstream stream.")
        if kind == "interaction.status_update":
            _fields(payload, _EVENT_FIELDS | {"interaction_id", "status", "continuation_token", "usage"})
            status = payload.get("status")
            if payload.get("interaction_id") != self.id or payload.get("continuation_token") is not None or status not in ("queued", "in_progress", "completed", "requires_action"):
                _fail("Unsupported Interaction status update or continuation.")
            if self.advisory_status is not None and status != self.advisory_status:
                _fail("Interaction reported inconsistent terminal status updates.")
            if status in ("completed", "requires_action"):
                self.advisory_status = status
            self._usage(payload.get("usage"))
            return []
        if kind == "interaction.completed":
            _fields(payload, _EVENT_FIELDS | {"interaction"})
            return self._end(self._lifecycle(payload.get("interaction")))
        if kind == "step.start":
            _fields(payload, _EVENT_FIELDS | {"index", "step"})
            return self._start(_count(payload.get("index")), payload.get("step"))
        if kind == "step.delta":
            _fields(payload, _EVENT_FIELDS | {"index", "delta", "metadata"})
            if payload.get("metadata") is not None:
                metadata = _object(payload["metadata"])
                _fields(metadata, {"total_usage"})
                self._usage(metadata.get("total_usage"))
            return self._delta(self._existing(_count(payload.get("index"))), payload.get("delta"))
        if kind == "step.stop":
            _fields(payload, _EVENT_FIELDS | {"index", "usage", "step_usage"})
            self._usage(payload.get("usage"))
            if payload.get("step_usage") is not None:
                _object(payload["step_usage"])
            return self._stop(self._existing(_count(payload.get("index"))))
        _fail("Unsupported Interaction stream event.")


class InteractionsWriter:
    """Keep native step indices and stream both text and tool fragments live."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.id: str | None = None
        self.created: str | None = None
        self.steps: list[_Step] = []
        self.budget = _Budget()

    def _resource(self, status: str) -> _JSON:
        return {"object": "interaction", "id": self.id, "model": self.model, "status": status, "created": self.created}

    def feed(self, event: StreamEvent) -> list[bytes]:
        if isinstance(event, Begin):
            self.id = event.response_id
            self.created = created_to_interactions(event.created_at if event.created_at is not None else int(time.time()))
            return [_event("interaction.created", interaction=self._resource("in_progress"))]
        if isinstance(event, OpenBlock):
            if event.key != len(self.steps) or len(self.steps) >= _MAX_STEPS:
                _fail("Unexpected or excessive Interaction step index.")
            step = _Step(event.key, event.tool)
            self.steps.append(step)
            native = {"type": "model_output", "content": []} if event.tool is None else {
                "type": "function_call", "id": event.tool.call_id, "name": event.tool.name, "arguments": {},
            }
            return [_event("step.start", index=event.key, step=native)]
        if isinstance(event, End):
            if any(not step.closed for step in self.steps):
                _fail("Unexpected end with open Interaction steps.")
            if event.usage is None:
                _fail("The source stream ended without final token usage.")
            native = {**self._resource(_codec.finish_to_interactions(event.finish)),
                      "steps": [step.snapshot for step in self.steps], "usage": _codec.usage_to_interactions(event.usage)}
            return [_event("interaction.completed", interaction=native)]
        step = self.steps[event.key]
        if isinstance(event, Fragment):
            self.budget.add(step.fragments, event.value)
            delta = {"type": "text", "text": event.value} if step.tool is None else {"type": "arguments_delta", "arguments": event.value}
            return [_event("step.delta", index=event.key, delta=delta)]
        if step.tool is not None and event.arguments != "".join(step.fragments):
            _fail("Interaction step closure disagrees with streamed arguments.")
        step.snapshot = step.content()
        step.closed = True
        step.fragments.clear()
        return [_event("step.stop", index=event.key)]
