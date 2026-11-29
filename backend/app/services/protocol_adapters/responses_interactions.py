"""Direct stateless Responses ↔ Interactions JSON over typed text and function turns.

Interactions stop sequences cannot be represented in Responses, and Responses
max-output truncation cannot be represented by a native Interactions terminal.
"""

from __future__ import annotations

from .interactions_turn import (
    decode_interactions_reply, decode_interactions_request, encode_interactions_reply, encode_interactions_request,
)
from .messages_chat import UnsupportedProtocolFeature, _fail, _object, _string
from . import responses_turn


def _from_responses(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("responses", "interactions"), ("interactions", "responses")):
        _fail("protocol", "expected distinct responses and interactions protocols")
    _string(model, "model", nonempty=True)
    return source == "responses"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert stateless inline requests with storage disabled on either target."""
    if _from_responses(source, target, model):
        return encode_interactions_request(responses_turn.decode_request(payload), model)
    turn = decode_interactions_request(payload)
    if turn.stop_sequences:
        _fail("generation_config.stop_sequences", "Responses does not expose equivalent stop sequences")
    return responses_turn.encode_request(turn, model)


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Convert one complete native reply directly through the shared turn."""
    from_responses = _from_responses(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("response.error", "expected a successful buffered response")
    if from_responses:
        return encode_interactions_reply(responses_turn.decode_reply(payload), model)
    return responses_turn.encode_reply(decode_interactions_reply(payload), model)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
