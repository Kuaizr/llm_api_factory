import base64

import pytest

from app.services.protocol_adapters.messages_chat import UnsupportedProtocolFeature
from app.services.protocol_adapters.responses_reasoning_carrier import ResponsesReasoningCarrier


_SECRET = bytes(range(32))
_SCOPE = ("caller", "rule", "endpoint", "key", "model")
_ITEM = {
    "type": "reasoning", "id": "rs_fixture", "summary": [],
    "status": "completed", "encrypted_content": "sealed-fixture",
}


def carrier(scope=_SCOPE, secret=_SECRET):
    return ResponsesReasoningCarrier.for_scope(secret, scope=scope)


def test_original_reasoning_roundtrips_without_exposing_the_provider_ciphertext():
    sender = carrier()
    encoded = sender.seal(_ITEM)
    assert sender.seal(_ITEM) != encoded
    assert b"sealed-fixture" not in base64.b64decode(encoded)
    assert carrier().open(encoded) == _ITEM


@pytest.mark.parametrize("position", range(len(_SCOPE)))
def test_reasoning_cannot_replay_under_another_scope(position):
    scope = list(_SCOPE)
    scope[position] += "-other"
    with pytest.raises(UnsupportedProtocolFeature, match="out-of-scope"):
        carrier(tuple(scope)).open(carrier().seal(_ITEM))


def test_untrusted_or_tampered_continuation_is_rejected():
    originals = carrier().seal(_ITEM)
    raw = bytearray(base64.b64decode(originals))
    raw[-1] ^= 1
    for value in (base64.b64encode(raw).decode(), "not an LMF block", originals[:24], "a" * 200_000):
        with pytest.raises(UnsupportedProtocolFeature, match="out-of-scope"):
            carrier().open(value)
    with pytest.raises(UnsupportedProtocolFeature, match="out-of-scope"):
        carrier(secret=b"another-deployment-secret").open(originals)


@pytest.mark.parametrize("extra", [{"encrypted_content": ""}, {"content": [{"text": "foreign"}]}, {"surprise": "field"}])
def test_unrecognized_reasoning_shapes_are_rejected(extra):
    with pytest.raises(UnsupportedProtocolFeature, match="Unsupported Responses reasoning item"):
        carrier().seal({**_ITEM, **extra})


def test_oversized_upstream_item_rejected_before_sealing():
    with pytest.raises(UnsupportedProtocolFeature, match="exceeds"):
        carrier().seal({**_ITEM, "encrypted_content": "x" * (128 * 1024)})
