"""Embedding port, parallel to :class:`LlmClient` and :class:`ChatClient`.

Why a third port rather than widening one of the two: the reason
:mod:`whygraph.services.llm.chat` gives for the second one. An embedding
call has a different shape - a list of texts in, one vector per text out,
no messages, no completion - so neither ``complete()`` nor
``stream_turn()`` fits it, and Anthropic and DeepSeek offer no embeddings
API at all. The semantic search mode gets its own narrow port here and the
other two stay untouched.

Public API
----------
* :class:`EmbeddingClient` - the abstract port, one method:
  :meth:`EmbeddingClient.embed`.
* :class:`EmbeddingResponse` - the vectors (L2-normalised ``float32``
  rows) plus the served model, the input tokens and the provider's own
  cost figure, when it reports one.
* :class:`OpenAIEmbeddingAdapter` - ``openai``, ``openrouter`` and any
  OpenAI-compatible ``base_url``.
* :class:`OllamaEmbeddingAdapter` - a local or remote Ollama server
  (``POST /api/embed`` through the ``ollama`` SDK).
* :func:`embedding_prefix` - the text an adapter puts before each input,
  so a caller can hash exactly what is sent.
* :func:`make_embedding_client` - builds a client from ``[search]`` and
  the ``[llm.<provider>]`` connection values.

Notes
-----
Errors are :class:`~whygraph.services.llm.exceptions.LlmError` (and its
subclasses ``LlmAuthError`` and ``LlmKeyMissing``), like the other ports.
The base URL of a provider can be set by an admin, so an error message
here never carries a response body or a URL: only the provider tag, the
HTTP status and the name of the error class. The ``code`` attribute
(:data:`EMBED_BAD_REQUEST`, :data:`EMBED_RATE_LIMITED`,
:data:`EMBED_UNREACHABLE`, :data:`EMBED_NOT_CONFIGURED`) tells a caller
what kind of failure it was. The SDK's exception stays as ``__cause__``.

A provider can answer a call (and count its tokens) with vectors that cannot
be used: a wrong number of rows, a value that is not finite, a body that is
not the documented shape. That call was made, so it must be metered. The
:class:`LlmError` an adapter raises for such an answer carries a ``billed``
attribute: an :class:`EmbeddingResponse` with an empty matrix, the served
model and the token count. A caller passes it to
:func:`~whygraph.core.usage.record_usage` before it handles the error. An
error for a call that the provider refused or never answered has no
``billed`` attribute.
"""

from __future__ import annotations

import abc
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import numpy as np
import ollama
import openai

from whygraph.core import get_config
from whygraph.core.config import EMBED_PROVIDERS, Config

from .exceptions import LlmAuthError, LlmError, LlmKeyMissing
from .usage import openai_usage_fields

EmbedPurpose = Literal["document", "query"]
"""What a text is embedded for: a stored ``"document"`` or a search ``"query"``."""

EMBED_BAD_REQUEST = "embed_bad_request"
"""``LlmError.code``: the provider refused the input (HTTP 400, 413 or 422)."""

EMBED_RATE_LIMITED = "embed_rate_limited"
"""``LlmError.code``: the provider answered HTTP 429."""

EMBED_UNREACHABLE = "embed_unreachable"
"""``LlmError.code``: a timeout, or the provider could not be reached."""

EMBED_NOT_CONFIGURED = "embed_not_configured"
"""``LlmError.code``: ``[search]`` names no usable provider or model."""

DEFAULT_EMBED_MODELS: dict[str, str] = {
    "openai": "text-embedding-3-small",
    "openrouter": "openai/text-embedding-3-small",
}
"""The model used when ``[search].model`` is unset. Ollama has no default."""

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
"""OpenRouter's OpenAI-compatible endpoint (``POST /embeddings`` under it)."""

OLLAMA_KEEP_ALIVE = "10m"
"""How long Ollama keeps the embedding model loaded after a call."""

_NOMIC_PREFIXES: dict[str, str] = {
    "document": "search_document: ",
    "query": "search_query: ",
}
_MXBAI_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

_BAD_REQUEST_STATUSES = frozenset({400, 413, 422})
_AUTH_STATUSES = frozenset({401, 403})


