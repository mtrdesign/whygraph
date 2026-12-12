"""Commit vectors for the semantic search mode: the text, the sync, the reads.

A commit's vector is built from one text (:func:`embed_text`): its subject,
the titles of its pull requests, its description and its message. A sync
embeds the default-branch commits that have no vector in the current
**space**, or whose text changed since, and stores the result in
``commit_embedding``. The keyword index finds a commit that has no vector
yet, so a half-built index is never wrong, only less complete.

The space
---------
A vector of one model cannot be compared with a vector of another. Every
row therefore names its space (:func:`space_key`): the provider, its
address and the model. A change of any of the three starts a new space.
Rows of an old space stay until a sync of the new space ends
(:func:`finish_sync`), and a switch to keyword mode deletes nothing, so a
switch back reuses the stored vectors.

Public API
----------
* :func:`space_key` - the space that ``[search]`` and ``[llm.<provider>]``
  name.
* :func:`embed_text`, :func:`linked_pr_titles` - the text of one commit,
  and the pull-request index that makes it cheap for many commits.
* :func:`sync_batch`, :class:`BatchResult` - one batch of a sync. The
  portal drives it, with its own guard for each batch.
* :func:`sync_embeddings`, :class:`SyncResult` - a whole sync, for a
  caller that holds one project context.
* :func:`requeue_rejected` - makes the next sync try the refused rows once.
* :func:`finish_sync` - deletes the rows of the other spaces.
* :func:`coverage`, :func:`load_vectors` - what the search reads.

Notes
-----
Every provider call is recorded with
:func:`~whygraph.core.usage.record_usage` (task ``embed``) right after it
returns. No write transaction is open during a provider call: a batch
reads its rows, closes the session, calls the provider and then writes in
one short transaction.

An error is reported as one of the fixed codes of :data:`ERROR_CODES`,
never as exception text: the address of a provider can be set by an
admin, so its answer must not reach a log, a route or a model.

A failed call is either the fault of one text or of the whole request (an
unknown model, a provider that is down). :func:`sync_batch` tells the two
apart with a probe, so a request-level failure never marks commits as
``rejected`` and one bad text never stops the sync; its notes give the
rule.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
from sqlalchemy import func
from sqlmodel import Session, col, delete, select, update

from whygraph.core import get_config
from whygraph.core.config import Config
from whygraph.core.usage import record_usage, usage_blocked
from whygraph.db import get_session
from whygraph.db.models import Commit, CommitEmbedding, PullRequest
from whygraph.mcp.evidence import _json_list, _linked_prs
from whygraph.services.llm import LlmAuthError, LlmError, LlmKeyMissing
from whygraph.services.llm.embedding import (
    EMBED_BAD_REQUEST,
    EMBED_NOT_CONFIGURED,
    EMBED_RATE_LIMITED,
    EMBED_UNREACHABLE,
    EmbeddingClient,
    embedding_prefix,
    make_embedding_client,
)

_log = logging.getLogger(__name__)

SEMANTIC = "semantic"
"""The ``[search].mode`` in which commits are embedded."""

MAX_PR_LINES = 3
"""How many pull-request titles a commit's text names."""

BODY_MAX_CHARS = 1_500
"""Where the commit message's body is cut, in characters."""

TEXT_MAX_BYTES = 8_000
"""Where the whole text is cut, in UTF-8 bytes.

A byte-level BPE token covers at least one byte, so a text of this size
stays under the 8,192 input tokens that OpenAI's embedding models accept.
"""

BATCH_MAX_TEXTS = 64
"""How many commits one batch holds."""

BATCH_MAX_BYTES = 200_000
"""How many UTF-8 bytes of text one batch sends."""

EMBED_TIMEOUT_SEC = 30.0
"""The timeout of one provider call of a sync."""

EMBED_SUBJECT = "search-index"
"""The usage ledger's ``subject`` for a sync's calls (task ``embed``)."""

STATUS_OK = "ok"
STATUS_REJECTED = "rejected"

