"""The commit vectors of the semantic search mode (plan 75, step 8).

No network: a fake :class:`EmbeddingClient` stands in for the port, and a
capture sink takes the usage records, so no portal row is written.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

import numpy as np
import pytest
from alembic import command
from sqlmodel import col, select

import whygraph.core as core
import whygraph.db.engine as db_engine
from whygraph.analyze import embeddings
from whygraph.analyze.embeddings import (
    BATCH_MAX_BYTES,
    BATCH_MAX_TEXTS,
    BODY_MAX_CHARS,
    EMBED_SUBJECT,
    ERROR_CODES,
    TEXT_MAX_BYTES,
    coverage,
    embed_text,
    finish_sync,
    linked_pr_titles,
    load_vectors,
    requeue_rejected,
    space_key,
    sync_batch,
    sync_embeddings,
)
from whygraph.core.config import Config
from whygraph.core.usage import UsageRecord, UsageScope, use_usage_sink
from whygraph.db import get_session
from whygraph.db.bootstrap import alembic_config
from whygraph.db.forge_links import rebuild_pr_commits
from whygraph.db.models import Commit, CommitEmbedding, PullRequest
from whygraph.services.llm import LlmAuthError, LlmError, LlmKeyMissing
from whygraph.services.llm.embedding import (
    EMBED_BAD_REQUEST,
    EMBED_NOT_CONFIGURED,
    EMBED_RATE_LIMITED,
    EMBED_UNREACHABLE,
    EmbeddingClient,
    EmbeddingResponse,
    make_embedding_client,
)

OPENAI = {"mode": "semantic", "provider": "openai"}
OPENAI_SPACE = "openai|default|text-embedding-3-small"
LARGE = {"mode": "semantic", "provider": "openai", "model": "text-embedding-3-large"}
LARGE_SPACE = "openai|default|text-embedding-3-large"
DIMS = 8


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


class FakeProvider:
    """What every fake client of a test shares: the calls and the rules."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.purposes: list[str] = []
        self.options: list[tuple[float | None, int | None]] = []
        self.refuse = lambda text: False  # noqa: E731 -- a per-test rule
        # What a refused call raises: HTTP 400 unless a test sets another.
        self.refusal = lambda: LlmError(  # noqa: E731
            "openai embeddings error: HTTP 400", code=EMBED_BAD_REQUEST
        )
        self.fail: dict[int, BaseException] = {}  # by 1-based call number
        self.before_call = lambda number: None  # noqa: E731
        self.after_call = lambda number: None  # noqa: E731


class FakeClient(EmbeddingClient):
    """An embedding client with no network: a vector from each text's hash."""

    def __init__(self, provider: str, model: str, wire: FakeProvider) -> None:
        super().__init__(model=model)
        self.provider = provider
        self._wire = wire

    def embed(self, texts, *, purpose, timeout=None, max_retries=None):  # noqa: ANN001, ANN201
        wire = self._wire
        wire.calls.append(list(texts))
        wire.purposes.append(purpose)
        wire.options.append((timeout, max_retries))
        number = len(wire.calls)
        wire.before_call(number)
        if number in wire.fail:
            raise wire.fail[number]
        if any(wire.refuse(text) for text in texts):
            raise wire.refusal()
        wire.after_call(number)
        return EmbeddingResponse(
            vectors=np.vstack([_vector(self.model, text) for text in texts]),
            model=f"{self.model}-served",
            input_tokens=sum(len(text) for text in texts),
        )


def _vector(model: str, text: str) -> np.ndarray:
    """A deterministic L2-normalised ``float32`` vector for ``text``."""
    digest = hashlib.sha256(f"{model}:{text}".encode()).digest()
    raw = np.frombuffer(digest[:DIMS], dtype=np.uint8).astype(np.float32) + 1.0
    return (raw / np.linalg.norm(raw)).astype(np.float32)


class CaptureSink:
    """A usage sink that keeps the records; blocked after ``allowed`` of them."""

    def __init__(self, allowed: int | None = None) -> None:
        self.scope = UsageScope(source="scan")
        self.records: list[UsageRecord] = []
        self.allowed = allowed

    def record(self, rec: UsageRecord) -> None:
        self.records.append(rec)

    def blocked_scope(self) -> str | None:
        if self.allowed is not None and len(self.records) >= self.allowed:
            return "project"
        return None


class Project:
    """A migrated project database, its bound config and the fake provider."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.db_path = root / "wg.db"
        self.wire = FakeProvider()
        self._monkeypatch = monkeypatch

    def configure(self, search: dict, llm: dict | None = None) -> Config:
        config = Config.from_dict(
            {"whygraph_db": str(self.db_path), "search": search, "llm": llm or {}},
            self.root,
        )
        self._monkeypatch.setattr(core, "_config", config)
        return config

    @property
    def texts(self) -> list[str]:
        """Every text that reached the provider, in call order."""
        return [text for call in self.wire.calls for text in call]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An empty project database at head, in semantic mode on OpenAI."""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    proj = Project(root, monkeypatch)
    proj.configure(OPENAI)
    db_engine._reset_engine()

    def factory(config=None, **overrides):  # noqa: ANN001, ANN003, ANN202
        real = make_embedding_client(config, **overrides)
        return FakeClient(real.provider, real.model, proj.wire)

    monkeypatch.setattr(embeddings, "make_embedding_client", factory)
    try:
        command.upgrade(alembic_config(), "head")
        yield proj
    finally:
        db_engine._reset_engine()
        core._reset_config()


