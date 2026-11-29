"""Versioned, route-bound transport for upstream Responses reasoning items.

The payload belongs to the Responses provider. This bridge only wraps it for
round-tripping through a Messages client, never interprets it as thinking text
or gives it an Anthropic signature.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .messages_chat import UnsupportedProtocolFeature

_LABEL = b"lmf:messages-responses:reasoning:v1"
_MARKER = b"LMF-R1\0"
_LIMIT = 128 * 1024


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("ascii")


def validate_reasoning_item(item: object) -> dict:
    """Only carry OpenAI reasoning items with an opaque continuation payload."""
    if not isinstance(item, dict) or set(item) - {"type", "id", "status", "summary", "encrypted_content", "content"}:
        raise UnsupportedProtocolFeature("Unsupported Responses reasoning item fields")
    summary = item.get("summary")
    if (item.get("type") != "reasoning" or not isinstance(item.get("id"), str) or not item["id"]
            or not isinstance(item.get("encrypted_content"), str) or not item["encrypted_content"]
            or item.get("status") not in (None, "in_progress", "completed", "incomplete")
            or item.get("content") not in (None, []) or not isinstance(summary, list)
            or any(not isinstance(part, dict) or set(part) != {"type", "text"}
                   or part["type"] != "summary_text" or not isinstance(part["text"], str) for part in summary)):
        raise UnsupportedProtocolFeature("Unsupported Responses reasoning item shape")
    if len(_json(item)) > _LIMIT:
        raise UnsupportedProtocolFeature("Responses reasoning state exceeds the translation limit")
    return item


@dataclass(frozen=True)
class ResponsesReasoningCarrier:
    """Instances apply to exactly one authorized caller and upstream identity."""

    _key: bytes = field(repr=False)
    _aad: bytes = field(repr=False)

    @classmethod
    def for_scope(cls, server_secret: bytes, *, scope: tuple[str, ...]) -> ResponsesReasoningCarrier:
        key = hmac.digest(server_secret, _LABEL, hashlib.sha256)
        return cls(key, _LABEL + b"\0" + _json(scope))

    def seal(self, item: dict) -> str:
        return self.seal_envelope(validate_reasoning_item(item))

    def seal_envelope(self, value: dict) -> str:
        payload = _json(value)
        if len(payload) > _LIMIT:
            raise UnsupportedProtocolFeature("Responses continuation exceeds the translation limit")
        nonce = os.urandom(12)
        cipher = AESGCM(self._key).encrypt(nonce, payload, self._aad)
        return base64.b64encode(_MARKER + nonce + cipher).decode("ascii")

    def open(self, value: object) -> dict:
        return validate_reasoning_item(self.open_envelope(value))

    def open_envelope(self, value: object) -> dict:
        failure = "Invalid or out-of-scope Responses reasoning continuation"
        if not isinstance(value, str) or len(value) > 4 * ((_LIMIT + len(_MARKER) + 30) // 3):
            raise UnsupportedProtocolFeature(failure)
        try:
            raw = base64.b64decode(value, validate=True)
            if not raw.startswith(_MARKER) or len(raw) <= len(_MARKER) + 28:
                raise ValueError
            wrapped = raw[len(_MARKER):]
            payload = AESGCM(self._key).decrypt(wrapped[:12], wrapped[12:], self._aad)
            decoded = json.loads(payload)
            if not isinstance(decoded, dict) or len(payload) > _LIMIT:
                raise ValueError
            return decoded
        except (ValueError, InvalidTag, binascii.Error, UnsupportedProtocolFeature):
            raise UnsupportedProtocolFeature(failure) from None