STOP_NOT_SEMANTIC = "not_semantic"
"""``BatchResult.stop``: ``[search].mode`` is not ``semantic``."""

STOP_SPACE_CHANGED = "space_changed"
"""``BatchResult.stop``: the space differs from the one the sync began in."""

ERROR_NO_KEY = "no_key"
ERROR_REJECTED = "rejected"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_BAD_REQUEST = "bad_request"
ERROR_INPUT_REJECTED = "input_rejected"
ERROR_UNREACHABLE = "unreachable"
ERROR_BUDGET = "budget"
ERROR_UNEXPECTED = "unexpected"

ERROR_CODES: tuple[str, ...] = (
    ERROR_NO_KEY,
    ERROR_REJECTED,
    ERROR_RATE_LIMITED,
    ERROR_BAD_REQUEST,
    ERROR_INPUT_REJECTED,
    ERROR_UNREACHABLE,
    ERROR_BUDGET,
    ERROR_UNEXPECTED,
)
"""Every value ``BatchResult.error`` and ``SyncResult.error`` can hold.

``no_key``: no provider, model or key is configured. ``rejected``: the
provider refused the key. ``rate_limited``: HTTP 429 after the SDK's own
retries. ``bad_request``: the provider refused the request itself (HTTP
400, 413 or 422 for every text, for example an unknown model); no row is
written. ``input_rejected``: the provider refused or failed on one text,
which is now a ``rejected`` row; the sync goes on. ``unreachable``: a
timeout or no connection. ``budget``: an exhausted hard-stopped budget.
``unexpected``: anything else, when it is not the fault of one text.
"""

_REQUEST_LEVEL: frozenset[str] = frozenset({ERROR_BAD_REQUEST, ERROR_UNEXPECTED})
"""The failure codes that one text or the whole request can cause.

:func:`sync_batch` probes after one of these. Every other code (no key, a
refused key, a rate limit, no connection) ends the batch at once.
"""

_REQUEUED_HASH = ""
"""The ``text_hash`` of a rejected row that the next sync must try again."""

_IN_CHUNK = 500
"""SHAs per query in :func:`load_vectors`."""


