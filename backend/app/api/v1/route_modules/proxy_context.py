import base64
import binascii
from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Callable

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.route_modules.proxy_payloads import (
    is_stream_request,
    prepare_upstream_payload_and_body,
)
from app.api.v1.route_modules.proxy_protocol import (
    AdapterStreamState, client_protocol, gemini_request_stream, payload_adapter, upstream_path,
)
from app.api.v1.route_proxy_helpers import (
    _apply_oauth_access_token,
    _build_debug_headers,
    _build_target_url,
    _build_upstream_headers,
    _get_agent_name,
)
from app.core.config import get_settings
from app.core.providers import normalize_provider_name
from app.db.session import SessionLocal
from app.services.codex_oauth import resolve_codex_credential
from app.services.protocol_adapters.messages_chat import UnsupportedProtocolFeature
from app.services.protocol_adapters import responses_reasoning_bridge
from app.services.protocol_adapters.responses_reasoning_carrier import ResponsesReasoningCarrier
from app.services.router import RouteCandidate


@dataclass(frozen=True)
class CandidateRequestContext:
    upstream_body: bytes
    headers: dict
    oauth_enabled: bool
    url: str
    is_stream: bool
    debug_headers: dict
    agent_name: str | None
    candidate_provider: str
    adapter_stream_state: AdapterStreamState | None = None
    reasoning_replay: tuple[ResponsesReasoningCarrier, str] | None = field(default=None, repr=False)


