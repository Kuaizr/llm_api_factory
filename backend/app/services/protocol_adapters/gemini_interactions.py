"""Direct GenerateContent ↔ Interactions JSON over stateless typed turns.

Gemini supports up to five request stop sequences. Token-limit completions
cannot become Interactions successes because it has no equivalent finish.
"""

from .gemini_turn import decode_gemini_reply, decode_gemini_request, encode_gemini_reply, encode_gemini_request, read_stop_sequences
from .interactions_turn import decode_interactions_reply, decode_interactions_request, encode_interactions_reply, encode_interactions_request
from .messages_chat import UnsupportedProtocolFeature, _fail, _object, _string


def _from_gemini(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("gemini", "interactions"), ("interactions", "gemini")):
        _fail("protocol", "expected distinct gemini and interactions protocols")
    _string(model, "model", nonempty=True)
    return source == "gemini"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate inline requests using native body and routing conventions."""
    if _from_gemini(source, target, model):
        return encode_interactions_request(decode_gemini_request(payload), model)
    turn = decode_interactions_request(payload)
    if turn.stop_sequences:
        read_stop_sequences(list(turn.stop_sequences), "generation_config.stop_sequences")
    return encode_gemini_request(turn)


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    """Translate one validated native reply without a Chat wire intermediate."""
    from_gemini = _from_gemini(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("response.error", "expected a successful buffered response")
    if from_gemini:
        return encode_interactions_reply(decode_gemini_reply(payload), model)
    return encode_gemini_reply(decode_interactions_reply(payload), model)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