@dataclass(frozen=True, slots=True)
class BatchResult:
    """What one :func:`sync_batch` call did.

    Attributes
    ----------
    space : str or None
        The space key of the batch; ``None`` when the configuration names
        no usable provider and model.
    embedded : int
        Rows written with a vector.
    rejected : int
        Rows written as ``rejected``: an empty text, or a text the
        provider refused or failed on.
    remaining : bool
        ``True`` when another batch may find work. ``False`` only after a
        pass over every default-branch commit found nothing more.
    stop : str or None
        Why the sync must end now: :data:`STOP_NOT_SEMANTIC`,
        :data:`STOP_SPACE_CHANGED`, or one of :data:`ERROR_CODES` except
        ``input_rejected``. ``None`` when the caller may go on. With
        ``bad_request``, and with ``unexpected`` for a failure of the
        whole request, the batch wrote no row.
    error : str or None
        One of :data:`ERROR_CODES`, or ``None``. ``input_rejected`` is the
        only one that comes with ``stop`` ``None``.
    """

    space: str | None
    embedded: int = 0
    rejected: int = 0
    remaining: bool = False
    stop: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What one :func:`sync_embeddings` call did.

    Attributes
    ----------
    space : str or None
        The space key of the sync; ``None`` when no batch resolved one.
    embedded, rejected : int
        The sums over the batches.
    batches : int
        How many :func:`sync_batch` calls ran.
    deleted : int
        Rows of other spaces that :func:`finish_sync` deleted; ``0`` for a
        sync that was stopped.
    stop : str or None
        The ``stop`` of the last batch; ``None`` for a complete sync.
    error : str or None
        The last error code of the batches, or ``None``.
    """

    space: str | None
    embedded: int = 0
    rejected: int = 0
    batches: int = 0
    deleted: int = 0
    stop: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _Item:
    """One commit of a batch: its text, and the hash of what the adapter sends."""

    sha: str
    text: str  # without the prefix: the adapter adds it
    text_hash: str  # over the space key, the prefix and the text
    size: int  # UTF-8 bytes of the prefix plus the text


@dataclass(slots=True)
class _Picked:
    """The commits one batch takes, within the two caps."""

    send: list[_Item] = field(default_factory=list)
    empty: list[_Item] = field(default_factory=list)
    size: int = 0

    def add(self, item: _Item) -> bool:
        """Take ``item``; ``False`` when the batch is full and it stays out."""
        if len(self.send) + len(self.empty) >= BATCH_MAX_TEXTS:
            return False
        if not item.text:
            self.empty.append(item)
            return True
        if self.send and self.size + item.size > BATCH_MAX_BYTES:
            return False
        self.send.append(item)
        self.size += item.size
        return True


def _space_of(config: Config, client: EmbeddingClient) -> str:
    """The space key of ``client`` as ``config`` reaches it."""
    section = getattr(config.llm, client.provider, None)
    address = (
        getattr(section, "base_url", None)
        or getattr(section, "host", None)
        or "default"
    )
    return f"{client.provider}|{address}|{client.model}"


def space_key(config: Config | None = None) -> str:
    """Return the key of the vector space that the configuration names.

    The key is ``<provider>|<base_url or host or 'default'>|<model>``. The
    provider and the model are the resolved pair of
    :func:`~whygraph.services.llm.embedding.make_embedding_client`, so an
    unset ``[search].model`` gives the provider's default model. The
    address is ``[llm.<provider>].base_url``, or the Ollama ``host``, or
    ``default`` when neither is set. ``[search].mode`` is not read.

    Parameters
    ----------
    config : Config, optional
        The configuration to read. ``None`` (default) takes the bound
        project's config via :func:`whygraph.core.get_config`.

    Returns
    -------
    str
        The space key, as ``commit_embedding.model`` stores it.

    Raises
    ------
    whygraph.services.llm.LlmError
        With ``code`` ``embed_not_configured`` when ``[search]`` names no
        usable provider or model.
    """
    cfg = config if config is not None else get_config()
    return _space_of(cfg, make_embedding_client(cfg))


def _cut_bytes(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` UTF-8 bytes, never inside a character."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def _compose(
    subject: str | None,
    body: str | None,
    description: str | None,
    description_model: str | None,
    prs: Sequence[tuple[int, str]],
) -> str:
    """Build a commit's text from its parts, in the order of :func:`embed_text`."""
    parts = [(subject or "").strip()]
    parts.extend(
        f"PR #{number}: {(title or '').strip()}".strip()
        for number, title in prs[:MAX_PR_LINES]
    )
    # A description with no model is the stub of a bulk commit: it names a
    # file count, not a change.
    if description and description_model is not None:
        parts.append(description.strip())
    parts.append((body or "").strip()[:BODY_MAX_CHARS].rstrip())
    text = "\n".join(part for part in parts if part)
    return _cut_bytes(text, TEXT_MAX_BYTES).strip()


def linked_pr_titles(session: Session) -> dict[str, list[tuple[int, str]]]:
    """Return the pull requests of every commit, in one pass over the table.

    The batched form of the lookup :func:`embed_text` makes for one
    commit, with the same three sources: a pull request contains a commit
    when the commit is its merge commit, its head commit, or an entry of
    its ``commit_titles``.

    Parameters
    ----------
    session : Session
        A session on the project database.

    Returns
    -------
    dict[str, list[tuple[int, str]]]
        For each SHA that a pull request contains, the ``(number, title)``
        pairs of those pull requests, by number. Other SHAs are absent.
    """
    rows = session.exec(
        select(
            PullRequest.number,
            PullRequest.title,
            PullRequest.merge_commit_sha,
            PullRequest.head_sha,
            PullRequest.commit_titles,
        ).order_by(col(PullRequest.number))
    ).all()
    linked: dict[str, list[tuple[int, str]]] = {}
    for number, title, merge_sha, head_sha, commit_titles in rows:
        shas = {merge_sha, head_sha}
        shas.update(
            entry.get("oid")
            for entry in _json_list(commit_titles)
            if isinstance(entry, dict)
        )
        for sha in shas:
            if sha and isinstance(sha, str):
                linked.setdefault(sha, []).append((number, title))
    return linked


