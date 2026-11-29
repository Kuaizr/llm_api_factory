"""Direct stateless JSON bridge between Responses and Gemini GenerateContent.

This pair uses the shared conservative [0, 1] temperature and top-p range.
Responses has no equivalent to Gemini stop sequences, and Gemini cannot retain
Responses automatic or explicit strict function mode. Both are rejected rather
than silently translating different behavior.
"""

from __future__ import annotations

from .gemini_turn import decode_gemini_reply, decode_gemini_request, encode_gemini_reply, encode_gemini_request
from .messages_chat import UnsupportedProtocolFeature, _fail, _object, _string
from .messages_responses import _decode_request, _decode_responses_reply, _encode_request, _encode_responses_reply


def _from_responses(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("responses", "gemini"), ("gemini", "responses")):
        _fail("protocol", "expected distinct responses and gemini protocols")
    _string(model, "model", nonempty=True)
    return source == "responses"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Encode a complete inline request, with routing handled outside Gemini JSON."""
    if _from_responses(source, target, model):
        return encode_gemini_request(_decode_request(payload, from_message=False))
    turn = decode_gemini_request(payload)
    if turn.stop_sequences:
        _fail("generationConfig.stopSequences", "Responses does not expose equivalent stop sequences")
    return _encode_request(turn, model, to_message=False)


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate one buffered reply directly through the shared typed turn."""
    from_responses = _from_responses(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("response.error", "expected a successful buffered response")
    if from_responses:
        return encode_gemini_reply(_decode_responses_reply(payload), model)
    return _encode_responses_reply(decode_gemini_reply(payload), model)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