@pytest.fixture
def sink():
    """Bind a capture sink for the test."""
    capture = CaptureSink()
    with use_usage_sink(capture):
        yield capture


def _sha(number: int) -> str:
    return f"{number:040x}"


POISON = "POISON in a subject that is longer than the others"
"""The subject of a commit that the fake provider refuses.

Longer than ``change number <n>``: a failed batch sends its shortest text
alone as a probe, and the refused text must not be that probe.
"""


def _commit(number: int, **fields) -> Commit:  # noqa: ANN003
    when = f"2026-07-01T00:{number // 60:02d}:{number % 60:02d}+00:00"
    values = {
        "sha": _sha(number),
        "parent_shas": "",
        "author_name": "dev",
        "author_email": "dev@example.com",
        "authored_at": when,
        "committed_at": when,
        "subject": f"change number {number}",
        "body": "",
        "files_changed": 1,
        "insertions": 1,
        "deletions": 0,
        "scanned_at": "2026-07-30T00:00:00+00:00",
    }
    values.update(fields)
    return Commit(**values)


def _add_commits(count: int, start: int = 1, **fields) -> None:  # noqa: ANN003
    with get_session() as session:
        session.add_all([_commit(n, **fields) for n in range(start, start + count)])


def _pull_request(number: int, title: str, **fields) -> PullRequest:  # noqa: ANN003
    values = {
        "number": number,
        "title": title,
        "state": "closed",
        "created_at": "2026-07-01T00:00:00Z",
        "updated_at": "2026-07-01T00:00:00Z",
        "head_sha": "f" * 40,
        "base_ref": "main",
        "html_url": f"https://example.invalid/pr/{number}",
        "labels": "[]",
        "fetched_at": "2026-07-30T00:00:00Z",
    }
    values.update(fields)
    return PullRequest(**values)


def _rows(space: str | None = None) -> dict[str, CommitEmbedding]:
    """The stored rows by SHA (of one space, or of the only space)."""
    with get_session() as session:
        stmt = select(CommitEmbedding)
        if space is not None:
            stmt = stmt.where(col(CommitEmbedding.model) == space)
        rows = session.exec(stmt).all()
        for row in rows:
            session.expunge(row)
    return {row.sha: row for row in rows}


def _spaces() -> set[str]:
    with get_session() as session:
        return set(session.exec(select(CommitEmbedding.model)).all())


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


def test_migration_adds_the_table_and_downgrades(project: Project) -> None:
    def tables() -> set[str]:
        conn = sqlite3.connect(project.db_path)
        try:
            return {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        finally:
            conn.close()

    conn = sqlite3.connect(project.db_path)
    try:
        info = conn.execute("PRAGMA table_info(commit_embedding)").fetchall()
    finally:
        conn.close()
    assert {row[1] for row in info if row[5]} == {"sha", "model"}  # the primary key
    assert {"commit_embedding", "ix_commit_embedding_model"} <= tables()

    db_engine._reset_engine()
    command.downgrade(alembic_config(), "a7d3c91e5b24")
    assert "commit_embedding" not in tables()
    assert "commit_fts" in tables()


def test_one_commit_holds_a_row_in_each_space(project: Project) -> None:
    _add_commits(1)
    with get_session() as session:
        for space in ("a|default|m", "b|default|m"):
            session.add(
                CommitEmbedding(
                    sha=_sha(1),
                    model=space,
                    dims=0,
                    text_hash="h",
                    status="rejected",
                    embedded_at="2026-07-30T00:00:00+00:00",
                )
            )
    assert _spaces() == {"a|default|m", "b|default|m"}


# ---------------------------------------------------------------------------
# space_key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("search", "llm", "expected"),
    [
        ({"provider": "openai"}, {}, "openai|default|text-embedding-3-small"),
        (
            {"provider": "openai", "model": "text-embedding-3-large"},
            {"openai": {"base_url": "http://embed.invalid/v1"}},
            "openai|http://embed.invalid/v1|text-embedding-3-large",
        ),
        (
            {"provider": "openrouter"},
            {},
            "openrouter|default|openai/text-embedding-3-small",
        ),
        (
            {"provider": "ollama", "model": "nomic-embed-text"},
            {"ollama": {"host": "http://ollama.invalid:11434"}},
            "ollama|http://ollama.invalid:11434|nomic-embed-text",
        ),
        (
            {"provider": "ollama", "model": "nomic-embed-text"},
            {},
            "ollama|default|nomic-embed-text",
        ),
    ],
)
def test_space_key(project: Project, search: dict, llm: dict, expected: str) -> None:
    config = project.configure(search, llm)
    assert space_key(config) == expected
    assert space_key() == expected  # the bound project's config


