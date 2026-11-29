"""HTTP glue for the opt-in cross-protocol path; native proxies do not use it."""

import logging
import re
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass
from types import ModuleType
from urllib.parse import urlsplit

from anyio import CancelScope

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.api.v1.route_modules.proxy_failures import parse_json_object_bytes
from app.api.v1.route_modules.proxy_stream_state import AdapterStreamState
from app.services.protocol_adapters import (
    gemini_chat, gemini_interactions, gemini_interactions_stream, gemini_stream,
    interactions_chat, interactions_stream, messages_chat,
    messages_gemini, messages_gemini_stream, messages_interactions, messages_interactions_stream,
    messages_responses, messages_responses_stream, messages_turn_stream,
    responses_chat, responses_gemini, responses_gemini_stream,
    responses_interactions, responses_interactions_stream,
    responses_reasoning_bridge, responses_reasoning_stream,
)
from app.services.protocol_adapters.messages_chat import UnsupportedProtocolFeature
from app.services.protocol_adapters.responses_stream import translate_stream as translate_responses_stream
from app.services.protocol_adapters.stream import translate_stream as translate_messages_stream

logger = logging.getLogger(__name__)

_PATHS = {"chat": "/v1/chat/completions", "message": "/v1/messages", "responses": "/v1/responses"}
_CLIENT_PROTOCOLS = {
    "/openai/v1/chat/completions": "chat",
    "/openai/v1/responses": "responses",
    "/anthropic/v1/messages": "message",
    "/gemini/interactions": "interactions",
    "/gemini/v1/interactions": "interactions",
    "/gemini/v1beta/interactions": "interactions",
}
_RESPONSE_HEADERS = {"x-request-id", "x-trace-id", "retry-after"}
_GEMINI_MODEL = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*"
# Inbound aliases follow the native alias parser. Only mapped outbound names
# require the stricter _GEMINI_MODEL syntax used to build trusted URLs.
_GEMINI_GENERATION = re.compile(
    r"/gemini/(?:v1|v1beta)/models/[^:?#]+:(generateContent|streamGenerateContent)"
)


def client_protocol(request: Request) -> str | None:
    if request.method.upper() != "POST":
        return None
    if _GEMINI_GENERATION.fullmatch(request.url.path):
        return "gemini"
    return _CLIENT_PROTOCOLS.get(request.url.path.rstrip("/"))


def gemini_request_stream(request: Request) -> bool:
    return request.url.path.endswith(":streamGenerateContent")


def upstream_path(
    protocol: str, *, model: str = "", base_url: str = "", stream: bool = False
) -> str:
    if protocol not in {"gemini", "interactions"}:
        return _PATHS[protocol]
    base = urlsplit(base_url)
    if base.query or base.fragment:
        raise UnsupportedProtocolFeature("Gemini base URL cannot contain a query or fragment")
    version = base.path.rstrip('/').rsplit('/', 1)[-1]
    if version not in {"v1", "v1beta"}:
        version = "v1beta"
    if protocol == "interactions":
        return f"/{version}/interactions"
    model = model.removeprefix("models/")
    if not re.fullmatch(_GEMINI_MODEL, model):
        raise UnsupportedProtocolFeature("Gemini requires a mapped model name, not a resource path")
    method = "streamGenerateContent" if stream else "generateContent"
    return f"/{version}/models/{model}:{method}"