def embed_text(
    session: Session,
    commit: Commit,
    *,
    linked: Mapping[str, Sequence[tuple[int, str]]] | None = None,
) -> str:
    """Return the text that is embedded for ``commit``.

    The parts, in order, one for each line group:

    1. the subject;
    2. ``PR #<n>: <title>`` for each linked pull request, lowest number
       first, at most :data:`MAX_PR_LINES`;
    3. the description, left out when it is the stub of a bulk commit
       (``llm_description_model`` is ``NULL``);
    4. the body, cut at :data:`BODY_MAX_CHARS` characters.

    The whole text is cut at :data:`TEXT_MAX_BYTES` UTF-8 bytes on a
    character boundary. A newly linked pull request or a new description
    changes the text, so the next sync embeds the commit again.

    Parameters
    ----------
    session : Session
        A session on the project database, for the pull-request lookup.
    commit : Commit
        The commit row.
    linked : Mapping[str, Sequence[tuple[int, str]]], optional
        The result of :func:`linked_pr_titles`. A caller that needs the
        text of many commits passes it, and no query runs for each commit.

    Returns
    -------
    str
        The text, without the provider's prefix. It can be empty: such a
        commit is never sent to a provider.
    """
    if linked is None:
        prs = [(pr.number, pr.title) for pr in _linked_prs(session, commit.sha)]
    else:
        prs = list(linked.get(commit.sha, ()))
    return _compose(
        commit.subject,
        commit.body,
        commit.llm_description,
        commit.llm_description_model,
        prs,
    )


def _text_hash(space: str, text: str) -> str:
    """SHA-256 of the space key plus the text that is sent (prefix included)."""
    return hashlib.sha256(f"{space}\n{text}".encode("utf-8")).hexdigest()


_COMMIT_COLUMNS = (
    Commit.sha,
    Commit.subject,
    Commit.body,
    Commit.llm_description,
    Commit.llm_description_model,
)


def _pick(session: Session, space: str, prefix: str) -> tuple[_Picked, bool]:
    """Choose the commits of one batch; the flag says that more may wait.

    First the default-branch commits with no row in ``space``. Only when
    they leave room, every commit that has a row: its current text is
    hashed and compared with the stored hash.
    """
    linked = linked_pr_titles(session)
    picked = _Picked()

    def item(sha, subject, body, description, description_model) -> _Item:  # noqa: ANN001
        text = _compose(
            subject, body, description, description_model, linked.get(sha, ())
        )
        sent = prefix + text
        return _Item(
            sha=sha,
            text=text,
            text_hash=_text_hash(space, sent),
            size=len(sent.encode("utf-8")),
        )

    in_space = (col(CommitEmbedding.sha) == col(Commit.sha)) & (
        col(CommitEmbedding.model) == space
    )
    newest_first = (col(Commit.committed_at).desc(), col(Commit.sha))
    missing = session.exec(
        select(*_COMMIT_COLUMNS)
        .outerjoin(CommitEmbedding, in_space)
        .where(col(Commit.on_default_branch) == 1, col(CommitEmbedding.sha).is_(None))
        .order_by(*newest_first)
        .limit(BATCH_MAX_TEXTS + 1)
    ).all()
    for row in missing:
        if not picked.add(item(*row)):
            return picked, True

    stored = session.exec(
        select(*_COMMIT_COLUMNS, CommitEmbedding.text_hash)
        .join(CommitEmbedding, in_space)
        .where(col(Commit.on_default_branch) == 1)
        .order_by(*newest_first)
    )
    for *row, stored_hash in stored:
        candidate = item(*row)
        if candidate.text_hash == stored_hash:
            continue
        if not picked.add(candidate):
            return picked, True
    return picked, False