@pytest.mark.parametrize("search", [{}, {"mode": "semantic"}, {"provider": "ollama"}])
def test_space_key_refuses_an_unusable_search_table(
    project: Project, search: dict
) -> None:
    with pytest.raises(LlmError) as raised:
        space_key(project.configure(search))
    assert raised.value.code == EMBED_NOT_CONFIGURED


# ---------------------------------------------------------------------------
# embed_text
# ---------------------------------------------------------------------------


def test_embed_text_puts_the_parts_in_order(project: Project) -> None:
    commit = _commit(
        1,
        subject="Fix the session refresh",
        body="The token was read before the refresh ended.\n",
        llm_description="Moves the token read after the refresh.",
        llm_description_model="openai:gpt",
    )
    with get_session() as session:
        session.add(commit)
        session.add(_pull_request(7, "Session fixes", merge_commit_sha=_sha(1)))
        session.flush()
        rebuild_pr_commits(session.connection())
        text = embed_text(session, commit)
    assert text == (
        "Fix the session refresh\n"
        "PR #7: Session fixes\n"
        "Moves the token read after the refresh.\n"
        "The token was read before the refresh ended."
    )


def test_embed_text_names_at_most_three_pull_requests(project: Project) -> None:
    titles = json.dumps([{"oid": _sha(1), "messageHeadline": "x"}])
    with get_session() as session:
        commit = _commit(1, subject="s")
        session.add(commit)
        session.add(_pull_request(9, "by head", head_sha=_sha(1)))
        session.add(_pull_request(4, "by merge", merge_commit_sha=_sha(1)))
        session.add(_pull_request(6, "by titles", commit_titles=titles))
        session.add(_pull_request(12, "a fourth", head_sha=_sha(1)))
        session.add(_pull_request(2, "another commit", head_sha=_sha(2)))
        session.flush()
        rebuild_pr_commits(session.connection())
        text = embed_text(session, commit)
        index = linked_pr_titles(session)
        assert embed_text(session, commit, linked=index) == text
    assert text == "s\nPR #4: by merge\nPR #6: by titles\nPR #9: by head"
    assert index[_sha(1)] == [
        (4, "by merge"),
        (6, "by titles"),
        (9, "by head"),
        (12, "a fourth"),
    ]
    assert index[_sha(2)] == [(2, "another commit")]


def test_embed_text_leaves_the_bulk_stub_out(project: Project) -> None:
    with get_session() as session:
        stub = _commit(1, subject="Import", llm_description="Bulk commit: 900 files.")
        real = _commit(
            2,
            subject="Import",
            llm_description="Adds the parser.",
            llm_description_model="openai:gpt",
        )
        assert embed_text(session, stub) == "Import"
        assert embed_text(session, real) == "Import\nAdds the parser."


def test_embed_text_cuts_the_body(project: Project) -> None:
    with get_session() as session:
        commit = _commit(1, subject="s", body="b" * (BODY_MAX_CHARS + 500))
        text = embed_text(session, commit)
    assert text == "s\n" + "b" * BODY_MAX_CHARS


def test_embed_text_cuts_the_whole_on_a_character_boundary(project: Project) -> None:
    with get_session() as session:
        commit = _commit(
            1,
            subject="ab",
            llm_description="語" * 4_000,  # 12,000 bytes, three for each
            llm_description_model="openai:gpt",
            body="tail",
        )
        text = embed_text(session, commit)
    # "ab\n" is three bytes, so byte 8,000 lies inside a character.
    whole, cut_inside = divmod(TEXT_MAX_BYTES - 3, 3)
    assert cut_inside
    assert text == "ab\n" + "語" * whole
    assert len(text.encode("utf-8")) == TEXT_MAX_BYTES - cut_inside


def test_embed_text_can_be_empty(project: Project) -> None:
    with get_session() as session:
        assert embed_text(session, _commit(1, subject="  ", body="\n")) == ""


# ---------------------------------------------------------------------------
# The sync
# ---------------------------------------------------------------------------


def test_sync_embeds_only_missing_rows(project: Project, sink: CaptureSink) -> None:
    _add_commits(3)
    _add_commits(1, start=50, on_default_branch=0)

    first = sync_embeddings()
    assert (first.embedded, first.rejected, first.stop, first.error) == (
        3,
        0,
        None,
        None,
    )
    assert first.space == OPENAI_SPACE
    assert sorted(project.wire.calls[0]) == [f"change number {n}" for n in (1, 2, 3)]
    assert project.wire.purposes == ["document"]
    assert project.wire.options == [(30.0, None)]
    assert set(_rows()) == {_sha(1), _sha(2), _sha(3)}  # never an off-branch commit

    second = sync_embeddings()
    assert (second.embedded, second.batches) == (0, 1)
    assert len(project.wire.calls) == 1

    _add_commits(1, start=4)
    third = sync_embeddings()
    assert third.embedded == 1
    assert project.wire.calls[1] == ["change number 4"]