@dataclass(frozen=True, slots=True, eq=False)
class EmbeddingResponse:
    """The result of one :meth:`EmbeddingClient.embed` call.

    Shaped like :class:`~whygraph.services.llm.types.CompletionResponse`
    where the two overlap (``model``, ``input_tokens``, ``cost_usd``), so
    the usage seam can read it the same way.

    Attributes
    ----------
    vectors : numpy.ndarray
        One row for each input text, in input order: shape
        ``(len(texts), dimensions)``, dtype ``float32``, every row
        L2-normalised (a dot product of two rows is their cosine
        similarity). Shape ``(0, 0)`` for an empty input list.
    model : str
        Model identifier reported by the provider, or the requested one
        when the provider does not return it.
    input_tokens : int or None
        Tokens the provider counted for the whole request; ``None`` if it
        did not report them (and for an empty input list).
    cost_usd : float or None
        The cost the provider itself reported for the call, in USD. Only
        OpenRouter can report one; ``None`` everywhere else.
    """

    vectors: np.ndarray
    model: str
    input_tokens: int | None = None
    cost_usd: float | None = None


class EmbeddingClient(abc.ABC):
    """Abstract port for an embedding client.

    Attributes
    ----------
    provider : str
        Provider tag, e.g. ``"openai"``.
    model : str
        Instance-bound embedding model identifier.
    """

    provider: str

    def __init__(self, *, model: str) -> None:
        self.model = model

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider={self.provider!r}, model={self.model!r})"
        )

    @abc.abstractmethod
    def embed(
        self,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> EmbeddingResponse:
        """Embed ``texts`` in one provider call.

        Parameters
        ----------
        texts : list[str]
            The texts to embed. An empty list makes no call.
        purpose : {"document", "query"}
            Whether the texts are stored documents or a search query.
            Some models need a different prefix for each
            (:func:`embedding_prefix`).
        timeout : float, optional
            Per-call timeout in seconds. ``None`` uses the adapter's
            bound default.
        max_retries : int, optional
            SDK-level retries for this call. ``None`` keeps the SDK
            default; ``0`` means one attempt only. The Ollama SDK never
            retries, so its adapter ignores the value.

        Returns
        -------
        EmbeddingResponse
            One L2-normalised vector for each text, in input order.

        Raises
        ------
        ValueError
            If a text is empty or only whitespace. No call is made.
        LlmError
            On any provider failure; see the module notes for ``code``.
            The message holds no response body and no URL. With a
            ``billed`` attribute when the provider answered the call but
            its vectors cannot be used (see the module notes).
        """
        raise NotImplementedError


def embedding_prefix(provider: str, model: str, purpose: EmbedPurpose) -> str:
    """Return the text an adapter puts before each input.

    The adapters send ``embedding_prefix(...) + text``. A caller that
    hashes what it embeds calls this function, so the hash covers the
    same text.

    Parameters
    ----------
    provider : str
        The adapter's provider tag. Only ``"ollama"`` adds a prefix.
    model : str
        The embedding model. An Ollama tag (``:latest``) and a namespace
        (``library/``) are ignored.
    purpose : {"document", "query"}
        What the text is embedded for.

    Returns
    -------
    str
        ``"search_document: "`` / ``"search_query: "`` for
        ``nomic-embed-text``; the query instruction for
        ``mxbai-embed-large`` on a query; ``""`` otherwise.
    """
    if provider != "ollama":
        return ""
    name = model.strip().lower().rsplit("/", 1)[-1].split(":", 1)[0]
    if name.startswith("nomic-embed-text"):
        return _NOMIC_PREFIXES[purpose]
    if name.startswith("mxbai-embed-large") and purpose == "query":
        return _MXBAI_QUERY_PREFIX
    return ""


def _check_texts(texts: list[str]) -> None:
    """Refuse an empty or whitespace-only text before any call."""
    for index, text in enumerate(texts):
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"cannot embed an empty text (index {index})")


def _empty(model: str) -> EmbeddingResponse:
    """The answer to an empty input list: no vectors, no call."""
    return EmbeddingResponse(vectors=np.zeros((0, 0), dtype=np.float32), model=model)


