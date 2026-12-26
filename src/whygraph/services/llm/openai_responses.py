"""The ``openai`` chat adapter: chat-completions, else the Responses API.

OpenAI's newer reasoning models refuse function tools together with reasoning
on the chat-completions endpoint: some then accept only
``reasoning_effort: "none"``, others accept no value at all. The refusal names
``/v1/responses``, and the adapter then runs the turn there
(:func:`_points_to_responses`). A model that chat-completions accepts stays on
it: on the Responses API ``gpt-4.1-mini`` picked different tools for the same
question, and a compatible server may have no ``/responses`` at all.

Three things differ from chat-completions on the wire:

* The conversation is a flat list of **items**: a tool call and its result
  are items of their own, not parts of a message.
* The API is used **statelessly** (``store: false``), so nothing is kept at
  OpenAI. A round's output items, the encrypted reasoning among them, go back
  verbatim on the next round of the same turn (:attr:`TurnDone.replay`, key
  :data:`REPLAY_KEY`). They are never stored with the chat.
* ``strict`` is sent as ``False``: the endpoint otherwise turns strict schemas
  on, and the tools here have optional parameters.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from typing import Any

import httpx
import openai

from .chat import (
    REFUSAL_REASONS,
    ChatMessage,
    ChatRequest,
    ChatStreamEvent,
    TextDelta,
    ToolCall,
    ToolCallMade,
    ToolSpec,
    TurnDone,
)
from .exceptions import LlmError
from .openai_chat import OpenAIChatAdapter, _effort_code
from .usage import UsageFields, openai_responses_usage_fields

_log = logging.getLogger(__name__)

REPLAY_KEY = "openai_items"
"""The replay key that holds one round's output items."""

_FINAL_EVENTS = frozenset({"response.completed", "response.incomplete"})
_TEXT_EVENTS = frozenset({"response.output_text.delta", "response.refusal.delta"})


_responses_only: set[tuple[str, bool]] = set()
"""``(model, effort was set)`` pairs that chat-completions refused, so the
process asks each only once. The refusal comes before any token is spent."""


def _points_to_responses(exc: BaseException | None) -> bool:
    """Whether OpenAI refused a request that the Responses API may accept.

    Either the refusal names that API, or it refuses the value of the effort:
    chat-completions checks the value first, and it has fewer levels there.
    """
    if not isinstance(exc, openai.APIStatusError) or exc.status_code not in (400, 404):
        return False
    message = str(exc)
    return "v1/responses" in message or (
        "Unsupported value: 'reasoning_effort'" in message
    )


def _tool_payload(tools: tuple[ToolSpec, ...]) -> list[dict]:
    """Render :class:`ToolSpec`s into the Responses ``tools`` array."""
    return [
        {
            "type": "function",
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
            "strict": False,
        }
        for spec in tools
    ]


def _input_items(messages: tuple[ChatMessage, ...]) -> list[dict]:
    """Render :class:`ChatMessage`s into Responses input items."""
    items: list[dict] = []
    for message in messages:
        if message.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.tool_call_id,
                    "output": message.content,
                }
            )
            continue
        replayed = (message.replay or {}).get(REPLAY_KEY)
        if message.role == "assistant" and replayed:
            items.extend(replayed)
            continue
        if message.content or not message.tool_calls:
            items.append({"role": message.role, "content": message.content})
        items.extend(
            {
                "type": "function_call",
                "call_id": call.id,
                "name": call.name,
                "arguments": json.dumps(call.arguments),
            }
            for call in message.tool_calls
        )
    return items


def _plain(value: Any) -> dict:
    """An SDK model as a dict.

    The SDK leaves an object a raw dict when it holds a value the installed
    version does not know, such as a newer effort level.
    """
    if isinstance(value, Mapping):
        return dict(value)
    return value.model_dump(exclude_none=True, warnings=False)


def _tool_call(item: dict) -> ToolCall:
    """Parse one finished ``function_call`` item.

    Raises
    ------
    LlmError
        If the arguments are not a JSON object.
    """
    name, raw = item["name"], (item.get("arguments") or "").strip()
    try:
        arguments = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise LlmError(
            f"openai stream: malformed arguments for tool {name}: {raw[:200]!r}"
        ) from exc
    if not isinstance(arguments, dict):
        raise LlmError(
            f"openai stream: tool {name} arguments must be a JSON object, "
            f"got {type(arguments).__name__}"
        )
    return ToolCall(id=item["call_id"], name=name, arguments=arguments)


