"""The OpenAI Responses chat adapter: wire shapes, events and replay."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import openai
import pytest
from openai.types.responses import (
    Response,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseReasoningItem,
)

from whygraph.core.config import LlmConfig, OpenAIConfig
from whygraph.services.llm import (
    ChatMessage,
    ChatRequest,
    LlmError,
    OpenAIChatAdapter,
    TextDelta,
    ToolCall,
    ToolCallMade,
    ToolSpec,
    make_chat_client,
)
from whygraph.services.llm import openai_responses
from whygraph.services.llm.openai_responses import OpenAIResponsesAdapter

TOOL = ToolSpec(
    name="search_symbols",
    description="Find symbols by name.",
    parameters={"type": "object", "properties": {"query": {"type": "string"}}},
)
USER = ChatMessage(role="user", content="hi")


def _call(call_id="c1", arguments='{"query": "x"}', status="completed"):
    return ResponseFunctionToolCall(
        id=f"fc_{call_id}",
        type="function_call",
        call_id=call_id,
        name="search_symbols",
        arguments=arguments,
        status=status,
    )


def _reasoning():
    return ResponseReasoningItem(
        id="rs_1", type="reasoning", summary=[], encrypted_content="secret"
    )


def _message(text="Let me look."):
    return ResponseOutputMessage.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    )


def _text(text):
    return SimpleNamespace(type="response.output_text.delta", delta=text)


def _done(item):
    return SimpleNamespace(type="response.output_item.done", item=item)


def _final(status="completed", reason=None, *, raw=False):
    """The last event, its response an SDK model or (``raw``) a plain dict."""
    response = {
        "id": "resp_1",
        "status": status,
        "incomplete_details": {"reason": reason} if reason else None,
        "model": "served-model",
        "output": [],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "input_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 5},
            "output_tokens_details": {"reasoning_tokens": 7},
        },
    }
    return SimpleNamespace(
        type=f"response.{status}",
        response=response if raw else Response.construct(**response),
    )


def _run(events, request=None, *, raises=None):
    """Run one turn against a fake SDK; return its events and the kwargs sent."""
    sent: dict = {}

    def create(**kwargs):
        sent.update(kwargs)
        if raises is not None:
            raise raises
        return iter(events)

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    adapter = OpenAIResponsesAdapter(model="m", client=client)
    request = request or ChatRequest(messages=(USER,), tools=(TOOL,))
    return list(adapter._stream_responses(request)), sent


@pytest.mark.parametrize("raw", [False, True])
def test_text_and_usage(raw: bool) -> None:
    # The SDK leaves a response that echoes an effort it does not know a dict.
    events, sent = _run(
        [_text("Hel"), _text("lo"), _done(_message("Hello")), _final(raw=raw)]
    )
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["Hel", "lo"]
    done = events[-1]
    assert (done.finish_reason, done.model) == ("stop", "served-model")
    assert (done.input_tokens, done.output_tokens) == (100, 20)
    assert (done.cache_read_tokens, done.cache_write_tokens) == (60, 5)
    assert (done.reasoning_tokens, done.cost_usd) == (7, None)
    # Nothing is kept at OpenAI, and no effort is sent unless one is set.
    assert sent["store"] is False
    assert "reasoning" not in sent and "tool_choice" not in sent


def test_request_parameters() -> None:
    _, sent = _run(
        [_final()],
        ChatRequest(
            messages=(USER,),
            tools=(TOOL,),
            tool_choice="none",
            effort="high",
            max_tokens=4096,
        ),
    )
    assert sent["reasoning"] == {"effort": "high"}
    assert sent["max_output_tokens"] == 4096
    assert sent["tool_choice"] == "none"
    # Optional parameters would break under the endpoint's strict default.
    assert sent["tools"] == [
        {
            "type": "function",
            "name": "search_symbols",
            "description": "Find symbols by name.",
            "parameters": TOOL.parameters,
            "strict": False,
        }
    ]


def test_a_round_is_replayed_verbatim_without_ids() -> None:
    events, _ = _run([_done(_reasoning()), _done(_message()), _done(_call()), _final()])
    assert [e.call for e in events if isinstance(e, ToolCallMade)] == [
        ToolCall(id="c1", name="search_symbols", arguments={"query": "x"})
    ]
    done = events[-1]
    assert done.finish_reason == "tool_calls"

    _, sent = _run(
        [_final()],
        ChatRequest(
            messages=(
                USER,
                ChatMessage(
                    role="assistant",
                    content="Let me look.",
                    tool_calls=(events[-2].call,),
                    replay=done.replay,
                ),
                ChatMessage(role="tool", content="{}", tool_call_id="c1"),
            ),
            tools=(TOOL,),
        ),
    )
    _, reasoning, message, call, output = sent["input"]
    assert reasoning["encrypted_content"] == "secret"
    assert message["content"][0]["text"] == "Let me look."
    assert call["call_id"] == "c1"
    assert not any({"id", "status"} & set(i) for i in (reasoning, message, call))
    assert output == {"type": "function_call_output", "call_id": "c1", "output": "{}"}


def test_stored_history_is_rebuilt_without_a_replay() -> None:
    call = ToolCall(id="toolu_1", name="search_symbols", arguments={"query": "x"})
    _, sent = _run(
        [_final()],
        ChatRequest(
            messages=(
                ChatMessage(role="system", content="s"),
                USER,
                ChatMessage(
                    role="assistant",
                    tool_calls=(call,),
                    replay={"reasoning_content": "another provider's"},
                ),
                ChatMessage(role="tool", content="r", tool_call_id="toolu_1"),
                ChatMessage(role="assistant", content="answer"),
            )
        ),
    )
    assert sent["input"] == [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "hi"},
        {
            "type": "function_call",
            "call_id": "toolu_1",
            "name": "search_symbols",
            "arguments": '{"query": "x"}',
        },
        {"type": "function_call_output", "call_id": "toolu_1", "output": "r"},
        {"role": "assistant", "content": "answer"},
    ]
    assert "tools" not in sent


def test_a_cut_off_round_keeps_whole_calls_and_replays_nothing() -> None:
    events, _ = _run(
        [
            _done(_call("c1")),
            _done(_call("c2", '{"que', status="incomplete")),
            _final("incomplete", "max_output_tokens"),
        ]
    )
    assert [e.call.id for e in events if isinstance(e, ToolCallMade)] == ["c1"]
    assert (events[-1].finish_reason, events[-1].replay) == ("length", None)


def test_a_filtered_round_dispatches_nothing() -> None:
    events, _ = _run([_done(_call()), _final("incomplete", "content_filter")])
    assert [type(e).__name__ for e in events] == ["TurnDone"]
    assert events[-1].finish_reason == "content_filter"


def test_a_stream_without_a_final_event_still_finishes() -> None:
    events, _ = _run([_done(_call())])
    assert isinstance(events[0], ToolCallMade)
    assert events[-1].finish_reason is None and events[-1].input_tokens is None


@pytest.mark.parametrize("arguments", ["{not json", "[1]"])
def test_malformed_arguments_raise(arguments: str) -> None:
    with pytest.raises(LlmError, match="search_symbols"):
        _run([_done(_call(arguments=arguments)), _final()])


@pytest.mark.parametrize(
    "event",
    [
        SimpleNamespace(
            type="response.failed",
            response={"error": {"message": "overloaded"}},
        ),
        SimpleNamespace(type="error", message="overloaded"),
    ],
)
def test_failure_events_raise(event) -> None:
    with pytest.raises(LlmError, match="overloaded"):
        _run([event])


def test_an_effort_rejection_is_effort_unsupported() -> None:
    message = "Unsupported parameter: 'reasoning.effort' is not supported"
    exc = openai.BadRequestError(
        message,
        response=httpx.Response(400, request=httpx.Request("POST", "https://x")),
        body={"param": "reasoning.effort", "message": message},
    )
    with pytest.raises(LlmError) as info:
        _run([], ChatRequest(messages=(USER,), effort="high"), raises=exc)
    assert info.value.code == "effort_unsupported"


def test_a_dropped_connection_becomes_llm_error() -> None:
    def events():
        yield _text("a")
        raise httpx.ReadTimeout("slow")

    with pytest.raises(LlmError, match="interrupted: ReadTimeout"):
        _run(events())


REFUSAL = (
    "On this model, function tools conflict with the default 'reasoning_effort' in "
    "Chat Completions. For reasoning across tool turns, check whether /v1/responses "
    "supports your model and settings."
)


def _status_error(message, status=400):
    response = httpx.Response(status, request=httpx.Request("POST", "https://x"))
    kind = openai.BadRequestError if status == 400 else openai.NotFoundError
    return kind(message, response=response, body={"param": "reasoning_effort"})


def _both(monkeypatch, *, chat_error=None):
    """An adapter whose two endpoints record their calls."""
    monkeypatch.setattr(openai_responses, "_responses_only", set())
    used: list[str] = []

    def chat(**kwargs):
        used.append("chat")
        if chat_error is not None:
            raise chat_error
        return iter([])

    def responses(**kwargs):
        used.append("responses")
        return iter([_text("ok"), _final()])

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=chat)),
        responses=SimpleNamespace(create=responses),
    )
    return OpenAIResponsesAdapter(model="m", client=client), used


def test_a_model_that_chat_completions_accepts_stays_there(monkeypatch) -> None:
    adapter, used = _both(monkeypatch)
    list(adapter.stream_turn(ChatRequest(messages=(USER,), tools=(TOOL,))))
    assert used == ["chat"]


@pytest.mark.parametrize(
    ("message", "status"),
    [
        (REFUSAL, 400),
        ("This model is only supported in v1/responses", 404),
        ("Unsupported value: 'reasoning_effort' does not support 'max'", 400),
    ],
)
def test_a_refusal_moves_the_turn(monkeypatch, message, status) -> None:
    adapter, used = _both(monkeypatch, chat_error=_status_error(message, status))
    request = ChatRequest(messages=(USER,), tools=(TOOL,))
    events = list(adapter.stream_turn(request))
    assert [type(e).__name__ for e in events] == ["TextDelta", "TurnDone"]
    # The next round does not ask chat-completions again.
    list(adapter.stream_turn(request))
    assert used == ["chat", "responses", "responses"]
    # With an effort set the model may answer differently, so that is asked.
    list(adapter.stream_turn(ChatRequest(messages=(USER,), effort="high")))
    assert used[3:] == ["chat", "responses"]


def test_any_other_refusal_is_raised(monkeypatch) -> None:
    adapter, used = _both(monkeypatch, chat_error=_status_error("bad reasoning_effort"))
    with pytest.raises(LlmError) as info:
        list(adapter.stream_turn(ChatRequest(messages=(USER,), effort="max")))
    assert info.value.code == "effort_unsupported"
    assert used == ["chat"]


def test_only_the_openai_provider_can_move() -> None:
    config = LlmConfig(openai=OpenAIConfig(api_key="k"))
    assert type(make_chat_client("openai", config=config)) is OpenAIResponsesAdapter
    assert type(make_chat_client("deepseek", config=config)) is OpenAIChatAdapter
