"""Direct Messages ↔ Google Interactions stateless JSON conversion."""

from __future__ import annotations

from dataclasses import replace

from .interactions_turn import (
    decode_interactions_reply, decode_interactions_request, encode_interactions_reply, encode_interactions_request,
    read_stop_sequences,
)
from .messages_chat import UnsupportedProtocolFeature, _fail, _object, _string
from .messages_responses import _decode_message_reply, _decode_request, _encode_message_reply, _encode_request


def _from_message(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("message", "interactions"), ("interactions", "message")):
        _fail("protocol", "expected distinct message and interactions protocols")
    _string(model, "model", nonempty=True)
    return source == "message"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert inline requests, keeping server-side state disabled."""
    from_message = _from_message(source, target, model)
    payload = _object(payload, "request")
    if from_message:
        # The shared conditional decoder rejects stops for Responses only;
        # Interactions can preserve the same native request control.
        stops = read_stop_sequences(payload.get("stop_sequences"), "stop_sequences")
        without_stops = {key: value for key, value in payload.items() if key != "stop_sequences"}
        return encode_interactions_request(replace(_decode_request(without_stops, from_message=True), stop_sequences=stops), model)
    turn = decode_interactions_request(payload)
    result = _encode_request(turn, model, to_message=True)
    if turn.stop_sequences:
        result["stop_sequences"] = list(turn.stop_sequences)
    return result


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert one complete native reply through typed turns alone."""
    from_message = _from_message(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("response.error", "expected a successful response")
    if from_message:
        return encode_interactions_reply(_decode_message_reply(payload), model)
    return _encode_message_reply(decode_interactions_reply(payload), model)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