def _provider_error(provider: str, exc: BaseException) -> LlmError:
    """Turn an SDK error into an :class:`LlmError` with no provider text.

    The message is built from the provider tag, the HTTP status and the
    class name only: the body of an error answer never enters it.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int) or status < 100:
        status = None
    name = type(exc).__name__
    if status is None:
        message = f"{provider} embeddings error: {name}"
    else:
        message = f"{provider} embeddings error: HTTP {status} ({name})"
    if status in _AUTH_STATUSES:
        return LlmAuthError(message)
    if status in _BAD_REQUEST_STATUSES:
        return LlmError(message, code=EMBED_BAD_REQUEST)
    if status == 429:
        return LlmError(message, code=EMBED_RATE_LIMITED)
    if status is None and isinstance(
        exc,
        (
            openai.APIConnectionError,  # APITimeoutError is a subclass
            httpx.TransportError,
            ConnectionError,
        ),
    ):
        return LlmError(message, code=EMBED_UNREACHABLE)
    return LlmError(message)


def _normalised(provider: str, rows: Any, expected: int) -> np.ndarray:
    """Build the L2-normalised ``float32`` matrix from a provider's rows."""
    malformed = LlmError(f"{provider} embeddings error: malformed response")
    try:
        matrix = np.asarray(rows, dtype=np.float32)
    except (TypeError, ValueError) as exc:
        raise malformed from exc
    if matrix.ndim != 2 or matrix.shape[0] != expected or matrix.shape[1] == 0:
        raise malformed
    if not np.isfinite(matrix).all():
        raise malformed
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0.0] = 1.0  # a zero vector stays zero instead of NaN
    return (matrix / norms).astype(np.float32, copy=False)


def _answered(
    error: LlmError,
    model: str,
    *,
    input_tokens: int | None = None,
    cost_usd: float | None = None,
) -> LlmError:
    """Mark ``error`` as the failure of a call that the provider answered.

    Sets ``error.billed`` to an :class:`EmbeddingResponse` with no vectors,
    so the caller can still record the call (see the module notes).
    """
    error.billed = EmbeddingResponse(  # type: ignore[attr-defined]
        vectors=np.zeros((0, 0), dtype=np.float32),
        model=model,
        input_tokens=input_tokens,
        cost_usd=cost_usd,
    )
    return error


def _get(obj: Any, name: str) -> Any:
    """Read ``name`` from an SDK model or a plain dict."""
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _token_count(value: Any) -> int | None:
    """``value`` when it is a non-negative int (never a bool), else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _index(value: Any) -> int:
    """A row's ``index`` as a sort key; ``0`` when it has none."""
    return _token_count(value) or 0