def _error_code(exc: BaseException) -> str:
    """The fixed code of a provider failure; never its text."""
    if isinstance(exc, LlmKeyMissing):
        return ERROR_NO_KEY
    if isinstance(exc, LlmAuthError):
        return ERROR_REJECTED
    code = getattr(exc, "code", None)
    if code == EMBED_NOT_CONFIGURED:
        return ERROR_NO_KEY
    if code == EMBED_BAD_REQUEST:
        return ERROR_BAD_REQUEST
    if code == EMBED_RATE_LIMITED:
        return ERROR_RATE_LIMITED
    if code == EMBED_UNREACHABLE:
        return ERROR_UNREACHABLE
    return ERROR_UNEXPECTED


def sync_batch(*, expected_space: str | None = None) -> BatchResult:
    """Embed one batch of commits of the bound project, then return.

    The batch takes default-branch commits with no row in the current
    space, then commits whose text changed since their row was written
    (a ``rejected`` row too, once its text changed or after
    :func:`requeue_rejected`). It holds at most :data:`BATCH_MAX_TEXTS`
    commits and :data:`BATCH_MAX_BYTES` bytes. A commit with an empty text
    gets a ``rejected`` row without a call.

    A call can fail because of one text or because of the whole request.
    After a refusal (HTTP 400, 413 or 422) or a failure with no known
    cause (a server error, an answer that cannot be used), the batch sends
    its shortest text alone, as a probe:

    * the probe fails the same way: the request itself is at fault (an
      unknown model, a provider that is down). The batch writes no row
      and answers ``stop`` ``bad_request`` or ``unexpected``;
    * the probe passes: the rest is split in halves, down to single
      texts. A single text that still fails becomes a ``rejected`` row
      and the others are embedded.

    A batch of one text has no probe: a refusal (HTTP 400) is a
    ``rejected`` row when the space already holds a vector; any other
    failure, and a refusal in a space with no vector, is a stop with no
    row, so a server error that passes is tried again by the next sync. A missing or refused key, a rate limit and a provider that
    cannot be reached end the batch at once: the rows that were embedded
    before are written.

    Parameters
    ----------
    expected_space : str, optional
        The space key of the sync this batch belongs to (the ``space`` of
        its first batch). When the configuration now names another space,
        the batch does nothing and answers ``stop`` ``space_changed``.

    Returns
    -------
    BatchResult
        What was written, whether more may wait, and why to stop.

    Notes
    -----
    The configuration is read again on every call. The batch does nothing
    when the mode is not ``semantic`` (``not_semantic``), when no client
    can be built (``no_key``), when the space changed (``space_changed``)
    or when a hard-stopped budget is exhausted (``budget``). A missing API
    key is found by the first call and answers ``no_key``.

    Each provider call uses a timeout of :data:`EMBED_TIMEOUT_SEC` and the
    SDK's own retries, and is recorded right after it returns. A call that
    the provider answered with vectors that cannot be used is recorded
    too (the error's ``billed`` attribute,
    :mod:`whygraph.services.llm.embedding`). The rows are written in one
    transaction after the last call.
    """
    config = get_config()
    if config.search.mode != SEMANTIC:
        return BatchResult(space=None, stop=STOP_NOT_SEMANTIC)
    try:
        client = make_embedding_client(config)
    except LlmError as exc:
        code = _error_code(exc)
        return BatchResult(space=None, stop=code, error=code)
    space = _space_of(config, client)
    if expected_space is not None and space != expected_space:
        return BatchResult(space=space, stop=STOP_SPACE_CHANGED)
    if usage_blocked() is not None:
        return BatchResult(
            space=space, remaining=True, stop=ERROR_BUDGET, error=ERROR_BUDGET
        )

    # The adapter puts this prefix before each text. The hash covers it, so a
    # change of the prefix rule embeds the commit again.
    prefix = embedding_prefix(client.provider, client.model, "document")
    with get_session() as session:
        picked, more = _pick(session, space, prefix)
    if not picked.send and not picked.empty:
        return BatchResult(space=space)

    embedded: list[tuple[_Item, np.ndarray]] = []
    refused: list[_Item] = []
    error: str | None = None
    # True once a call of this batch passed: a later failure is one text's.
    proven = False
    # The rest of a failed chunk while its shortest text is out as a probe.
    held: list[_Item] | None = None
    chunks: deque[list[_Item]] = deque([picked.send] if picked.send else [])
    while chunks:
        chunk = chunks.popleft()
        started = time.monotonic()
        code: str | None = None
        failure = ""  # what failed, for the log: never the provider's text
        try:
            response = client.embed(
                [entry.text for entry in chunk],
                purpose="document",
                timeout=EMBED_TIMEOUT_SEC,
                max_retries=None,
            )
        except Exception as exc:  # noqa: BLE001 -- reported as a fixed code
            code, failure = _error_code(exc), type(exc).__name__
            # An answer whose vectors cannot be used was still answered:
            # the error carries what the meter needs (`billed`).
            response = getattr(exc, "billed", None)
        if response is not None:
            record_usage(
                "embed",
                response,
                provider=client.provider,
                model_requested=client.model,
                subject=EMBED_SUBJECT,
                started=started,
            )
        if code is None:
            vectors = np.asarray(response.vectors, dtype="<f4")
            if (
                vectors.ndim != 2
                or vectors.shape[0] != len(chunk)
                or not vectors.shape[1]
            ):
                code, failure = ERROR_UNEXPECTED, "answer shape"
        if code in _REQUEST_LEVEL:
            if len(chunk) > 1 and not proven:
                # Is it one text, or the request? Ask with the shortest.
                probe = min(chunk, key=lambda entry: entry.size)
                held = [entry for entry in chunk if entry is not probe]
                chunks.appendleft([probe])
                continue
            if len(chunk) > 1:
                half = len(chunk) // 2
                chunks.appendleft(chunk[half:])
                chunks.appendleft(chunk[:half])
                continue
            if proven or (
                held is None and code == ERROR_BAD_REQUEST and _has_vector(space)
            ):
                refused.append(chunk[0])
                continue
            # The probe failed too, or this is the only text of the batch and
            # nothing proves it is at fault (a space with no vector, or a
            # server error that may pass at the next sync): the request is at
            # fault. No row is written.
            _log.warning(
                "embedding sync stopped: provider=%s code=%s (%s; no row written)",
                client.provider,
                code,
                failure,
            )
            return BatchResult(space=space, remaining=True, stop=code, error=code)
        if code is not None:
            error = code
            _log.warning(
                "embedding sync stopped: provider=%s code=%s (%s)",
                client.provider,
                error,
                failure,
            )
            break
        proven = True
        embedded.extend(zip(chunk, vectors))
        if held is not None:
            # The probe passed: one of the other texts is at fault.
            rest, held = held, None
            half = len(rest) // 2
            chunks.appendleft(rest[half:])
            if half:
                chunks.appendleft(rest[:half])

    now = datetime.now(timezone.utc).isoformat()
    rejected = [*picked.empty, *refused]
    with get_session() as session:
        for entry, vector in embedded:
            session.merge(
                CommitEmbedding(
                    sha=entry.sha,
                    model=space,
                    dims=int(vector.shape[0]),
                    text_hash=entry.text_hash,
                    vector=vector.tobytes(),
                    status=STATUS_OK,
                    embedded_at=now,
                )
            )
        for entry in rejected:
            session.merge(
                CommitEmbedding(
                    sha=entry.sha,
                    model=space,
                    dims=0,
                    text_hash=entry.text_hash,
                    vector=None,
                    status=STATUS_REJECTED,
                    embedded_at=now,
                )
            )

    if error is not None:
        return BatchResult(
            space=space,
            embedded=len(embedded),
            rejected=len(rejected),
            remaining=True,
            stop=error,
            error=error,
        )
    return BatchResult(
        space=space,
        embedded=len(embedded),
        rejected=len(rejected),
        remaining=more,
        error=ERROR_INPUT_REJECTED if refused else None,
    )