def _reasoning_carrier(request, candidate, model_alias, effective_group):
    endpoint = candidate.endpoint
    caller = getattr(request.state, "route_factory_key_scope", None)
    if (caller is None or not effective_group or effective_group.lower() == "default"
            or candidate.execution_mode != "direct" or endpoint.base_url.rstrip("/") != "https://api.openai.com/v1"
            or not endpoint.auth_header_name or endpoint.auth_header_name.lower() != "authorization"
            or endpoint.auth_header_prefix != "Bearer"
            or any(getattr(endpoint, name, None) for name in (
                "oauth_config", "url_path_suffix", "extra_headers", "extra_cookies", "extra_query_params", "request_body_template",
            ))):
        raise UnsupportedProtocolFeature("Responses continuation requires a dedicated direct official OpenAI rule and Factory key")
    try:
        secret = base64.b64decode(get_settings().data_encryption_key or "", altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        secret = b""
    if len(secret) != 32:
        raise UnsupportedProtocolFeature("Responses continuation requires Factory data encryption to be configured")
    scope = (*caller, effective_group, candidate.reasoning_rule_identity, str(endpoint.id), endpoint.base_url,
             str(candidate.api_key.id), sha256(candidate.api_key.key.encode()).hexdigest(), model_alias, candidate.real_model)
    return ResponsesReasoningCarrier.for_scope(secret, scope=scope)


async def prepare_candidate_request_context(
    request: Request,
    session: AsyncSession,
    payload: dict[str, object],
    raw_body: bytes,
    candidate: RouteCandidate,
    *,
    rewrite_model: bool,
    trace_id: str,
    request_id: str,
    model_alias: str,
    include_internal_debug: bool,
    path_prefix: str | None,
    target_path_rewriter: Callable[[str, RouteCandidate], str] | None,
    model_payload_keys: tuple[str, ...],
    redis,
    client,
    effective_group: str | None = None,
) -> CandidateRequestContext:
    candidate_provider = normalize_provider_name(
        getattr(candidate.endpoint, "provider", None)
    )
    request_is_stream = is_stream_request(request, payload)
    adapter_target = candidate.adapter_target_protocol
    reasoning_replay = None
    if adapter_target:
        adapter_source = client_protocol(request)
        assert adapter_source is not None
        adapter_payload = {
            key: value for key, value in payload.items() if key not in {"rule_group", "rules"}
        }
        if adapter_source == "gemini":
            request_is_stream = gemini_request_stream(request)
            alt = request.query_params.getlist("alt")
            if (request_is_stream and alt != ["sse"]) or (
                not request_is_stream and alt not in ([], ["json"])
            ):
                raise UnsupportedProtocolFeature(
                    "Gemini adapter requires alt=sse for streams and JSON for buffered requests"
                )
        elif adapter_source == "interactions":
            request_is_stream = adapter_payload.get("stream") is True
        elif request_is_stream and isinstance(adapter_payload.get("stream", False), bool):
            adapter_payload["stream"] = True
        if candidate.reasoning_rule_identity:
            if adapter_source != "message" or adapter_target != "responses" or not request_is_stream:
                raise UnsupportedProtocolFeature("Responses continuation requires streaming Messages requests")
            carrier = _reasoning_carrier(request, candidate, model_alias, effective_group)
            upstream_payload = responses_reasoning_bridge.encode_request(adapter_payload, candidate.real_model, carrier)
            reasoning_replay = (carrier, responses_reasoning_bridge.input_fingerprint(upstream_payload["input"]))
        else:
            upstream_payload = payload_adapter(adapter_source, adapter_target).convert_request(
                adapter_payload, adapter_source, adapter_target, candidate.real_model
            )
        if adapter_source == "gemini" and request_is_stream:
            upstream_payload["stream"] = True
            if adapter_target == "chat":
                upstream_payload["stream_options"] = {"include_usage": True}
        upstream_body = json.dumps(upstream_payload).encode("utf-8")
    else:
        upstream_payload, upstream_body = prepare_upstream_payload_and_body(
            payload,
            raw_body,
            candidate,
            rewrite_model=rewrite_model,
            is_stream=request_is_stream,
            is_chat_completion=request.url.path.rstrip("/").endswith("/chat/completions"),
            provider=candidate_provider,
            model_payload_keys=model_payload_keys,
        )
    upstream_is_stream = request_is_stream if adapter_target else is_stream_request(request, upstream_payload)
    adapter_path = upstream_path(
        adapter_target, model=candidate.real_model, base_url=candidate.endpoint.base_url,
        stream=upstream_is_stream,
    ) if adapter_target else None
    codex_credential = None
    if candidate_provider == "codex":
        codex_credential = await resolve_codex_credential(
            candidate.api_key,
            client=client,
            session_factory=SessionLocal,
            redis=redis,
            endpoint=candidate.endpoint,
        )
    incoming_headers = request.headers
    if adapter_target:
        incoming_headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if upstream_is_stream else "application/json",
        }
        if adapter_target == "message":
            incoming_headers["anthropic-version"] = "2023-06-01"
    headers = _build_upstream_headers(
        incoming_headers,
        candidate.endpoint,
        candidate.api_key.key,
        request_path=adapter_path or request.url.path,
        payload=upstream_payload,
        codex_credential=codex_credential,
        is_stream=upstream_is_stream,
    )
    headers, oauth_enabled = await _apply_oauth_access_token(
        headers,
        candidate.endpoint,
        redis,
        client,
    )
    if not any(key.lower() == "x-trace-id" for key in headers):
        headers["X-Trace-Id"] = trace_id

    if adapter_target:
        target_path = adapter_path
    else:
        target_path = (
            target_path_rewriter(request.url.path, candidate)
            if target_path_rewriter is not None
            else None
        )
    url = _build_target_url(
        candidate.endpoint.base_url,
        request,
        path_prefix=path_prefix,
        endpoint=candidate.endpoint,
        path_override=target_path,
        forward_query=not adapter_target,
    )
    if reasoning_replay is not None and (url != "https://api.openai.com/v1/responses" or oauth_enabled):
        raise UnsupportedProtocolFeature("Responses continuation destination did not match its binding")
    if adapter_target == "gemini" and upstream_is_stream:
        url += "?alt=sse"
    return CandidateRequestContext(
        upstream_body=upstream_body,
        headers=headers,
        oauth_enabled=oauth_enabled,
        url=url,
        is_stream=upstream_is_stream,
        debug_headers=_build_debug_headers(
            request_id,
            trace_id,
            candidate,
            model_alias,
            include_internal=include_internal_debug,
        ),
        agent_name=_get_agent_name(candidate.endpoint),
        candidate_provider=candidate_provider,
        adapter_stream_state=AdapterStreamState() if adapter_target and upstream_is_stream else None,
        reasoning_replay=reasoning_replay,
    )
