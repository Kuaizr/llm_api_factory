"""Direct stateless Messages ↔ Gemini GenerateContent bridge through typed turns."""

from __future__ import annotations

from dataclasses import replace

from .gemini_turn import (
    decode_gemini_reply, decode_gemini_request, encode_gemini_reply, encode_gemini_request, read_stop_sequences,
)
from .messages_chat import UnsupportedProtocolFeature, _fail, _object, _string
from . import messages_turn


def _direction(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("message", "gemini"), ("gemini", "message")):
        _fail("protocol", "expected distinct message and gemini protocols")
    _string(model, "model", nonempty=True)
    return source == "message"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate stateless requests; Gemini's model and stream belong in the URL."""
    from_message = _direction(source, target, model)
    payload = _object(payload, "request")
    if from_message:
        # Messages shares its typed decoder with Responses, but unlike Responses
        # Gemini can preserve a nonempty stop_sequences list.
        stops = read_stop_sequences(payload.get("stop_sequences"), "stop_sequences")
        body = {key: value for key, value in payload.items() if key != "stop_sequences"}
        turn = replace(messages_turn.decode_request(body), stop_sequences=stops)
        return encode_gemini_request(turn)
    turn = decode_gemini_request(payload)
    result = messages_turn.encode_request(turn, model)
    if turn.stop_sequences:
        result["stop_sequences"] = list(turn.stop_sequences)
    return result


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert one successful buffered response without passing through Chat."""
    from_message = _direction(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("response.error", "expected a successful response")
    if from_message:
        return encode_gemini_reply(messages_turn.decode_reply(payload), model)
    return messages_turn.encode_reply(decode_gemini_reply(payload), model)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