def _has_vector(space: str) -> bool:
    """Whether ``space`` holds at least one ``ok`` row."""
    with get_session() as session:
        found = session.exec(
            select(CommitEmbedding.sha)
            .where(
                col(CommitEmbedding.model) == space,
                col(CommitEmbedding.status) == STATUS_OK,
            )
            .limit(1)
        ).first()
    return found is not None


def requeue_rejected(space: str) -> int:
    """Make the next sync try the ``rejected`` rows of ``space`` once more.

    A sync skips a ``rejected`` row until its text changes. This function
    clears the stored hash of those rows, so the next sync sees each as
    changed and tries it once; a row that is refused again gets its hash
    back and is skipped again. The rows stay ``rejected`` until then, so
    :func:`coverage` still counts them as failed.

    Parameters
    ----------
    space : str
        The space key whose rows are marked.

    Returns
    -------
    int
        How many rows were marked.
    """
    with get_session() as session:
        result = session.exec(
            update(CommitEmbedding)
            .where(
                col(CommitEmbedding.model) == space,
                col(CommitEmbedding.status) == STATUS_REJECTED,
            )
            .values(text_hash=_REQUEUED_HASH)
        )
        return int(result.rowcount or 0)


def finish_sync(space: str) -> int:
    """Delete the rows of every other space, after a complete sync of ``space``.

    Nothing is deleted unless ``[search].mode`` is still ``semantic``,
    ``space`` is still the space the configuration names and ``space``
    holds at least one vector. A switch to keyword mode therefore keeps
    every vector, only a sync that completed a new space removes the old
    one, and a new space in which nothing could be embedded never costs
    the old vectors.

    Parameters
    ----------
    space : str
        The space key of the sync that ended.

    Returns
    -------
    int
        How many rows were deleted.
    """
    config = get_config()
    if config.search.mode != SEMANTIC:
        return 0
    try:
        current = space_key(config)
    except LlmError:
        return 0
    if current != space or not _has_vector(space):
        return 0
    with get_session() as session:
        result = session.exec(
            delete(CommitEmbedding).where(col(CommitEmbedding.model) != space)
        )
        return int(result.rowcount or 0)


