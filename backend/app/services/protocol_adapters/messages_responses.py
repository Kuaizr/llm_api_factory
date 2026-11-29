"""Direct stateless Messages ↔ Responses conversion through typed turns."""

from . import messages_turn, responses_turn
from .messages_chat import UnsupportedProtocolFeature, _fail, _object, _string
from .turn import validate_reply


def _direction(source: str, target: str, model: str) -> bool:
    if (source, target) not in (("message", "responses"), ("responses", "message")):
        _fail("protocol", "expected distinct message and responses protocols")
    _string(model, "model", nonempty=True)
    return source == "message"


def convert_request(payload: dict, source: str, target: str, model: str) -> dict:
    from_message = _direction(source, target, model)
    decoder, encoder = (messages_turn, responses_turn) if from_message else (responses_turn, messages_turn)
    return encoder.encode_request(decoder.decode_request(payload), model)


def convert_response(payload: dict, source: str, target: str, model: str) -> dict:
    from_message = _direction(source, target, model)
    payload = _object(payload, "response")
    if payload.get("error") is not None:
        _fail("error", "expected a successful buffered response")
    decoder, encoder = (messages_turn, responses_turn) if from_message else (responses_turn, messages_turn)
    reply = decoder.decode_reply(payload)
    validate_reply(reply.blocks, reply.finish)
    return encoder.encode_reply(reply, model)


__all__ = ["UnsupportedProtocolFeature", "convert_request", "convert_response"]