def test_a_changed_description_or_a_new_pr_embeds_the_commit_again(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)
    sync_embeddings()
    before = _rows()

    with get_session() as session:
        row = session.get(Commit, _sha(2))
        row.llm_description = "Renames the cache key."
        row.llm_description_model = "openai:gpt"
    assert sync_embeddings().embedded == 1
    assert project.wire.calls[-1] == ["change number 2\nRenames the cache key."]

    with get_session() as session:
        session.add(_pull_request(5, "Cache work", merge_commit_sha=_sha(3)))
    assert sync_embeddings().embedded == 1
    assert project.wire.calls[-1] == ["change number 3\nPR #5: Cache work"]

    after = _rows()
    assert after[_sha(1)].text_hash == before[_sha(1)].text_hash
    assert after[_sha(2)].text_hash != before[_sha(2)].text_hash
    assert after[_sha(3)].text_hash != before[_sha(3)].text_hash
    assert sync_embeddings().embedded == 0
    assert len(project.wire.calls) == 3


def test_an_empty_message_and_a_long_cjk_body_do_not_stop_the_batch(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(5)
    with get_session() as session:
        session.add(_commit(6, subject="", body="  \n"))
        session.add(
            _commit(
                7,
                subject="日本語",
                llm_description="語" * 3_000,
                llm_description_model="openai:gpt",
                body="漢" * 5_000,
            )
        )
    # The provider refuses a text over its input cap, as OpenAI does.
    project.wire.refuse = lambda text: len(text.encode("utf-8")) > TEXT_MAX_BYTES

    result = sync_embeddings()

    assert (result.embedded, result.rejected, result.stop) == (6, 1, None)
    assert result.error is None  # an empty text is not a provider refusal
    assert len(project.wire.calls) == 1
    assert all(text.strip() for text in project.texts)  # never an empty text
    rows = _rows()
    assert rows[_sha(6)].status == "rejected"
    assert rows[_sha(6)].vector is None
    assert rows[_sha(6)].dims == 0
    assert rows[_sha(7)].status == "ok"
    assert {rows[_sha(n)].status for n in range(1, 6)} == {"ok"}

    # The empty commit is not tried again, and makes no call.
    assert sync_embeddings().rejected == 0
    assert len(project.wire.calls) == 1


def test_a_400_on_one_text_leaves_the_other_63_embedded(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS)
    with get_session() as session:
        session.get(Commit, _sha(20)).subject = POISON
    project.wire.refuse = lambda text: "POISON" in text

    result = sync_embeddings()

    assert (result.embedded, result.rejected) == (63, 1)
    assert (result.stop, result.error) == (None, "input_rejected")
    rows = _rows()
    assert len(rows) == 64
    bad = rows[_sha(20)]
    assert (bad.status, bad.vector, bad.dims) == ("rejected", None, 0)
    assert (
        bad.text_hash
        == hashlib.sha256(f"{OPENAI_SPACE}\n{POISON}".encode()).hexdigest()
    )
    assert sum(row.status == "ok" for row in rows.values()) == 63
    # The batch of 64 is refused, and its shortest text passes alone (the
    # probe). The other 63 go in halves down to one text: 32, 16, 8, 4, 2, 1
    # with the bad text, and the other half of each split. Only the probe
    # and the good halves are billed.
    assert len(project.wire.calls[1]) == 1  # the probe
    assert len(project.wire.calls) == 14
    assert sum(call == [POISON] for call in project.wire.calls) == 1
    assert len(sink.records) == 7


def test_a_rejected_row_is_skipped_then_retried_on_request(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(4)
    with get_session() as session:
        session.get(Commit, _sha(2)).subject = POISON
    project.wire.refuse = lambda text: "POISON" in text
    sync_embeddings()
    calls = len(project.wire.calls)
    assert _rows()[_sha(2)].status == "rejected"

    # The next sync skips it: no call at all.
    again = sync_embeddings()
    assert (again.embedded, again.rejected, again.error) == (0, 0, None)
    assert len(project.wire.calls) == calls

    # "Update index" tries it once, and a second refusal does not loop. A
    # batch of one text has no probe: the space holds vectors, so the
    # refusal is the text's.
    retried = sync_embeddings(retry_rejected=True)
    assert (retried.embedded, retried.rejected) == (0, 1)
    assert (retried.stop, retried.error) == (None, "input_rejected")
    assert project.wire.calls[calls:] == [[POISON]]
    assert _rows()[_sha(2)].text_hash != ""
    assert sync_embeddings().rejected == 0
    assert len(project.wire.calls) == calls + 1

    # Once the provider takes the text, the retry stores a vector.
    project.wire.refuse = lambda text: False
    fixed = sync_embeddings(retry_rejected=True)
    assert (fixed.embedded, fixed.rejected, fixed.error) == (1, 0, None)
    row = _rows()[_sha(2)]
    assert (row.status, row.dims) == ("ok", DIMS)


def test_a_rejected_row_is_tried_again_when_its_text_changes(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(2)
    with get_session() as session:
        session.get(Commit, _sha(1)).subject = POISON
    project.wire.refuse = lambda text: "POISON" in text
    sync_embeddings()
    assert _rows()[_sha(1)].status == "rejected"
    with get_session() as session:
        session.get(Commit, _sha(1)).subject = "a clean subject"
    assert sync_embeddings().embedded == 1
    assert _rows()[_sha(1)].status == "ok"


def test_requeue_marks_only_the_rejected_rows_of_the_space(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)
    with get_session() as session:
        session.get(Commit, _sha(1)).subject = ""
    sync_embeddings()
    assert requeue_rejected("another|default|space") == 0
    assert requeue_rejected(OPENAI_SPACE) == 1
    rows = _rows()
    assert rows[_sha(1)].text_hash == ""
    assert rows[_sha(2)].text_hash != ""
    with get_session() as session:
        assert coverage(session, OPENAI_SPACE) == (2, 1, 3)  # still failed


def test_sync_stops_on_a_budget_stop(project: Project) -> None:
    _add_commits(2 * BATCH_MAX_TEXTS + 2)

    with use_usage_sink(CaptureSink(allowed=0)):
        blocked = sync_embeddings()
    assert (blocked.stop, blocked.error, blocked.embedded) == ("budget", "budget", 0)
    assert project.wire.calls == []

    # The budget runs out after the first call: the first batch stays.
    capture = CaptureSink(allowed=1)
    with use_usage_sink(capture):
        result = sync_embeddings()
    assert (result.stop, result.error) == ("budget", "budget")
    assert (result.embedded, result.batches, result.deleted) == (BATCH_MAX_TEXTS, 2, 0)
    assert len(project.wire.calls) == 1
    assert len(_rows()) == BATCH_MAX_TEXTS


def test_a_final_429_stops_the_sync_and_keeps_the_rows(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(2 * BATCH_MAX_TEXTS + 2)
    project.wire.fail[2] = LlmError(
        "openai embeddings error: HTTP 429 (RateLimitError)", code=EMBED_RATE_LIMITED
    )

    result = sync_embeddings()

    assert (result.stop, result.error) == ("rate_limited", "rate_limited")
    assert (result.embedded, result.batches) == (BATCH_MAX_TEXTS, 2)
    assert len(project.wire.calls) == 2  # no third call after the stop
    assert len(_rows()) == BATCH_MAX_TEXTS
    assert len(sink.records) == 1

    # The next sync goes on from the stored rows.
    del project.wire.fail[2]
    rest = sync_embeddings()
    assert (rest.embedded, rest.stop) == (BATCH_MAX_TEXTS + 2, None)
    assert len(_rows()) == 2 * BATCH_MAX_TEXTS + 2


def test_a_429_after_a_split_keeps_the_half_that_was_embedded(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(4)
    with get_session() as session:
        session.get(Commit, _sha(1)).subject = POISON  # the oldest: last in a batch
    project.wire.refuse = lambda text: "POISON" in text
    project.wire.fail[4] = LlmError("HTTP 429", code=EMBED_RATE_LIMITED)

    result = sync_batch()

    # Call 1: all four, refused. Call 2: the probe, embedded. Call 3: the
    # first half of the other three, embedded. Call 4: 429.
    assert (result.embedded, result.rejected) == (2, 0)
    assert (result.stop, result.error, result.remaining) == (
        "rate_limited",
        "rate_limited",
        True,
    )
    assert {row.status for row in _rows().values()} == {"ok"}
    assert len(_rows()) == 2


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (LlmKeyMissing("openai is not configured: no API key"), "no_key"),
        (LlmAuthError("openai embeddings error: HTTP 401"), "rejected"),
        (LlmError("openai embeddings error", code=EMBED_UNREACHABLE), "unreachable"),
        (LlmError("openai embeddings error: HTTP 500 SECRET-INTERNAL"), "unexpected"),
        (RuntimeError("SECRET-INTERNAL"), "unexpected"),
    ],
)
def test_a_provider_failure_is_a_fixed_code(
    project: Project,
    sink: CaptureSink,
    caplog: pytest.LogCaptureFixture,
    failure: BaseException,
    code: str,
) -> None:
    _add_commits(2)
    # The second call is the probe of a failure with no known cause; a
    # failure with a known cause ends the batch at the first call.
    project.wire.fail[1] = project.wire.fail[2] = failure

    with caplog.at_level(logging.DEBUG, logger="whygraph"):
        result = sync_embeddings()

    assert (result.stop, result.error) == (code, code)
    assert code in ERROR_CODES
    assert result.embedded == 0
    assert _rows() == {}
    assert sink.records == []
    assert len(project.wire.calls) == (2 if code == "unexpected" else 1)
    assert "SECRET-INTERNAL" not in repr(result)
    assert "SECRET-INTERNAL" not in caplog.text


def test_a_model_the_provider_refuses_marks_no_commit_and_keeps_the_old_space(
    project: Project, sink: CaptureSink
) -> None:
    # A complete index, then a change to a model that the provider answers
    # with HTTP 400 for every text (an unknown model, for example).
    _add_commits(BATCH_MAX_TEXTS + 6)
    with get_session() as session:
        session.get(Commit, _sha(3)).subject = ""  # an empty text, no call
    assert sync_embeddings().stop is None
    before = _rows(OPENAI_SPACE)
    calls, billed = len(project.wire.calls), len(sink.records)
    project.configure(LARGE)
    project.wire.refuse = lambda text: True

    result = sync_embeddings()

    assert (result.stop, result.error) == ("bad_request", "bad_request")
    assert "bad_request" in ERROR_CODES
    assert (result.embedded, result.rejected, result.deleted) == (0, 0, 0)
    # The batch, then its shortest text alone: two calls, and no bisection.
    assert len(project.wire.calls) == calls + 2
    assert len(project.wire.calls[-1]) == 1
    assert len(sink.records) == billed
    # No row in the new space, not even for the empty text, and the old
    # space is whole: searches keep their vectors when the model is put back.
    assert _rows(LARGE_SPACE) == {}
    after = _rows(OPENAI_SPACE)
    assert set(after) == set(before)
    assert all(after[sha].vector == before[sha].vector for sha in before)
    assert finish_sync(LARGE_SPACE) == 0
    assert _spaces() == {OPENAI_SPACE}

    # "Update index" does not turn the refusal into refused commits either.
    again = sync_embeddings(retry_rejected=True)
    assert (again.stop, again.rejected) == ("bad_request", 0)
    assert _rows(LARGE_SPACE) == {}


def test_one_refused_text_in_an_empty_space_is_a_stop_not_a_row(
    project: Project, sink: CaptureSink
) -> None:
    # A batch of one text has no probe. With no vector in the space yet, the
    # refusal may be the request's: nothing is written.
    _add_commits(1)
    project.wire.refuse = lambda text: True
    result = sync_embeddings()
    assert (result.stop, result.error, result.rejected) == (
        "bad_request",
        "bad_request",
        0,
    )
    assert _rows() == {} and len(project.wire.calls) == 1


def test_one_text_that_fails_with_a_500_leaves_the_other_63_embedded(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS)
    with get_session() as session:
        session.get(Commit, _sha(20)).subject = POISON
    project.wire.refuse = lambda text: "POISON" in text
    project.wire.refusal = lambda: LlmError("openai embeddings error: HTTP 500")

    result = sync_embeddings()

    # The same as a refused text: one bad input does not stall the sync.
    assert (result.embedded, result.rejected) == (63, 1)
    assert (result.stop, result.error) == (None, "input_rejected")
    rows = _rows()
    assert rows[_sha(20)].status == "rejected"
    assert sum(row.status == "ok" for row in rows.values()) == 63
    assert sync_embeddings().embedded == 0  # and the next sync has nothing to do


def test_a_server_error_on_the_only_new_commit_is_tried_again(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)
    assert sync_embeddings().embedded == 3
    _add_commits(1, start=4)
    project.wire.refuse = lambda text: True
    project.wire.refusal = lambda: LlmError("openai embeddings error: HTTP 500")

    result = sync_embeddings()

    # One text has no probe, and a 500 may pass next time: no rejected row.
    assert (result.stop, result.error, result.rejected) == (
        "unexpected",
        "unexpected",
        0,
    )
    assert _sha(4) not in _rows()

    project.wire.refuse = lambda text: False
    assert sync_embeddings().embedded == 1
    assert _rows()[_sha(4)].status == "ok"


def test_a_provider_that_fails_every_call_writes_nothing(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS + 6)
    with get_session() as session:
        session.get(Commit, _sha(BATCH_MAX_TEXTS + 6)).subject = ""  # in batch one
    project.wire.refuse = lambda text: True
    project.wire.refusal = lambda: RuntimeError("SECRET-INTERNAL")

    result = sync_embeddings()

    assert (result.stop, result.error) == ("unexpected", "unexpected")
    assert (result.embedded, result.rejected, result.batches) == (0, 0, 1)
    assert _rows() == {}
    assert len(project.wire.calls) == 2  # the batch and its probe
    assert sink.records == []


def _unusable(tokens: int) -> LlmError:
    """The error of a call that the provider answered with unusable vectors."""
    error = LlmError("openai embeddings error: malformed response")
    error.billed = EmbeddingResponse(
        vectors=np.zeros((0, 0), dtype=np.float32),
        model="text-embedding-3-small-served",
        input_tokens=tokens,
    )
    return error


def test_an_answered_call_with_unusable_vectors_is_still_recorded(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(4)
    project.wire.fail[1] = _unusable(40)

    result = sync_embeddings()

    # The probe passes, so the other three are embedded in two more calls.
    assert (result.embedded, result.rejected, result.stop) == (4, 0, None)
    assert len(project.wire.calls) == 4
    assert len(sink.records) == 4
    first = sink.records[0]
    assert (first.task, first.subject) == ("embed", EMBED_SUBJECT)
    assert (first.input_tokens, first.model_served) == (
        40,
        "text-embedding-3-small-served",
    )


def test_an_unusable_answer_to_the_batch_and_the_probe_bills_both_and_stops(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(4)
    project.wire.fail[1] = _unusable(40)
    project.wire.fail[2] = _unusable(10)

    result = sync_embeddings()

    assert (result.stop, result.error, result.embedded) == (
        "unexpected",
        "unexpected",
        0,
    )
    assert _rows() == {}
    assert [record.input_tokens for record in sink.records] == [40, 10]


def test_a_wrong_number_of_vectors_is_recorded_and_probed(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)
    short = EmbeddingResponse(
        vectors=np.zeros((1, DIMS), dtype=np.float32),
        model="text-embedding-3-small-served",
        input_tokens=30,
    )
    real = FakeClient.embed

    def embed(self, texts, **kwargs):  # noqa: ANN001, ANN003, ANN202
        answer = real(self, texts, **kwargs)
        return short if len(texts) == 3 else answer

    project._monkeypatch.setattr(FakeClient, "embed", embed)

    result = sync_embeddings()

    assert (result.embedded, result.stop, result.error) == (3, None, None)
    assert len(project.wire.calls) == 4 and len(sink.records) == 4
    assert sink.records[0].input_tokens == 30


def test_an_unconfigured_provider_makes_no_call(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(2)
    project.configure({"mode": "semantic"})  # no provider
    result = sync_embeddings()
    assert (result.space, result.stop, result.error) == (None, "no_key", "no_key")
    assert project.wire.calls == []


def test_a_model_change_between_batches_stops_with_space_changed(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS + 6)
    project.wire.after_call = lambda number: project.configure(LARGE)

    stopped = sync_embeddings()

    assert (stopped.space, stopped.stop, stopped.error) == (
        OPENAI_SPACE,
        "space_changed",
        None,
    )
    assert (stopped.embedded, stopped.batches, stopped.deleted) == (
        BATCH_MAX_TEXTS,
        2,
        0,
    )
    assert len(project.wire.calls) == 1  # the second batch made no call
    assert _spaces() == {OPENAI_SPACE}

    # The rerun: a full sync of the new space leaves only its rows.
    project.wire.after_call = lambda number: None
    rerun = sync_embeddings()
    assert (rerun.space, rerun.stop) == (LARGE_SPACE, None)
    assert rerun.embedded == BATCH_MAX_TEXTS + 6
    assert rerun.deleted == BATCH_MAX_TEXTS
    assert _spaces() == {LARGE_SPACE}
    assert len(_rows()) == BATCH_MAX_TEXTS + 6


def test_an_unfinished_new_space_keeps_the_old_rows(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS + 6)
    sync_embeddings()
    project.configure(LARGE)
    project.wire.fail[3] = LlmError("HTTP 429", code=EMBED_RATE_LIMITED)

    stopped = sync_embeddings()

    assert (stopped.stop, stopped.deleted) == ("rate_limited", 0)
    assert len(_rows(OPENAI_SPACE)) == BATCH_MAX_TEXTS + 6
    assert len(_rows(LARGE_SPACE)) == 0


def test_a_switch_to_keyword_makes_no_further_call_and_deletes_nothing(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS + 6)
    project.wire.after_call = lambda number: project.configure({"mode": "keyword"})

    stopped = sync_embeddings()

    assert (stopped.stop, stopped.error, stopped.deleted) == ("not_semantic", None, 0)
    assert len(project.wire.calls) == 1
    assert len(_rows(OPENAI_SPACE)) == BATCH_MAX_TEXTS
    assert finish_sync(OPENAI_SPACE) == 0

    # In keyword mode a sync does nothing at all.
    idle = sync_embeddings()
    assert (idle.space, idle.stop, idle.embedded) == (None, "not_semantic", 0)
    assert len(project.wire.calls) == 1

    # Back in the same space, the stored vectors are reused.
    project.wire.after_call = lambda number: None
    project.configure(OPENAI)
    back = sync_embeddings()
    assert (back.embedded, back.stop) == (6, None)
    assert len(project.wire.calls) == 2
    assert len(project.wire.calls[1]) == 6


def test_finish_sync_deletes_only_for_the_current_space(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)
    sync_embeddings()
    project.configure(LARGE)
    sync_batch()
    assert _spaces() == {OPENAI_SPACE, LARGE_SPACE}

    assert finish_sync(OPENAI_SPACE) == 0  # not the configured space any more
    assert _spaces() == {OPENAI_SPACE, LARGE_SPACE}
    assert finish_sync(LARGE_SPACE) == 3
    assert _spaces() == {LARGE_SPACE}


def test_finish_sync_keeps_the_old_space_while_the_new_one_has_no_vector(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)
    sync_embeddings()
    project.configure(LARGE)
    assert finish_sync(LARGE_SPACE) == 0  # no row at all
    with get_session() as session:
        session.add(
            CommitEmbedding(
                sha=_sha(1),
                model=LARGE_SPACE,
                dims=0,
                text_hash="hash",
                vector=None,
                status="rejected",
                embedded_at="2026-07-30T00:00:00+00:00",
            )
        )
    assert finish_sync(LARGE_SPACE) == 0  # only a refused row
    assert len(_rows(OPENAI_SPACE)) == 3


def test_a_batch_holds_at_most_64_texts_and_200000_bytes(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(70, body="word " * 290)  # about 1,470 bytes each
    _add_commits(
        40,
        start=100,
        llm_description="d" * 7_900,
        llm_description_model="openai:gpt",
    )

    result = sync_embeddings()

    assert (result.embedded, result.stop) == (110, None)
    for call in project.wire.calls:
        assert len(call) <= BATCH_MAX_TEXTS
        assert sum(len(text.encode("utf-8")) for text in call) <= BATCH_MAX_BYTES
    assert max(len(call) for call in project.wire.calls) == BATCH_MAX_TEXTS
    assert any(len(call) < 30 for call in project.wire.calls)  # the byte cap


def test_no_write_transaction_is_open_during_a_provider_call(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(3)

    def write_from_another_connection(number: int) -> None:
        conn = sqlite3.connect(project.db_path, timeout=0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE \"commit\" SET body = 'x' WHERE sha = ?", (_sha(1),))
            conn.execute("COMMIT")
        finally:
            conn.close()

    project.wire.before_call = write_from_another_connection
    assert sync_embeddings().embedded == 3


def test_usage_is_recorded_once_for_each_provider_call(
    project: Project, sink: CaptureSink
) -> None:
    _add_commits(BATCH_MAX_TEXTS + 1)

    sync_embeddings()

    assert len(project.wire.calls) == 2
    assert len(sink.records) == 2
    for record, call in zip(sink.records, project.wire.calls):
        assert record.task == "embed"
        assert record.provider == "openai"
        assert record.model_requested == "text-embedding-3-small"
        assert record.model_served == "text-embedding-3-small-served"
        assert record.input_tokens == sum(len(text) for text in call)
        assert record.output_tokens is None
        assert record.subject == EMBED_SUBJECT
        assert record.duration_ms is not None


def test_the_stored_hash_covers_the_ollama_prefix(
    project: Project, sink: CaptureSink
) -> None:
    project.configure(
        {"mode": "semantic", "provider": "ollama", "model": "nomic-embed-text"}
    )
    _add_commits(1)

    sync_embeddings()

    space = "ollama|default|nomic-embed-text"
    text = "change number 1"
    # The adapter adds the prefix; the sync sends the text without it.
    assert project.wire.calls == [[text]]
    row = _rows()[_sha(1)]
    assert row.model == space
    with_prefix = hashlib.sha256(f"{space}\nsearch_document: {text}".encode())
    without = hashlib.sha256(f"{space}\n{text}".encode())
    assert row.text_hash == with_prefix.hexdigest()
    assert row.text_hash != without.hexdigest()


# ---------------------------------------------------------------------------
# What the search reads
# ---------------------------------------------------------------------------


def test_coverage_counts_the_default_branch(
    project: Project, sink: CaptureSink
) -> None:
    with get_session() as session:
        assert coverage(session, OPENAI_SPACE) == (0, 0, 0)
    _add_commits(BATCH_MAX_TEXTS + 4)
    _add_commits(2, start=200, on_default_branch=0)
    with get_session() as session:
        session.get(Commit, _sha(BATCH_MAX_TEXTS + 4)).subject = ""  # the newest

    sync_batch()  # a half-built index

    with get_session() as session:
        assert coverage(session, OPENAI_SPACE) == (63, 1, BATCH_MAX_TEXTS + 4)
        assert coverage(session, LARGE_SPACE) == (0, 0, BATCH_MAX_TEXTS + 4)
    sync_embeddings()
    with get_session() as session:
        assert coverage(session, OPENAI_SPACE) == (
            BATCH_MAX_TEXTS + 3,
            1,
            BATCH_MAX_TEXTS + 4,
        )


def test_load_vectors_round_trip(project: Project, sink: CaptureSink) -> None:
    with get_session() as session:
        shas, matrix = load_vectors(session, OPENAI_SPACE)
    assert shas == []
    assert matrix.shape == (0, 0)

    _add_commits(5)
    with get_session() as session:
        session.get(Commit, _sha(4)).subject = ""  # a rejected row
    sync_embeddings()

    with get_session() as session:
        shas, matrix = load_vectors(session, OPENAI_SPACE)
        some, part = load_vectors(session, OPENAI_SPACE, [_sha(5), _sha(2), _sha(4)])
        none, empty = load_vectors(session, LARGE_SPACE)
        other, wrong = load_vectors(session, OPENAI_SPACE, dims=DIMS + 1)

    assert shas == [_sha(1), _sha(2), _sha(3), _sha(5)]  # by SHA, no rejected row
    assert matrix.dtype == np.float32
    assert matrix.shape == (4, DIMS)
    np.testing.assert_allclose(np.linalg.norm(matrix, axis=1), 1.0, rtol=1e-6)
    for sha, row in zip(shas, matrix):
        expected = _vector("text-embedding-3-small", f"change number {int(sha, 16)}")
        np.testing.assert_array_equal(row, expected)

    assert some == [_sha(2), _sha(5)]
    np.testing.assert_array_equal(part, matrix[[1, 3]])
    assert (none, empty.shape) == ([], (0, 0))
    assert (other, wrong.shape) == ([], (0, 0))