def _finish_reason(response: dict, *, has_calls: bool) -> str:
    """The final response's state in the chat-completions words the port uses."""
    if response.get("status") != "incomplete":
        return "tool_calls" if has_calls else "stop"
    reason = (response.get("incomplete_details") or {}).get("reason")
    return "length" if reason == "max_output_tokens" else reason or "length"


class OpenAIResponsesAdapter(OpenAIChatAdapter):
    """:class:`OpenAIChatAdapter` that can run a turn on the Responses API."""

    def stream_turn(self, request: ChatRequest) -> Iterator[ChatStreamEvent]:
        """Stream one turn, on the Responses API for a model that needs it.

        See :meth:`whygraph.services.llm.chat.ChatClient.stream_turn` for the
        contract.
        """
        key = (self.model, bool(request.effort))
        if key not in _responses_only:
            try:
                yield from super().stream_turn(request)
                return
            except LlmError as exc:
                if not _points_to_responses(exc.__cause__):
                    raise
            _log.info("openai: %s uses the Responses API", self.model)
            _responses_only.add(key)
        yield from self._stream_responses(request)

    def _stream_responses(self, request: ChatRequest) -> Iterator[ChatStreamEvent]:
        """Stream one turn from the Responses endpoint.

        Tool calls are emitted after the stream, once it is known whether the
        round was cut off or filtered.
        """
        items = _input_items(request.messages)
        if not items:
            raise LlmError("OpenAIResponsesAdapter requires at least one message")

        kwargs: dict[str, Any] = {
            "model": self.model,
            "input": items,
            "stream": True,
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "timeout": request.timeout_sec or self._default_timeout,
        }
        if request.tools:
            kwargs["tools"] = _tool_payload(request.tools)
            if request.tool_choice == "none":
                kwargs["tool_choice"] = "none"
        if request.effort:
            kwargs["reasoning"] = {"effort": request.effort}
        if request.max_tokens is not None:
            kwargs["max_output_tokens"] = request.max_tokens
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature

        output: list[dict] = []
        final: dict | None = None
        try:
            stream = self._client.responses.create(**kwargs)
            self._active = stream
            for event in stream:
                if event.type in _TEXT_EVENTS:
                    if event.delta:
                        yield TextDelta(text=event.delta)
                elif event.type == "response.output_item.done":
                    output.append(_plain(event.item))
                elif event.type in _FINAL_EVENTS:
                    final = _plain(event.response)
                elif event.type == "response.failed":
                    error = _plain(event.response).get("error") or {}
                    detail = error.get("message") or "response failed"
                    raise LlmError(f"openai API error: {detail}")
                elif event.type == "error":
                    raise LlmError(f"openai API error: {event.message}")
        except openai.OpenAIError as exc:
            raise LlmError(
                f"openai API error: {exc}",
                request_id=getattr(exc, "request_id", None),
                code=_effort_code(exc, request),
            ) from exc
        except httpx.TransportError as exc:
            # Once a stream has started the SDK no longer wraps transport
            # errors: a read timeout or a dropped connection arrives raw.
            raise LlmError(
                f"{self.provider} stream interrupted: {type(exc).__name__}"
            ) from exc
        finally:
            self._active = None

        calls = [item for item in output if item["type"] == "function_call"]
        finish_reason = (
            _finish_reason(final, has_calls=bool(calls)) if final is not None else None
        )
        if finish_reason not in REFUSAL_REASONS:
            for item in calls:
                if item.get("status") == "incomplete":
                    _log.info("dropped tool call %s cut off by the limit", item["name"])
                    continue
                yield ToolCallMade(call=_tool_call(item))

        # A cut-off round may hold a call that was dropped, or reasoning
        # without the item it belongs to; the API refuses both.
        complete = finish_reason in ("stop", "tool_calls")
        usage: UsageFields = openai_responses_usage_fields(
            final.get("usage") if final is not None else None
        )
        yield TurnDone(
            finish_reason=finish_reason,
            model=final.get("model") if final is not None else None,
            replay=(
                {
                    # Nothing is stored at OpenAI, so an id refers to nothing.
                    REPLAY_KEY: [
                        {k: v for k, v in item.items() if k not in ("id", "status")}
                        for item in output
                    ]
                }
                if complete and output
                else None
            ),
            **usage,
        )


__all__ = ["OpenAIResponsesAdapter"]