def translated_error(
    protocol: str,
    status: int,
    message: str,
    *,
    headers: dict[str, str] | None = None,
    background=None,
) -> JSONResponse:
    kind = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        429: "rate_limit_error",
    }.get(status, "api_error")
    body = {"error": {"type": kind, "message": message}}
    if protocol == "message":
        body["type"] = "error"
    elif protocol in {"gemini", "interactions"}:
        google_status = {
            400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED",
            404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED", 502: "UNAVAILABLE", 503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }.get(status, "UNKNOWN")
        body = {"error": {"code": status, "status": google_status, "message": message}}
    return JSONResponse(body, status_code=status, headers=headers, background=background)


@dataclass(frozen=True)
class _Adapter:
    payload: ModuleType
    stream: Callable
    strict_stream_mime: bool = True
    native_usage_sources: frozenset[str] = frozenset()


# A new rule direction needs an explicit codec pair; there is no default codec.
_ADAPTERS = {
    frozenset({"chat", "message"}): _Adapter(messages_chat, translate_messages_stream, strict_stream_mime=False),
    frozenset({"chat", "responses"}): _Adapter(responses_chat, translate_responses_stream, strict_stream_mime=False),
    frozenset({"chat", "gemini"}): _Adapter(
        gemini_chat, gemini_stream.translate_stream, native_usage_sources=frozenset({"gemini"}),
    ),
    frozenset({"chat", "interactions"}): _Adapter(
        interactions_chat, interactions_stream.translate_stream, native_usage_sources=frozenset({"interactions"}),
    ),
    frozenset({"gemini", "interactions"}): _Adapter(
        gemini_interactions, gemini_interactions_stream.translate_stream,
        native_usage_sources=frozenset({"gemini", "interactions"}),
    ),
    frozenset({"message", "gemini"}): _Adapter(
        messages_gemini, messages_gemini_stream.translate_stream, native_usage_sources=frozenset({"message", "gemini"}),
    ),
    frozenset({"message", "interactions"}): _Adapter(
        messages_interactions, messages_interactions_stream.translate_stream,
        native_usage_sources=frozenset({"message", "interactions"}),
    ),
    frozenset({"message", "responses"}): _Adapter(
        messages_responses, messages_responses_stream.translate_stream, native_usage_sources=frozenset({"message", "responses"}),
    ),
    frozenset({"responses", "interactions"}): _Adapter(
        responses_interactions, responses_interactions_stream.translate_stream,
        native_usage_sources=frozenset({"responses", "interactions"}),
    ),
    frozenset({"responses", "gemini"}): _Adapter(
        responses_gemini, responses_gemini_stream.translate_stream, native_usage_sources=frozenset({"responses", "gemini"}),
    ),
}


def payload_adapter(source: str, target: str) -> ModuleType:
    return _ADAPTERS[frozenset({source, target})].payload


def adapter_stream_content_type_mismatch(request: Request, target: str | None, headers) -> bool:
    adapter = _ADAPTERS.get(frozenset({client_protocol(request), target}))
    if adapter is None or not adapter.strict_stream_mime:
        return False
    mime = next((value for key, value in headers.items() if key.lower() == "content-type"), "")
    return mime.partition(";")[0].strip().lower() != "text/event-stream"


def can_translate_payload(
    payload: dict | None, source: str, target: str, model: str
) -> bool:
    if payload is None:
        return False
    try:
        payload_adapter(source, target).convert_response(payload, source, target, model)
    except UnsupportedProtocolFeature:
        return False
    return True


async def _stream_reasoning_to_messages(original, model, replay, stream_state):
    emit = messages_turn_stream.message_event
    try:
        native = await responses_reasoning_stream.collect_response(original)
        carrier, prefix = replay
        reply = responses_reasoning_bridge.encode_reply(native, model, carrier, prefix)
        content = reply.pop("content")
        finish = reply["stop_reason"]
        usage = reply["usage"]
        # Prepare every frame before revealing a continuation or a tool.
        frames = [emit("message_start", message={**reply, "content": [], "stop_reason": None,
                                               "usage": {**usage, "output_tokens": 0}})]
        for index, block in enumerate(content):
            kind = block["type"]
            start = block if kind == "redacted_thinking" else (
                {**block, "input": {}} if kind == "tool_use" else {"type": "text", "text": ""}
            )
            frames.append(emit("content_block_start", index=index, content_block=start))
            if kind == "tool_use":
                arguments = responses_reasoning_bridge._json(block["input"]).decode("ascii")
                frames.append(emit("content_block_delta", index=index,
                                   delta={"type": "input_json_delta", "partial_json": arguments}))
            elif kind == "text" and block["text"]:
                frames.append(emit("content_block_delta", index=index,
                                   delta={"type": "text_delta", "text": block["text"]}))
            frames.append(emit("content_block_stop", index=index))
        frames.append(emit("message_delta", delta={"stop_reason": finish, "stop_sequence": None}, usage=usage))
        stop = emit("message_stop")
    except (responses_reasoning_stream.StreamProtocolError, UnsupportedProtocolFeature, UnicodeError, RecursionError, ValueError):
        if stream_state is not None:
            stream_state.record_terminal(False)
        yield emit("error", error={"type": "api_error", "message": "The upstream Responses continuation could not be translated"})
        return
    if stream_state is not None:
        stream_state.record_native_usage({"usage": native["usage"]})
    for frame in frames:
        yield frame
    if stream_state is not None:
        stream_state.record_terminal(True)
    yield stop


def translate_proxy_response(
    response: Response, *, source: str, target: str, model: str,
    stream_state: AdapterStreamState | None = None,
    debug_headers: dict[str, str] | None = None,
    include_chat_usage: bool = False,
    responses_request: dict | None = None,
    reasoning_replay=None,
) -> Response:
    headers = {k: v for k, v in response.headers.items() if k in _RESPONSE_HEADERS}
    if debug_headers:
        # Copy trusted debug values after the ordinary proxy has sanitized them.
        headers.update({k: response.headers[k] for k in debug_headers if k in response.headers})
    background = response.background
    if isinstance(response, StreamingResponse):
        # Both execution modes supply async generators which release their
        # upstream response in finally. Close them even when translation stops early.
        original = response.body_iterator
        adapter = _ADAPTERS[frozenset({source, target})]
        stream_options = {"request_echo": responses_request} if target == "responses" else {}
        if stream_state is not None and source in adapter.native_usage_sources:
            stream_options["on_native_usage"] = stream_state.record_native_usage

        async def stream():
            if reasoning_replay is not None:
                translated = _stream_reasoning_to_messages(original, model, reasoning_replay, stream_state)
            else:
                translated = adapter.stream(
                    original, source, target, model,
                    on_terminal=stream_state.record_terminal if stream_state else None,
                    include_chat_usage=include_chat_usage,
                    **stream_options,
                )
            try:
                async with aclosing(translated):
                    async for chunk in translated:
                        yield chunk
            finally:
                with CancelScope(shield=True):
                    try:
                        await original.aclose()
                    finally:
                        if stream_state is not None:
                            await stream_state.finalize()

        return StreamingResponse(
            stream(), status_code=response.status_code, media_type="text/event-stream",
            headers=headers, background=background,
        )

    if not 200 <= response.status_code < 300:
        return translated_error(
            target, response.status_code, "Upstream request failed",
            headers=headers, background=background,
        )
    payload = parse_json_object_bytes(response.body)
    if payload is not None and not payload.get("error") and not payload.get("errors"):
        try:
            translated = payload_adapter(source, target).convert_response(payload, source, target, model)
        except UnsupportedProtocolFeature:
            logger.info("Could not translate upstream %s response to %s", source, target)
        else:
            if target == "responses" and responses_request is not None:
                for key in ("instructions", "max_output_tokens", "temperature", "top_p", "tool_choice", "tools", "parallel_tool_calls"):
                    if responses_request.get(key) is not None:
                        translated[key] = responses_request[key]
            return JSONResponse(
                translated, status_code=response.status_code, headers=headers,
                background=background,
            )
    return translated_error(
        target, 502, "Upstream response cannot be translated",
        headers=headers, background=background,
    )
