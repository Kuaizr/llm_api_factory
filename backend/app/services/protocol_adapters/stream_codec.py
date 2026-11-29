"""Common validation, budgets and usage snapshots for native SSE codecs."""

import json
import math
from dataclasses import dataclass
from typing import Any, NoReturn

from .messages_turn import usage_from_message
from .responses_turn import usage_from_responses
from .sse import StreamProtocolError
from .turn import Finish, Usage


_JSON = dict[str, Any]
_MAX_ITEMS = 256
_MAX_TOOLS = 128
_MAX_RETAINED_BYTES = 4 << 20
_MAX_RETAINED_PARTS = 65_536
_MESSAGE_COUNTS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_RESPONSE_COUNTS = ("input_tokens", "output_tokens", "total_tokens")
_RESPONSE_DETAILS = (
    ("input_tokens_details", ("cached_tokens", "cache_write_tokens")),
    ("output_tokens_details", ("reasoning_tokens",)),
)


def _fail(reason: str) -> NoReturn:
    raise StreamProtocolError(reason)


def _object(value: Any) -> _JSON:
    if not isinstance(value, dict):
        _fail("Expected a JSON object in the upstream stream.")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        _fail("Expected a JSON array in the upstream stream.")
    return value


def _text(value: Any, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        _fail("Expected text or an identifier in the upstream stream.")
    return value


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        _fail("Expected a nonnegative integer in the upstream stream.")
    return value


def _date(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not math.isfinite(value)):
        _fail("Invalid upstream creation timestamp.")
    return int(value)


def _json(data: str) -> Any:
    def no_constant(_: str) -> NoReturn:
        _fail("Invalid numeric constant in the upstream stream.")

    def as_float(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value):
            _fail("Invalid numeric value in the upstream stream.")
        return value

    def object_pairs(pairs: list[tuple[str, Any]]) -> _JSON:
        result: _JSON = {}
        for key, value in pairs:
            if key in result:
                _fail("Duplicate JSON key in the upstream stream.")
            result[key] = value
        return result

    try:
        return json.loads(data, parse_float=as_float, parse_constant=no_constant, object_pairs_hook=object_pairs)
    except (ValueError, RecursionError) as exc:
        raise StreamProtocolError("Invalid JSON in the upstream stream.") from exc


def _dump_arguments(value: _JSON) -> str:
    return json.dumps(value, separators=(",", ":"))


def _only(obj: _JSON, *names: str) -> None:
    if any(key not in names and value not in (None, [], "") for key, value in obj.items()):
        _fail("Unsupported feature in the upstream stream.")


def _output_text(value: Any, kind: str) -> str:
    part = _object(value)
    if part.get("type") != kind:
        _fail("Only ordinary text content is supported by stream translation.")
    _only(part, "type", "text")
    return _text(part.get("text", ""))


@dataclass
class _Budget:
    bytes: int = 0
    parts: int = 0

    def retain(self, value: str) -> None:
        self.bytes += len(value.encode("utf-8", errors="surrogatepass"))
        self.parts += 1
        if self.bytes > _MAX_RETAINED_BYTES or self.parts > _MAX_RETAINED_PARTS:
            _fail("Buffered stream translation state exceeds its limit.")

    def add(self, values: list[str], fragment: str) -> None:
        if fragment:
            self.retain(fragment)
            values.append(fragment)


class _Usage:
    def __init__(self, protocol: str) -> None:
        self.protocol = protocol
        self.native: _JSON | None = None

    def merge(self, raw: Any) -> None:
        if raw is None:
            return
        value = _object(raw)
        if self.native is None:
            self.native = {}
        keys = _MESSAGE_COUNTS if self.protocol == "message" else _RESPONSE_COUNTS
        for key in keys:
            if value.get(key) is not None:
                self.native[key] = _count(value[key])
        if self.protocol == "responses":
            for detail, keys in _RESPONSE_DETAILS:
                if value.get(detail) is not None:
                    native = _object(value[detail])
                    for key in keys:
                        if native.get(key) is not None:
                            self.native.setdefault(detail, {})[key] = _count(native[key])

    def read(self) -> Usage | None:
        if self.native is None:
            return None
        return usage_from_message(self.native) if self.protocol == "message" else usage_from_responses(self.native)

    def early(self) -> Usage | None:
        # The initial frame may carry an incomplete snapshot completed by the end.
        required = ("input_tokens", "output_tokens") if self.protocol == "message" else _RESPONSE_COUNTS
        return self.read() if self.native is not None and all(key in self.native for key in required) else None


def _finish_check(finish: Finish, calls: set[str]) -> None:
    if bool(calls) != (finish == Finish.TOOL_CALLS):
        _fail("The upstream finish reason disagrees with its complete tool output.")
