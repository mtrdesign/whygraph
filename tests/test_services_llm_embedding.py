"""Tests for the embedding port (:mod:`whygraph.services.llm.embedding`).

No network: both adapters run on their real SDK client over an
``httpx.MockTransport``, so the tests see the request each SDK sends (the
path, the key, the body, the timeout, the number of attempts) and the SDK's
own error classes.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
import ollama
import openai
import pytest

from whygraph.core.config import Config
from whygraph.core.usage import UsageRecord, UsageScope, record_usage, use_usage_sink
from whygraph.services.llm import LlmAuthError, LlmError, LlmKeyMissing
from whygraph.services.llm import embedding as embedding_module
from whygraph.services.llm.embedding import (
    DEFAULT_EMBED_MODELS,
    EMBED_BAD_REQUEST,
    EMBED_NOT_CONFIGURED,
    EMBED_RATE_LIMITED,
    EMBED_UNREACHABLE,
    OLLAMA_KEEP_ALIVE,
    OPENROUTER_BASE_URL,
    EmbeddingClient,
    EmbeddingResponse,
    OllamaEmbeddingAdapter,
    OpenAIEmbeddingAdapter,
    embedding_prefix,
    make_embedding_client,
)

SECRET = "SECRET-INTERNAL"
FAKE_HOST = "provider.invalid"


class _Wire:
    """A fake provider: records every request and answers from ``respond``."""

    def __init__(self, respond) -> None:  # noqa: ANN001 -- a handler callable
        self.requests: list[httpx.Request] = []
        self._respond = respond

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


def _openai_answer(vectors, *, usage=None, model="served-model", order=None):  # noqa: ANN001, ANN202
    """An ``/embeddings`` answer in the OpenAI shape."""
    rows = [
        {"object": "embedding", "index": index, "embedding": vector}
        for index, vector in enumerate(vectors)
    ]
    if order is not None:
        rows = [rows[i] for i in order]
    body = {"object": "list", "model": model, "data": rows}
    if usage is not None:
        body["usage"] = usage
    return lambda request: httpx.Response(200, json=body)


def _openai_adapter(wire: _Wire, **kwargs) -> OpenAIEmbeddingAdapter:  # noqa: ANN003
    sdk = openai.OpenAI(
        api_key="sk-test",
        base_url=f"http://{FAKE_HOST}/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(wire)),
    )
    kwargs.setdefault("model", "text-embedding-3-small")
    return OpenAIEmbeddingAdapter(client=sdk, **kwargs)


def _ollama_adapter(wire: _Wire, model: str) -> OllamaEmbeddingAdapter:
    sdk = ollama.Client(
        host=f"http://{FAKE_HOST}:11434", transport=httpx.MockTransport(wire)
    )
    return OllamaEmbeddingAdapter(model=model, client=sdk)


def _ollama_answer(vectors, *, tokens=8, model="served-ollama"):  # noqa: ANN001, ANN202
    body = {"model": model, "embeddings": vectors, "prompt_eval_count": tokens}
    return lambda request: httpx.Response(200, json=body)


def _assert_unit_rows(vectors: np.ndarray) -> None:
    assert vectors.dtype == np.float32
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-6)


# --- the port ---------------------------------------------------------------


def test_both_adapters_implement_the_port() -> None:
    assert issubclass(OpenAIEmbeddingAdapter, EmbeddingClient)
    assert issubclass(OllamaEmbeddingAdapter, EmbeddingClient)
    with pytest.raises(TypeError):
        EmbeddingClient(model="x")  # type: ignore[abstract]


# --- the OpenAI adapter -----------------------------------------------------


def test_openai_sends_the_documented_request_and_reads_tokens() -> None:
    wire = _Wire(
        _openai_answer(
            [[3.0, 4.0], [0.0, 2.0]], usage={"prompt_tokens": 11, "total_tokens": 11}
        )
    )
    adapter = _openai_adapter(wire)

    response = adapter.embed(["first text", "second text"], purpose="document")

    (request,) = wire.requests
    assert request.method == "POST"
    assert request.url.path == "/v1/embeddings"
    assert request.headers["authorization"] == "Bearer sk-test"
    assert wire.bodies[0] == {
        "model": "text-embedding-3-small",
        "input": ["first text", "second text"],
        "encoding_format": "float",
    }
    assert isinstance(response, EmbeddingResponse)
    assert response.model == "served-model"
    assert response.input_tokens == 11
    assert response.cost_usd is None
    assert response.vectors.shape == (2, 2)
    _assert_unit_rows(response.vectors)
    assert np.allclose(response.vectors, [[0.6, 0.8], [0.0, 1.0]])


def test_openai_puts_rows_back_in_input_order() -> None:
    wire = _Wire(_openai_answer([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], order=[2, 0, 1]))
    response = _openai_adapter(wire).embed(["a", "b", "c"], purpose="document")
    assert np.allclose(response.vectors[0], [1.0, 0.0])
    assert np.allclose(response.vectors[1], [0.0, 1.0])
    assert np.allclose(response.vectors[2], [0.70710678, 0.70710678])


def test_openai_adds_no_prefix_for_either_purpose() -> None:
    wire = _Wire(_openai_answer([[1.0, 0.0]]))
    adapter = _openai_adapter(wire, model="nomic-embed-text")
    adapter.embed(["a question"], purpose="query")
    adapter.embed(["a document"], purpose="document")
    assert [body["input"] for body in wire.bodies] == [["a question"], ["a document"]]


def test_openai_timeout_and_max_retries_reach_the_sdk() -> None:
    wire = _Wire(lambda request: httpx.Response(429, json={"error": {"message": "x"}}))
    adapter = _openai_adapter(wire)

    with pytest.raises(LlmError):
        adapter.embed(["text"], purpose="query", timeout=3.0, max_retries=0)

    # `max_retries=0` is one attempt; the SDK's default would retry a 429.
    (request,) = wire.requests
    assert request.extensions["timeout"]["read"] == 3.0
    assert request.extensions["timeout"]["connect"] == 3.0


def test_openai_uses_its_default_timeout_when_none_is_given() -> None:
    wire = _Wire(_openai_answer([[1.0, 0.0]]))
    _openai_adapter(wire, timeout_sec=42).embed(["text"], purpose="document")
    assert wire.requests[0].extensions["timeout"]["read"] == 42


def test_openrouter_cost_is_read_when_the_provider_reports_one() -> None:
    usage = {"prompt_tokens": 7, "total_tokens": 7, "cost": 0.00014}
    wire = _Wire(_openai_answer([[1.0, 0.0]], usage=usage))
    response = _openai_adapter(wire, provider="openrouter").embed(
        ["text"], purpose="document"
    )
    assert response.input_tokens == 7
    assert response.cost_usd == pytest.approx(0.00014)

    # The same field from a provider that does not own it is ignored.
    plain = _openai_adapter(_Wire(_openai_answer([[1.0, 0.0]], usage=usage)))
    assert plain.embed(["text"], purpose="document").cost_usd is None


def test_openai_without_a_key_raises_key_missing(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    adapter = OpenAIEmbeddingAdapter(model="text-embedding-3-small")
    with pytest.raises(LlmKeyMissing) as raised:
        adapter.embed(["text"], purpose="document")
    assert "openai" in str(raised.value)


# --- the Ollama adapter -----------------------------------------------------


def test_ollama_sends_the_documented_request_and_reads_tokens() -> None:
    wire = _Wire(_ollama_answer([[0.0, 5.0], [6.0, 8.0]], tokens=9))
    adapter = _ollama_adapter(wire, "embeddinggemma")

    response = adapter.embed(["first text", "second text"], purpose="document")

    (request,) = wire.requests
    assert request.method == "POST"
    assert request.url.path == "/api/embed"
    assert wire.bodies[0] == {
        "model": "embeddinggemma",
        "input": ["first text", "second text"],
        "keep_alive": OLLAMA_KEEP_ALIVE,
    }
    assert OLLAMA_KEEP_ALIVE == "10m"
    assert response.model == "served-ollama"
    assert response.input_tokens == 9
    assert response.cost_usd is None
    _assert_unit_rows(response.vectors)
    assert np.allclose(response.vectors, [[0.0, 1.0], [0.6, 0.8]])


@pytest.mark.parametrize(
    ("model", "purpose", "prefix"),
    [
        ("nomic-embed-text", "document", "search_document: "),
        ("nomic-embed-text", "query", "search_query: "),
        ("nomic-embed-text:latest", "query", "search_query: "),
        ("library/nomic-embed-text:v1.5", "document", "search_document: "),
        ("mxbai-embed-large", "document", ""),
        (
            "mxbai-embed-large",
            "query",
            "Represent this sentence for searching relevant passages: ",
        ),
        (
            "mxbai-embed-large:335m",
            "query",
            "Represent this sentence for searching relevant passages: ",
        ),
        ("embeddinggemma", "document", ""),
        ("embeddinggemma", "query", ""),
        ("all-minilm", "query", ""),
    ],
)
def test_ollama_prefix_for_each_model_and_purpose(
    model: str, purpose: str, prefix: str
) -> None:
    assert embedding_prefix("ollama", model, purpose) == prefix  # type: ignore[arg-type]

    wire = _Wire(_ollama_answer([[1.0, 0.0]]))
    _ollama_adapter(wire, model).embed(["the text"], purpose=purpose)  # type: ignore[arg-type]
    # The adapter sends exactly what the pure function says.
    assert wire.bodies[0]["input"] == [prefix + "the text"]


@pytest.mark.parametrize("provider", ["openai", "openrouter"])
def test_prefix_is_empty_for_the_other_providers(provider: str) -> None:
    assert embedding_prefix(provider, "nomic-embed-text", "query") == ""
    assert embedding_prefix(provider, "mxbai-embed-large", "query") == ""


def test_ollama_timeout_reaches_the_sdk_client(monkeypatch) -> None:  # noqa: ANN001
    wire = _Wire(_ollama_answer([[1.0, 0.0]]))
    built: list[dict] = []
    real_client = ollama.Client

    def fake_client(**kwargs):  # noqa: ANN003, ANN202
        built.append(kwargs)
        return real_client(transport=httpx.MockTransport(wire), **kwargs)

    monkeypatch.setattr(embedding_module.ollama, "Client", fake_client)
    adapter = OllamaEmbeddingAdapter(
        model="embeddinggemma", host=f"http://{FAKE_HOST}:11434", timeout_sec=77
    )

    adapter.embed(["text"], purpose="query", timeout=3.0, max_retries=0)
    adapter.embed(["text"], purpose="query", timeout=3.0)
    adapter.embed(["text"], purpose="document")

    # One SDK client for each timeout value, with the configured host.
    assert built == [
        {"host": f"http://{FAKE_HOST}:11434", "timeout": 3.0},
        {"host": f"http://{FAKE_HOST}:11434", "timeout": 77},
    ]
    reads = [request.extensions["timeout"]["read"] for request in wire.requests]
    assert reads == [3.0, 3.0, 77]
    assert all(body["keep_alive"] == "10m" for body in wire.bodies)


# --- shared behaviour -------------------------------------------------------


def _adapters(wire: _Wire) -> list[EmbeddingClient]:
    return [_openai_adapter(wire), _ollama_adapter(wire, "embeddinggemma")]


def test_an_empty_list_makes_no_call() -> None:
    wire = _Wire(lambda request: httpx.Response(500))
    for adapter in _adapters(wire):
        response = adapter.embed([], purpose="document")
        assert response.vectors.shape == (0, 0)
        assert response.vectors.dtype == np.float32
        assert response.model == adapter.model
        assert response.input_tokens is None
    assert wire.requests == []


@pytest.mark.parametrize("bad", ["", "   ", " \n\t "])
def test_an_empty_text_is_refused_before_any_call(bad: str) -> None:
    wire = _Wire(lambda request: httpx.Response(500))
    for adapter in _adapters(wire):
        with pytest.raises(ValueError, match="index 1"):
            adapter.embed(["fine", bad], purpose="document")
    assert wire.requests == []


def test_a_zero_vector_stays_zero() -> None:
    wire = _Wire(_ollama_answer([[0.0, 0.0], [2.0, 0.0]]))
    response = _ollama_adapter(wire, "embeddinggemma").embed(
        ["a", "b"], purpose="document"
    )
    assert np.array_equal(response.vectors, [[0.0, 0.0], [1.0, 0.0]])


@pytest.mark.parametrize(
    "vectors",
    [
        [[1.0, 0.0]],  # one row for two texts
        [[1.0, 0.0], [1.0]],  # ragged
        [[], []],  # no dimensions
        "not a list",
        None,
    ],
)
def test_a_malformed_answer_is_an_llm_error(vectors) -> None:  # noqa: ANN001
    data = vectors
    if isinstance(vectors, list):
        data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    openai_body = {"object": "list", "model": "m", "data": data}
    for adapter in (
        _openai_adapter(_Wire(lambda request: httpx.Response(200, json=openai_body))),
        _ollama_adapter(_Wire(_ollama_answer(vectors)), "embeddinggemma"),
    ):
        with pytest.raises(LlmError, match="malformed response") as raised:
            adapter.embed(["a", "b"], purpose="document")
        assert raised.value.code is None
        assert "not a list" not in str(raised.value)
        # The provider answered: the error carries what the meter needs.
        assert raised.value.billed.vectors.shape == (0, 0)


def test_an_unusable_answer_carries_its_token_count_for_the_meter() -> None:
    class _Sink:
        scope = UsageScope(source="mcp")

        def __init__(self) -> None:
            self.records: list[UsageRecord] = []

        def record(self, rec: UsageRecord) -> None:
            self.records.append(rec)

        def blocked_scope(self) -> str | None:
            return None

    usage = {"prompt_tokens": 21, "total_tokens": 21, "cost": 0.0003}
    cases = [
        (
            _openai_adapter(
                _Wire(_openai_answer([[1.0, 0.0]], usage=usage)),
                provider="openrouter",
                model="openai/text-embedding-3-small",
            ),
            ("served-model", 21, 0.0003),
        ),
        (
            _ollama_adapter(_Wire(_ollama_answer([[1.0, 0.0]])), "embeddinggemma"),
            ("served-ollama", 8, None),
        ),
    ]
    for adapter, (served, tokens, cost) in cases:
        with pytest.raises(LlmError, match="malformed response") as raised:
            adapter.embed(["a", "b"], purpose="document")  # one row for two texts
        billed = raised.value.billed
        assert isinstance(billed, EmbeddingResponse)
        assert (billed.model, billed.input_tokens) == (served, tokens)
        assert billed.cost_usd == (pytest.approx(cost) if cost else None)
        sink = _Sink()
        with use_usage_sink(sink):
            record_usage(
                "embed",
                billed,
                provider=adapter.provider,
                model_requested=adapter.model,
            )
        (rec,) = sink.records
        assert (rec.task, rec.model_served, rec.input_tokens) == (
            "embed",
            served,
            tokens,
        )


def test_the_response_feeds_record_usage() -> None:
    class _Sink:
        scope = UsageScope(source="mcp")

        def __init__(self) -> None:
            self.records: list[UsageRecord] = []

        def record(self, rec: UsageRecord) -> None:
            self.records.append(rec)

        def blocked_scope(self) -> str | None:
            return None

    usage = {"prompt_tokens": 21, "total_tokens": 21, "cost": 0.0003}
    adapter = _openai_adapter(
        _Wire(_openai_answer([[1.0, 0.0]], usage=usage)),
        provider="openrouter",
        model="openai/text-embedding-3-small",
    )
    sink = _Sink()
    with use_usage_sink(sink):
        response = adapter.embed(["text"], purpose="document")
        record_usage(
            "embed",
            response,
            provider=adapter.provider,
            model_requested=adapter.model,
        )

    (rec,) = sink.records
    assert (rec.task, rec.provider) == ("embed", "openrouter")
    assert rec.model_requested == "openai/text-embedding-3-small"
    assert rec.model_served == "served-model"
    assert rec.input_tokens == 21
    assert rec.output_tokens is None
    assert rec.provider_cost_usd == pytest.approx(0.0003)


# --- errors -----------------------------------------------------------------


def _assert_clean(exc: LlmError, provider: str) -> None:
    """The message names the provider and carries no body, URL or host."""
    text = str(exc)
    assert text.startswith(f"{provider} embeddings error: ")
    assert SECRET not in text
    assert FAKE_HOST not in text
    assert "http://" not in text and "https://" not in text
    assert exc.request_id is None


@pytest.mark.parametrize(
    ("status", "code", "error_type"),
    [
        (400, EMBED_BAD_REQUEST, LlmError),
        (413, EMBED_BAD_REQUEST, LlmError),
        (422, EMBED_BAD_REQUEST, LlmError),
        (429, EMBED_RATE_LIMITED, LlmError),
        (401, None, LlmAuthError),
        (403, None, LlmAuthError),
        (404, None, LlmError),
        (500, None, LlmError),
    ],
)
def test_a_provider_error_keeps_the_body_out_of_the_message(
    status: int, code: str | None, error_type: type[LlmError]
) -> None:
    openai_body = {"error": {"message": f"{SECRET} from http://{FAKE_HOST}/x"}}
    ollama_body = {"error": f"{SECRET} from http://{FAKE_HOST}/x"}
    cases = [
        (_openai_adapter(_Wire(lambda r: httpx.Response(status, json=openai_body)))),
        (
            _ollama_adapter(
                _Wire(lambda r: httpx.Response(status, json=ollama_body)),
                "embeddinggemma",
            )
        ),
    ]
    for adapter in cases:
        with pytest.raises(LlmError) as raised:
            adapter.embed(["text"], purpose="document", max_retries=0)
        exc = raised.value
        assert type(exc) is error_type
        assert exc.code == code
        assert f"HTTP {status}" in str(exc)
        assert not hasattr(exc, "billed")  # refused: nothing to meter
        _assert_clean(exc, adapter.provider)
        # The SDK's own error, with its text, stays reachable for a log.
        assert SECRET in str(exc.__cause__)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError])
def test_a_timeout_or_refused_connection_is_unreachable(failure) -> None:  # noqa: ANN001
    def respond(request: httpx.Request) -> httpx.Response:
        raise failure(f"{SECRET} at {request.url}", request=request)

    for adapter in _adapters(_Wire(respond)):
        with pytest.raises(LlmError) as raised:
            adapter.embed(["text"], purpose="query", timeout=3.0, max_retries=0)
        assert raised.value.code == EMBED_UNREACHABLE
        assert not hasattr(raised.value, "billed")
        assert "HTTP" not in str(raised.value)
        _assert_clean(raised.value, adapter.provider)


# --- the factory ------------------------------------------------------------


def _config(tmp_path: Path, search: dict, llm: dict | None = None) -> Config:
    return Config.from_dict({"search": search, "llm": llm or {}}, tmp_path)


def test_factory_builds_openai_with_its_key_and_default_model(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        {"mode": "semantic", "provider": "openai"},
        {"openai": {"api_key": "sk-stored", "timeout_sec": 30}},
    )
    client = make_embedding_client(config)
    assert isinstance(client, OpenAIEmbeddingAdapter)
    assert (client.provider, client.model) == ("openai", "text-embedding-3-small")
    assert client.model == DEFAULT_EMBED_MODELS["openai"]
    assert client._default_timeout == 30
    assert client._client.api_key == "sk-stored"
    assert str(client._client.base_url) == "https://api.openai.com/v1/"


def test_factory_passes_a_configured_openai_base_url(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        {"provider": "openai", "model": "local-embedder"},
        {"openai": {"api_key": "sk-stored", "base_url": "http://embed.invalid/v1"}},
    )
    client = make_embedding_client(config)
    assert client.model == "local-embedder"
    assert str(client._client.base_url) == "http://embed.invalid/v1/"  # type: ignore[attr-defined]


def test_factory_gives_openrouter_its_base_url_and_key(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        {"mode": "semantic", "provider": "openrouter"},
        {"openrouter": {"api_key": "sk-or-stored"}, "openai": {"api_key": "sk-other"}},
    )
    client = make_embedding_client(config)
    assert isinstance(client, OpenAIEmbeddingAdapter)
    assert client.provider == "openrouter"
    assert client.model == "openai/text-embedding-3-small"
    assert OPENROUTER_BASE_URL == "https://openrouter.ai/api/v1"
    assert str(client._client.base_url) == "https://openrouter.ai/api/v1/"
    assert client._client.api_key == "sk-or-stored"


def test_openrouter_reads_its_own_env_var_only(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("OPENAI_API_KEY", "sk-wrong-account")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client = make_embedding_client(_config(tmp_path, {"provider": "openrouter"}))
    with pytest.raises(LlmKeyMissing):
        client.embed(["text"], purpose="query")


def test_factory_builds_ollama_with_its_host(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        {"mode": "semantic", "provider": "ollama", "model": "nomic-embed-text"},
        {"ollama": {"host": "http://ollama.invalid:11434", "timeout_sec": 15}},
    )
    client = make_embedding_client(config)
    assert isinstance(client, OllamaEmbeddingAdapter)
    assert (client.provider, client.model) == ("ollama", "nomic-embed-text")
    assert client._host == "http://ollama.invalid:11434"
    assert client._default_timeout == 15


def test_factory_forwards_an_injected_client(tmp_path: Path) -> None:
    wire = _Wire(_ollama_answer([[1.0, 0.0]]))
    sdk = ollama.Client(transport=httpx.MockTransport(wire))
    config = _config(tmp_path, {"provider": "ollama", "model": "all-minilm"})
    client = make_embedding_client(config, client=sdk)
    client.embed(["text"], purpose="document")
    assert wire.bodies[0]["model"] == "all-minilm"


@pytest.mark.parametrize(
    "search",
    [
        {},  # no provider
        {"mode": "semantic"},
        {"provider": "anthropic"},  # loads as no provider (P6)
        {"provider": "ollama"},  # Ollama has no default model
    ],
)
def test_factory_refuses_an_unusable_search_table(tmp_path: Path, search: dict) -> None:
    with pytest.raises(LlmError) as raised:
        make_embedding_client(_config(tmp_path, search))
    assert raised.value.code == EMBED_NOT_CONFIGURED