def sync_embeddings(*, retry_rejected: bool = False) -> SyncResult:
    """Run a whole sync of the bound project: batches, then the clean-up.

    Calls :func:`sync_batch` until nothing remains or a batch says to
    stop, with the space of the first batch as every later batch's
    ``expected_space``. A sync that was not stopped ends with
    :func:`finish_sync`.

    Parameters
    ----------
    retry_rejected : bool, optional
        Try the ``rejected`` rows of the current space once more
        (:func:`requeue_rejected`). ``False`` (default) skips them until
        their text changes.

    Returns
    -------
    SyncResult
        The sums over the batches, and why the sync stopped, if it did.

    Notes
    -----
    For a caller that holds one project context for the whole sync (a
    test, the eval script). The portal calls :func:`sync_batch` itself,
    because it takes and releases its runner claim for each batch.
    """
    space: str | None = None
    if retry_rejected:
        config = get_config()
        if config.search.mode == SEMANTIC:
            try:
                requeue_rejected(space_key(config))
            except LlmError:
                pass  # the first batch reports it
    embedded = rejected = batches = 0
    stop: str | None = None
    error: str | None = None
    while True:
        result = sync_batch(expected_space=space)
        batches += 1
        embedded += result.embedded
        rejected += result.rejected
        if space is None:
            space = result.space
        if result.error is not None:
            error = result.error
        stop = result.stop
        if stop is not None or not result.remaining:
            break
        if not result.embedded and not result.rejected:
            break  # no progress: never loop on a batch that did nothing
    deleted = finish_sync(space) if stop is None and space is not None else 0
    return SyncResult(
        space=space,
        embedded=embedded,
        rejected=rejected,
        batches=batches,
        deleted=deleted,
        stop=stop,
        error=error,
    )


