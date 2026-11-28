"""HTTP glue for the opt-in cross-protocol path; native proxies do not use it."""

import logging
from contextlib import aclosing
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.api.v1.route_modules.proxy_failures import parse_json_object_bytes
from app.services.protocol_adapters import messages_chat, responses_chat
from app.services.protocol_adapters.messages_chat import UnsupportedProtocolFeature
from app.services.protocol_adapters.responses_stream import translate_stream as translate_responses_stream
from app.services.protocol_adapters.stream import translate_stream as translate_messages_stream

logger = logging.getLogger(__name__)

_PATHS = {"chat": "/v1/chat/completions", "message": "/v1/messages", "responses": "/v1/responses"}
_CLIENT_PROTOCOLS = {
    "/openai/v1/chat/completions": "chat",
    "/openai/v1/responses": "responses",
    "/anthropic/v1/messages": "message",
}
_RESPONSE_HEADERS = {"x-request-id", "x-trace-id", "retry-after"}


@dataclass
class AdapterStreamState:
    outcome: bool | None = None

    def record_terminal(self, success: bool) -> None:
        self.outcome = success


def client_protocol(request: Request) -> str | None:
    if request.method.upper() != "POST":
        return None
    return _CLIENT_PROTOCOLS.get(request.url.path.rstrip("/"))


def upstream_path(protocol: str) -> str:
    return _PATHS[protocol]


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
    return JSONResponse(body, status_code=status, headers=headers, background=background)


def payload_adapter(source: str, target: str):
    return responses_chat if "responses" in (source, target) else messages_chat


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


def translate_proxy_response(
    response: Response, *, source: str, target: str, model: str,
    stream_state: AdapterStreamState | None = None,
    debug_headers: dict[str, str] | None = None,
    include_chat_usage: bool = False,
    responses_request: dict | None = None,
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
        translate_stream = (
            translate_responses_stream if "responses" in (source, target) else translate_messages_stream
        )

        stream_options = {"request_echo": responses_request} if target == "responses" else {}

        async def stream():
            async with aclosing(original):
                async for chunk in translate_stream(
                    original, source, target, model,
                    on_terminal=stream_state.record_terminal if stream_state else None,
                    include_chat_usage=include_chat_usage,
                    **stream_options,
                ):
                    yield chunk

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