class OpenAIEmbeddingAdapter(EmbeddingClient):
    """Embeddings over the ``openai`` SDK (``POST /embeddings``).

    Serves ``openai``, ``openrouter`` and any OpenAI-compatible endpoint:
    the three differ only in the base URL and the key.

    Parameters
    ----------
    model : str
        Embedding model identifier (e.g. ``"text-embedding-3-small"``,
        or ``"openai/text-embedding-3-small"`` on OpenRouter).
    provider : str, optional
        Provider tag, used for attribution and in error messages.
    api_key : str, optional
        Explicit key. ``None`` (default) falls back to ``env_var``.
    base_url : str, optional
        API endpoint. ``None`` (default) keeps the SDK's own.
    env_var : str, optional
        The environment variable read when ``api_key`` is unset.
    timeout_sec : float, optional
        Default per-request timeout.
    client : openai.OpenAI, optional
        Inject a preconfigured SDK client (useful for tests).
    """

    def __init__(
        self,
        *,
        model: str,
        provider: str = "openai",
        api_key: str | None = None,
        base_url: str | None = None,
        env_var: str = "OPENAI_API_KEY",
        timeout_sec: float = 60,
        client: openai.OpenAI | None = None,
    ) -> None:
        super().__init__(model=model)
        self.provider = provider
        self._injected_client = client
        self._api_key = api_key
        self._base_url = base_url
        self._env_var = env_var
        self._default_timeout = timeout_sec
        self.__sdk_client: openai.OpenAI | None = None

    @property
    def _client(self) -> openai.OpenAI:
        if self._injected_client is not None:
            return self._injected_client
        if self.__sdk_client is None:
            key = self._api_key or os.environ.get(self._env_var)
            # The SDK validates credentials when it is built, so it is
            # built on first use and a missing key names the provider.
            if not key:
                raise LlmKeyMissing(f"{self.provider} is not configured: no API key")
            self.__sdk_client = openai.OpenAI(api_key=key, base_url=self._base_url)
        return self.__sdk_client

    def embed(
        self,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> EmbeddingResponse:
        if not texts:
            return _empty(self.model)
        _check_texts(texts)
        prefix = embedding_prefix(self.provider, self.model, purpose)

        client = self._client
        if max_retries is not None:
            client = client.with_options(max_retries=max_retries)
        try:
            result = client.embeddings.create(
                model=self.model,
                input=[prefix + text for text in texts],
                # Asked for by name: the SDK's own default is base64, which
                # not every OpenAI-compatible endpoint serves.
                encoding_format="float",
                timeout=timeout if timeout is not None else self._default_timeout,
            )
        except openai.OpenAIError as exc:
            raise _provider_error(self.provider, exc) from exc

        usage = openai_usage_fields(_get(result, "usage"), provider=self.provider)
        served = _get(result, "model") or self.model
        try:
            data = _get(result, "data")
            if not isinstance(data, list):
                raise LlmError(f"{self.provider} embeddings error: malformed response")
            # The answer names each row's input by `index`; put the rows back
            # in input order (rows without one keep the order they came in).
            data = sorted(data, key=lambda row: _index(_get(row, "index")))
            vectors = _normalised(
                self.provider, [_get(row, "embedding") for row in data], len(texts)
            )
        except LlmError as exc:
            # The provider answered and counted the tokens: the call is metered.
            raise _answered(
                exc,
                served,
                input_tokens=usage["input_tokens"],
                cost_usd=usage["cost_usd"],
            )
        return EmbeddingResponse(
            vectors=vectors,
            model=served,
            input_tokens=usage["input_tokens"],
            cost_usd=usage["cost_usd"],
        )


class OllamaEmbeddingAdapter(EmbeddingClient):
    """Embeddings from a local or remote Ollama server (``POST /api/embed``).

    Parameters
    ----------
    model : str
        Ollama embedding model tag (e.g. ``"nomic-embed-text"``).
    host : str, optional
        The Ollama server URL. ``None`` (default) uses
        :attr:`DEFAULT_HOST`.
    timeout_sec : float, optional
        Default per-request timeout. Defaults to ``120``: the first call
        may load the model.
    client : ollama.Client, optional
        Inject a preconfigured SDK client (useful for tests). It is used
        for every call, so a per-call ``timeout`` does not apply to it.

    Notes
    -----
    The ``ollama`` SDK takes its timeout when the client is built, not for
    each request. The adapter therefore keeps one SDK client for each
    timeout value it was asked for (callers use a few fixed values). The
    SDK never retries, so ``max_retries`` is accepted and ignored.
    """

    provider = "ollama"
    DEFAULT_HOST = "http://localhost:11434"

    def __init__(
        self,
        *,
        model: str,
        host: str | None = None,
        timeout_sec: float = 120,
        client: ollama.Client | None = None,
    ) -> None:
        super().__init__(model=model)
        self._injected_client = client
        self._host = host or self.DEFAULT_HOST
        self._default_timeout = timeout_sec
        self._clients: dict[float, ollama.Client] = {}

    def _client_for(self, timeout: float) -> ollama.Client:
        """The SDK client whose request timeout is ``timeout`` seconds."""
        if self._injected_client is not None:
            return self._injected_client
        client = self._clients.get(timeout)
        if client is None:
            client = ollama.Client(host=self._host, timeout=timeout)
            self._clients[timeout] = client
        return client

    def embed(
        self,
        texts: list[str],
        *,
        purpose: EmbedPurpose,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> EmbeddingResponse:
        if not texts:
            return _empty(self.model)
        _check_texts(texts)
        prefix = embedding_prefix(self.provider, self.model, purpose)

        # Named `_client` on purpose: `tests/test_usage_inventory.py` knows
        # the raw Ollama calls by that name (`_client.chat`, `_client.embed`).
        _client = self._client_for(
            timeout if timeout is not None else self._default_timeout
        )
        try:
            result = _client.embed(
                model=self.model,
                input=[prefix + text for text in texts],
                keep_alive=OLLAMA_KEEP_ALIVE,
            )
        except (
            ollama.ResponseError,
            ollama.RequestError,
            httpx.TransportError,
            ConnectionError,  # the SDK's own, raised for a refused connection
        ) as exc:
            raise _provider_error(self.provider, exc) from exc
        except ValueError as exc:
            # The SDK could not read the answer: a body that is not JSON, or
            # not the documented shape (a pydantic `ValidationError`). The
            # server answered, so the call is metered, with no token count.
            raise _answered(
                LlmError(f"{self.provider} embeddings error: malformed response"),
                self.model,
            ) from exc

        served = _get(result, "model") or self.model
        tokens = _token_count(_get(result, "prompt_eval_count"))
        try:
            vectors = _normalised(self.provider, _get(result, "embeddings"), len(texts))
        except LlmError as exc:
            raise _answered(exc, served, input_tokens=tokens)
        return EmbeddingResponse(vectors=vectors, model=served, input_tokens=tokens)


def make_embedding_client(config: Config | None = None, **overrides) -> EmbeddingClient:
    """Construct the :class:`EmbeddingClient` that ``[search]`` names.

    The provider and model come from ``config.search``; the key, the
    ``base_url`` and the Ollama ``host`` come from the matching
    ``[llm.<provider>]`` section. ``[search].mode`` is not read: whether
    to embed at all is the caller's decision.

    Parameters
    ----------
    config : Config, optional
        The configuration to read. ``None`` (default) pulls the bound
        project's config via :func:`whygraph.core.get_config`.
    **overrides
        Forwarded to the adapter constructor, notably ``client=`` to
        inject a stub SDK in tests.

    Returns
    -------
    EmbeddingClient
        An :class:`OpenAIEmbeddingAdapter` for ``openai`` and
        ``openrouter`` (OpenRouter's base URL and key for the latter), an
        :class:`OllamaEmbeddingAdapter` for ``ollama``. Its ``provider``
        and ``model`` are the resolved pair.

    Raises
    ------
    LlmError
        With ``code`` :data:`EMBED_NOT_CONFIGURED` when ``[search]`` has
        no provider, a provider outside
        :data:`~whygraph.core.config.EMBED_PROVIDERS`, or no model for a
        provider without a default (Ollama). A missing API key is not
        checked here: the adapter raises ``LlmKeyMissing`` on first use.
    """
    cfg = config if config is not None else get_config()
    provider = cfg.search.provider
    if provider not in EMBED_PROVIDERS:
        raise LlmError(
            f"{provider!r} is not an embedding provider; available: {EMBED_PROVIDERS}",
            code=EMBED_NOT_CONFIGURED,
        )
    model = cfg.search.model or DEFAULT_EMBED_MODELS.get(provider)
    if not model:
        raise LlmError(
            f"no embedding model is set for {provider}",
            code=EMBED_NOT_CONFIGURED,
        )
    section = getattr(cfg.llm, provider)

    if provider == "ollama":
        return OllamaEmbeddingAdapter(
            model=model,
            host=section.host,
            timeout_sec=section.timeout_sec,
            **overrides,
        )
    base_url = getattr(section, "base_url", None)
    if provider == "openrouter":
        return OpenAIEmbeddingAdapter(
            provider=provider,
            model=model,
            api_key=section.api_key,
            base_url=base_url or OPENROUTER_BASE_URL,
            env_var="OPENROUTER_API_KEY",
            timeout_sec=section.timeout_sec,
            **overrides,
        )
    return OpenAIEmbeddingAdapter(
        provider=provider,
        model=model,
        api_key=section.api_key,
        base_url=base_url,
        env_var="OPENAI_API_KEY",
        timeout_sec=section.timeout_sec,
        **overrides,
    )


__all__ = [
    "DEFAULT_EMBED_MODELS",
    "EMBED_BAD_REQUEST",
    "EMBED_NOT_CONFIGURED",
    "EMBED_RATE_LIMITED",
    "EMBED_UNREACHABLE",
    "OLLAMA_KEEP_ALIVE",
    "OPENROUTER_BASE_URL",
    "EmbedPurpose",
    "EmbeddingClient",
    "EmbeddingResponse",
    "OllamaEmbeddingAdapter",
    "OpenAIEmbeddingAdapter",
    "embedding_prefix",
    "make_embedding_client",
]