def coverage(session: Session, space: str) -> tuple[int, int, int]:
    """Count how much of the default branch has a row in ``space``.

    Parameters
    ----------
    session : Session
        A session on the project database.
    space : str
        The space key to count.

    Returns
    -------
    tuple[int, int, int]
        ``(embedded, failed, total)``: default-branch commits with a
        vector, those with a ``rejected`` row, and all of them. A commit
        whose text changed since it was embedded still counts as embedded.
    """
    total = session.exec(
        select(func.count()).select_from(Commit).where(Commit.on_default_branch == 1)
    ).one()
    counts = dict(
        session.exec(
            select(CommitEmbedding.status, func.count())
            .join(Commit, col(Commit.sha) == col(CommitEmbedding.sha))
            .where(
                col(CommitEmbedding.model) == space,
                col(Commit.on_default_branch) == 1,
            )
            .group_by(CommitEmbedding.status)
        ).all()
    )
    return (
        int(counts.get(STATUS_OK, 0)),
        int(counts.get(STATUS_REJECTED, 0)),
        int(total),
    )


def load_vectors(
    session: Session,
    space: str,
    shas: Sequence[str] | None = None,
    *,
    dims: int | None = None,
) -> tuple[list[str], np.ndarray]:
    """Read the stored vectors of ``space``.

    Parameters
    ----------
    session : Session
        A session on the project database.
    space : str
        The space key to read.
    shas : Sequence[str], optional
        Only these commits. ``None`` (default) reads every ``ok`` row of
        the space, on and off the default branch.
    dims : int, optional
        Only vectors of this length (the length of the query vector).
        ``None`` (default) takes the length of the first row.

    Returns
    -------
    tuple[list[str], numpy.ndarray]
        The SHAs, ordered by SHA, and a ``float32`` matrix with one
        L2-normalised row for each, in the same order: shape
        ``(len(shas), dims)``, or ``(0, 0)`` when no row matches. A row of
        another length is left out.
    """
    base = select(
        CommitEmbedding.sha, CommitEmbedding.dims, CommitEmbedding.vector
    ).where(
        col(CommitEmbedding.model) == space,
        col(CommitEmbedding.status) == STATUS_OK,
    )
    if dims is not None:
        base = base.where(col(CommitEmbedding.dims) == dims)
    if shas is None:
        rows = list(session.exec(base).all())
    else:
        wanted = sorted(set(shas))
        rows = []
        for start in range(0, len(wanted), _IN_CHUNK):
            chunk = wanted[start : start + _IN_CHUNK]
            rows.extend(
                session.exec(base.where(col(CommitEmbedding.sha).in_(chunk))).all()
            )
    rows.sort(key=lambda row: row[0])

    width = dims
    found: list[str] = []
    vectors: list[np.ndarray] = []
    for sha, row_dims, blob in rows:
        if blob is None or not row_dims or len(blob) != row_dims * 4:
            continue
        if width is None:
            width = row_dims
        if row_dims != width:
            continue
        found.append(sha)
        vectors.append(np.frombuffer(blob, dtype="<f4"))
    if not vectors:
        return [], np.zeros((0, 0), dtype=np.float32)
    return found, np.vstack(vectors).astype(np.float32, copy=False)


__all__ = [
    "BATCH_MAX_BYTES",
    "BATCH_MAX_TEXTS",
    "BODY_MAX_CHARS",
    "EMBED_SUBJECT",
    "EMBED_TIMEOUT_SEC",
    "ERROR_CODES",
    "MAX_PR_LINES",
    "STOP_NOT_SEMANTIC",
    "STOP_SPACE_CHANGED",
    "TEXT_MAX_BYTES",
    "BatchResult",
    "SyncResult",
    "coverage",
    "embed_text",
    "finish_sync",
    "linked_pr_titles",
    "load_vectors",
    "requeue_rejected",
    "space_key",
    "sync_batch",
    "sync_embeddings",
]
