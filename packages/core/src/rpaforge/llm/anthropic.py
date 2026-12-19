"""Anthropic Messages API adapter built directly on ``httpx`` (no SDK).

Structured output mirrors the Studio Electron adapter
(``packages/studio/electron/ai/providers.ts``): when ``json_mode`` is
requested the chat is forced through a single tool whose ``input_schema``
carries the JSON schema — Anthropic's tool-use path has no all-required
constraint, unlike OpenAI strict JSON mode.

Robustness (issue #901): the non-streaming :meth:`chat` retries
transport failures and 429/502/503/504 responses with exponential
backoff and jitter, honouring ``Retry-After``; auth/validation 4xx
errors fail fast. :meth:`chat_stream` deliberately performs a single
attempt — partial deltas may already have been delivered to the
``on_delta`` callback, so replaying a failed stream would duplicate
emitted text.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from rpaforge.llm._redact import SecretRedactionFilter, redact_secrets
from rpaforge.llm._retry import run_with_retries
from rpaforge.llm._stream import iter_sse_events
from rpaforge.llm._vision import (
    PreparedImage,
    last_user_message_index,
    prepare_images,
    render_anthropic_blocks,
)
from rpaforge.llm.budget import (
    DEFAULT_BUDGET,
    LLMDailyBudget,
    ensure_allowed,
    record_spend,
    resolve_budget_arg,
)
from rpaforge.llm.client import (
    DEFAULT_MAX_TOKENS,
    ImageInput,
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMResponseError,
    LLMResult,
    Message,
    RetryPolicy,
    TokenUsage,
    attach_cost,
    load_httpx,
    log_usage,
    resolve_max_image_side,
    resolve_retry_policy,
    resolve_timeout_s,
)
from rpaforge.llm.tools import ToolCall, ToolSpec
from rpaforge.observability import otel

if TYPE_CHECKING:
    import httpx

    from rpaforge.core.cancellation import CancellationToken
    from rpaforge.llm.client import UsageEventLogger

__all__ = ["AnthropicClient"]

#: HTTP status that maps to :class:`LLMAuthError`; every other non-2xx
#: status maps to :class:`LLMResponseError`.
_AUTH_STATUS = 401

_API_VERSION = "2023-06-01"

_TOOL_NAME = "emit_structured_output"

_DEFAULT_TOOL_SCHEMA: Mapping[str, Any] = {"type": "object"}


class AnthropicClient:
    """Synchronous chat client for the Anthropic Messages API."""

    #: Provider name reported in ``llm_usage`` events.
    _usage_provider = "anthropic"

    def __init__(
        self,
        base_url: str = "https://api.anthropic.com",
        api_key: str = "",
        timeout: float | None = None,
        transport: httpx.BaseTransport | None = None,
        event_logger: UsageEventLogger | None = None,
        tool_schema: Mapping[str, Any] | None = None,
        max_image_side: int | None = None,
        max_attempts: int | None = None,
        retry_budget_s: float | None = None,
        retry_policy: RetryPolicy | None = None,
        retry_sleep: Callable[[float], None] | None = None,
        cancel_token: CancellationToken | None = None,
        budget: LLMDailyBudget | None = DEFAULT_BUDGET,
    ) -> None:
        """Configure the endpoint and the structured-output JSON schema.

        ``transport`` accepts an ``httpx.BaseTransport`` (e.g.
        ``httpx.MockTransport``) for testing without any network access.
        ``max_image_side`` caps the longest image side (pixels) for
        multimodal requests; it defaults to the
        ``RPAFORGE_LLM_VISION_MAX_SIDE`` environment override, then to 1568.
        ``timeout`` bounds each HTTP attempt (env override
        ``RPAFORGE_LLM_TIMEOUT_S``); ``max_attempts``/``retry_budget_s``
        shape the retry behaviour of :meth:`chat` (env overrides
        ``RPAFORGE_LLM_MAX_ATTEMPTS``/``RPAFORGE_LLM_RETRY_BUDGET_S``),
        while a full ``retry_policy`` overrides both at once.
        ``cancel_token`` wires cooperative cancellation (issue #863) so
        serve/daemon cancel requests abort in-flight LLM calls.
        Raises an actionable :class:`LLMError` immediately when the optional
        ``httpx`` dependency is missing.
        """
        self._httpx = load_httpx()
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = resolve_timeout_s(timeout)
        self._transport = transport
        self._event_logger = event_logger
        self._tool_schema = dict(tool_schema or _DEFAULT_TOOL_SCHEMA)
        self._max_image_side = resolve_max_image_side(max_image_side)
        self._retry_policy = resolve_retry_policy(
            max_attempts, retry_budget_s, retry_policy
        )
        self._retry_sleep = retry_sleep
        self._cancel_token = cancel_token
        self._budget = resolve_budget_arg(budget)
        self._redact_filter = SecretRedactionFilter(api_key)
        if api_key:
            self._redact_filter.attach(logging.getLogger(__name__))

    #: Provider-native function calling supported (issue #900).
    supports_tools = True

    def chat(
        self,
        messages: Sequence[Message],
        *,
        model: str,
        json_mode: bool = False,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        images: Sequence[ImageInput] | None = None,
        tools: Sequence[ToolSpec] | None = None,
        tool_choice: str | None = None,
        prompt_id: str | None = None,
        prompt_version: int | None = None,
    ) -> LLMResult:
        """Run one ``POST {base_url}/v1/messages`` request.

        Transient failures (transport errors, HTTP 429/502/503/504) are
        retried with backoff; see the module docstring for the streaming
        counterpart's single-attempt semantics. When *images* is
        provided, they are attached as content blocks to the last
        non-system user message; text-only requests are unchanged.
        ``tools`` advertises native tool_use blocks; invocations come
        back as ``LLMResult.tool_calls`` (issue #900).
        """
        prepared_images = prepare_images(images, max_side=self._max_image_side)
        payload = self._payload(
            messages,
            model=model,
            json_mode=json_mode,
            max_tokens=max_tokens,
            images=prepared_images,
            tools=tools,
            tool_choice=tool_choice,
        )
        ensure_allowed(self._budget, self._event_logger)
        started = time.monotonic()
        with otel.llm_chat_span(
            self._usage_provider, model, prompt_id, prompt_version
        ) as llm_span:
            otel.capture_llm_prompts(llm_span, messages, redact=self._safe)
            response, attempts = self._send(payload)
            result = self._parse(model, response, json_mode=json_mode)
            result = attach_cost(result, provider=self._usage_provider, model=model)
            otel.set_span_attributes(
                llm_span,
                {
                    "gen_ai.response.model": result.model or model,
                    "gen_ai.usage.input_tokens": (
                        result.usage.prompt_tokens if result.usage else 0
                    ),
                    "gen_ai.usage.output_tokens": (
                        result.usage.completion_tokens if result.usage else 0
                    ),
                },
            )
            otel.capture_llm_completion(llm_span, result.text, redact=self._safe)
        duration_ms = int((time.monotonic() - started) * 1000)
        record_spend(self._budget, result.cost_usd)
        log_usage(
            self._event_logger,
            provider=self._usage_provider,
            model=model,
            usage=result.usage,
            duration_ms=duration_ms,
            attempts=attempts,
            prompt_id=prompt_id,
            prompt_version=prompt_version,
            cost_usd=result.cost_usd,
        )
        return result

    def chat_stream(
        self,
        messages: Sequence[Message],
        *,
        model: str,
        json_mode: bool = False,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        images: Sequence[ImageInput] | None = None,
        on_delta: Callable[[str], None],
        prompt_id: str | None = None,
        prompt_version: int | None = None,
    ) -> LLMResult:
        """Run one streaming ``POST {base_url}/v1/messages`` request.

        Sends ``"stream": true`` and consumes the Messages API SSE protocol:
        ``message_start`` carries input tokens, ``content_block_delta`` the
        text (or, in ``json_mode``, ``input_json_delta`` fragments of the
        tool-use input), and ``message_delta`` the final output-token count
        plus stop reason. *on_delta* is called with each incremental piece;
        the returned :class:`LLMResult` matches the non-streaming
        :meth:`chat` result shape. Unlike :meth:`chat` this performs a
        single attempt: retries are deliberately not applied because
        partial deltas may already have been delivered, and a replay
        would duplicate them.
        """
        prepared_images = prepare_images(images, max_side=self._max_image_side)
        payload = self._payload(
            messages,
            model=model,
            json_mode=json_mode,
            max_tokens=max_tokens,
            images=prepared_images,
        )
        payload["stream"] = True

        ensure_allowed(self._budget, self._event_logger)
        with otel.llm_chat_span(
            self._usage_provider, model, prompt_id, prompt_version
        ) as llm_span:
            otel.capture_llm_prompts(llm_span, messages, redact=self._safe)
            started = time.monotonic()
            text_parts: list[str] = []
            tool_input_parts: list[str] | None = None
            truncated = False
            prompt_tokens = 0
            completion_tokens = 0
            response_model = ""
            url = f"{self._base_url}/v1/messages"
            try:
                with self._httpx.Client(
                    timeout=self._timeout, transport=self._transport
                ) as client:
                    with client.stream(
                        "POST", url, json=payload, headers=self._headers()
                    ) as response:
                        self._raise_for_status(response)
                        for _event, data in iter_sse_events(response):
                            chunk = self._decode_event(data)
                            kind = chunk.get("type")
                            if kind == "message_start":
                                message = chunk.get("message") or {}
                                model_name = message.get("model")
                                if isinstance(model_name, str) and model_name:
                                    response_model = model_name
                                usage_data = message.get("usage") or {}
                                prompt_tokens = int(usage_data.get("input_tokens", 0))
                            elif kind == "content_block_start":
                                block = chunk.get("content_block") or {}
                                if block.get("type") == "tool_use":
                                    tool_input_parts = []
                            elif kind == "content_block_delta":
                                delta = chunk.get("delta") or {}
                                delta_type = delta.get("type")
                                if delta_type == "text_delta":
                                    piece = str(delta.get("text", ""))
                                    if piece:
                                        text_parts.append(piece)
                                        on_delta(piece)
                                elif delta_type == "input_json_delta":
                                    piece = str(delta.get("partial_json", ""))
                                    if piece and tool_input_parts is not None:
                                        tool_input_parts.append(piece)
                                        on_delta(piece)
                            elif kind == "message_delta":
                                usage_data = chunk.get("usage") or {}
                                completion_tokens = int(
                                    usage_data.get("output_tokens", 0)
                                )
                                if (chunk.get("delta") or {}).get("stop_reason") == (
                                    "max_tokens"
                                ):
                                    truncated = True
                            elif kind == "message_stop":
                                break
            except self._httpx.TimeoutException as exc:
                raise LLMConnectionError(
                    f"LLM request timed out after {self._timeout:g}s."
                ) from exc
            except self._httpx.TransportError as exc:
                raise LLMConnectionError(
                    f"Could not reach LLM endpoint '{url}': {self._safe(str(exc))}"
                ) from exc

            if json_mode:
                if not tool_input_parts:
                    raise LLMResponseError(
                        "Anthropic response contained no tool_use block."
                    )
                text = "".join(tool_input_parts)
            else:
                text = "".join(text_parts)
                if not text:
                    raise LLMResponseError("LLM response contained no text content.")
            result = LLMResult(
                text=text,
                model=response_model or model,
                usage=TokenUsage.from_parts(
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
                ),
                truncated=truncated,
            )
            result = attach_cost(result, provider=self._usage_provider, model=model)
            otel.set_span_attributes(
                llm_span,
                {
                    "gen_ai.response.model": result.model or model,
                    "gen_ai.usage.input_tokens": (
                        result.usage.prompt_tokens if result.usage else 0
                    ),
                    "gen_ai.usage.output_tokens": (
                        result.usage.completion_tokens if result.usage else 0
                    ),
                },
            )
            otel.capture_llm_completion(llm_span, result.text, redact=self._safe)
            record_spend(self._budget, result.cost_usd)
            log_usage(
                self._event_logger,
                provider=self._usage_provider,
                model=model,
                usage=result.usage,
                duration_ms=int((time.monotonic() - started) * 1000),
                prompt_id=prompt_id,
                prompt_version=prompt_version,
                cost_usd=result.cost_usd,
            )
            return result

    def _payload(
        self,
        messages: Sequence[Message],
        *,
        model: str,
        json_mode: bool,
        max_tokens: int,
        images: list[PreparedImage] | None = None,
        tools: Sequence[ToolSpec] | None = None,
        tool_choice: str | None = None,
    ) -> dict[str, Any]:
        system_parts = [
            message["content"]
            for message in messages
            if message.get("role") == "system"
        ]
        conversation = [
            message for message in messages if message.get("role") != "system"
        ]
        target = last_user_message_index(conversation)
        if images and target < 0:
            raise LLMError("images require at least one message with role 'user'.")
        rendered_messages: list[dict[str, Any]] = []
        images_list = images or []
        for index, message in enumerate(conversation):
            entry_images = images_list if index == target else []
            rendered_messages.append(
                {
                    "role": message["role"],
                    "content": render_anthropic_blocks(
                        message["content"], entry_images
                    ),
                }
            )
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": rendered_messages,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if tools:
            payload["tools"] = [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "input_schema": spec.parameters,
                }
                for spec in tools
            ]
            if tool_choice:
                payload["tool_choice"] = {"type": "auto"}
        elif json_mode:
            payload["tools"] = [
                {
                    "name": _TOOL_NAME,
                    "description": "Return the final answer as a JSON object.",
                    "input_schema": self._tool_schema,
                }
            ]
            payload["tool_choice"] = {"type": "tool", "name": _TOOL_NAME}
        return payload

    def _headers(self) -> dict[str, str]:
        headers = {"anthropic-version": _API_VERSION}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        return headers

    def _send(self, payload: dict[str, Any]) -> tuple[httpx.Response, int]:
        """POST the payload with retries; return the response and attempts.

        Each attempt is bounded by the configured timeout; transient
        failures are retried per :mod:`rpaforge.llm._retry` and the
        final response is mapped through the typed error hierarchy.
        """
        url = f"{self._base_url}/v1/messages"

        def attempt() -> httpx.Response:
            try:
                with self._httpx.Client(
                    timeout=self._timeout, transport=self._transport
                ) as client:
                    return client.post(url, json=payload, headers=self._headers())  # type: ignore[no-any-return]
            except self._httpx.TimeoutException as exc:
                raise LLMConnectionError(
                    f"LLM request timed out after {self._timeout:g}s."
                ) from exc
            except self._httpx.TransportError as exc:
                raise LLMConnectionError(
                    f"Could not reach LLM endpoint '{url}': {self._safe(str(exc))}"
                ) from exc

        response, attempts = run_with_retries(
            attempt,
            policy=self._retry_policy,
            cancel_token=self._cancel_token,
            sleep=self._retry_sleep,
        )
        self._raise_for_status(response)
        return response, attempts

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map non-2xx statuses to the shared error hierarchy."""
        if response.status_code == _AUTH_STATUS:
            raise LLMAuthError(
                f"LLM endpoint rejected the API key (HTTP {_AUTH_STATUS})."
            )
        if response.status_code >= 400:
            body = response.read().decode(errors="replace")
            raise LLMResponseError(
                f"LLM request failed (HTTP {response.status_code}): "
                f"{self._safe(body[:500])}"
            )

    def _decode_event(self, data: str) -> dict[str, Any]:
        """Parse one SSE JSON event, raising on malformed payloads."""
        try:
            chunk = json.loads(data)
        except ValueError as exc:
            raise LLMResponseError(
                "LLM endpoint returned a malformed SSE event."
            ) from exc
        if not isinstance(chunk, dict):
            raise LLMResponseError("LLM endpoint returned a malformed SSE event.")
        return chunk

    def _parse(
        self, model: str, response: httpx.Response, *, json_mode: bool
    ) -> LLMResult:
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMResponseError("LLM endpoint returned a non-JSON body.") from exc
        if not isinstance(data, dict):
            raise LLMResponseError("LLM endpoint returned an unexpected payload.")
        error = data.get("error")
        if isinstance(error, dict) and error.get("message"):
            raise LLMResponseError(
                f"LLM upstream error ({error.get('type', 'unknown')}): "
                f"{self._safe(str(error['message']))}"
            )

        blocks = data.get("content") or []
        text = self._extract_text(blocks, json_mode=json_mode)
        tool_calls = self._parse_tool_calls(blocks)
        usage_data = data.get("usage") or {}
        usage = TokenUsage.from_parts(
            prompt_tokens=int(usage_data.get("input_tokens", 0)),
            completion_tokens=int(usage_data.get("output_tokens", 0)),
        )
        return LLMResult(
            text=text,
            model=str(data.get("model", "") or model),
            usage=usage,
            truncated=data.get("stop_reason") == "max_tokens",
            tool_calls=tool_calls,
        )

    def _parse_tool_calls(self, blocks: Any) -> tuple[ToolCall, ...]:
        """Parse Anthropic ``tool_use`` content blocks into ToolCalls."""
        if not isinstance(blocks, list):
            return ()
        parsed: list[ToolCall] = []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = str(block.get("name", ""))
            if not name:
                continue
            arguments = block.get("input")
            if not isinstance(arguments, dict):
                raise LLMResponseError(f"tool_use block '{name}' has non-object input.")
            parsed.append(
                ToolCall(
                    name=name,
                    arguments=dict(arguments),
                    call_id=str(block.get("id", "")),
                )
            )
        return tuple(parsed)

    def _extract_text(self, blocks: Any, *, json_mode: bool) -> str:
        if not isinstance(blocks, list):
            raise LLMResponseError("LLM response contained no content blocks.")
        tool_use = next(
            (
                block
                for block in blocks
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and isinstance(block.get("input"), dict)
            ),
            None,
        )
        if tool_use is not None:
            return json.dumps(tool_use["input"], ensure_ascii=False)
        text = "".join(
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
        if json_mode:
            raise LLMResponseError("Anthropic response contained no tool_use block.")
        if not text:
            raise LLMResponseError("LLM response contained no text content.")
        return text

    def _safe(self, text: str) -> str:
        return redact_secrets(text, (self._api_key,))
