"""The embedding sync in the portal and its two routes (plan 75 sections 5.6, 5.8).

``GET /api/projects/{slug}/search-index`` and ``POST .../search-index/rebuild``
through a production portal with four roles on one project (Ben the org
owner, Cy an org admin, Dee a member - a contributor on the project - and
Eve a viewer by grant), and :mod:`whygraph.portal.search_index` driven
directly. The provider is a fake embedding client (no network, no spend):
the usage ledger, the ``commit_embedding`` rows and the runner claims are
real.

Covered: the ``GET`` fields in keyword and semantic mode, with and without
a key, inherited or not; ``202`` / ``409 search_not_semantic`` / ``403``;
the rerun flag; the search backoff and ``last_error`` as a fixed code; no
trigger on an org-defaults save; System and member usage rows; the cap of
two; a removal and an org deletion during a sync; a model change and a
switch to keyword during a sync; and, in local mode with the fake scanner,
that the first scan starts no sync and the next hook scan does. The linked
refusal is in ``test_portal_linked_manage.py``'s ``REFUSED`` table; the
route inventories are in ``test_portal_app.py`` and
``test_portal_tenancy.py``; which scan ends ask for a sync is in
``test_portal_runner.py``.
"""

# ruff: noqa: F811 -- pytest fixtures (`api`, `team`, ...) are imported

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import col, select

from test_analyze_embeddings import (
    LARGE_SPACE,
    OPENAI_SPACE,
    FakeClient,
    FakeProvider,
    _commit,
    _vector,
)
from test_portal_app import (  # noqa: F401 -- fixtures
    add_local,
    at,
    env,
    github_fake,
    make_repo,
    manual_ctx,
    production_env,
    seed_codegraph,
)
from test_portal_hosts_isolation import _insert_project
from test_portal_identity_routes import audit_log  # noqa: F401 -- fixture
from test_portal_members import be, team  # noqa: F401 -- fixture
from test_portal_notes import api, call  # noqa: F401 -- fixture
from test_portal_runner import (  # noqa: F401 -- fixtures
    portal,
    scan,
    scanner,
    wait_for,
    wait_run,
)
from whygraph.analyze import embeddings
from whygraph.core.context import use_project
from whygraph.db.engine import get_session as project_session
from whygraph.db.models import CommitEmbedding
from whygraph.portal import db as portal_db
from whygraph.portal import search_index
from whygraph.portal.config_layers import save_layer
from whygraph.portal.models import Project, UsageEvent
from whygraph.portal.secrets import LLM_API_KEY, put_secret
from whygraph.services.llm.embedding import make_embedding_client

S = "/api/projects/api/search-index"
REBUILD = S + "/rebuild"
CONFIG = "/api/projects/api/config"
DEFAULTS = "/api/portal/defaults"

OPENAI = {"mode": "semantic", "provider": "openai"}
LARGE = {**OPENAI, "model": "text-embedding-3-large"}
FIELDS = {
    "mode",
    "provider",
    "model",
    "inherited",
    "key",
    "embedded",
    "failed",
    "total",
    "running",
    "last_error",
}
ALL_INHERITED = {"mode": True, "provider": True, "model": True}


# ---------------------------------------------------------------------------
# The fake provider and the module state
# ---------------------------------------------------------------------------


class Gate:
    """Holds the provider call number ``on_call`` until :attr:`release` is set."""

    def __init__(self, wire: FakeProvider, on_call: int = 1) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

        def before(number: int) -> None:
            if number == on_call:
                self.entered.set()
                assert self.release.wait(30), "the test never released the call"

        wire.before_call = before


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A fake provider, fresh sync state and a record of every sync request."""
    wire = FakeProvider()

    def factory(config: Any = None, **overrides: Any) -> FakeClient:
        real = make_embedding_client(config, **overrides)
        return FakeClient(real.provider, real.model, wire)

    monkeypatch.setattr(embeddings, "make_embedding_client", factory)
    # The single-flight map, the errors, the backoff and the cap are module
    # state: start every test with them empty.
    jobs: dict[int, Any] = {}
    monkeypatch.setattr(search_index, "_JOBS", jobs)
    monkeypatch.setattr(search_index, "_LAST_ERROR", {})
    monkeypatch.setattr(search_index, "_FAILED_AT", {})
    monkeypatch.setattr(
        search_index, "_SLOTS", search_index._Slots(search_index.MAX_CONCURRENT)
    )
    requests: list[str] = []
    real_request = search_index.request_sync

    def request_sync(state: Any, project_id: int, *, reason: str, user: Any = None):
        requests.append(reason)
        return real_request(state, project_id, reason=reason, user=user)

    monkeypatch.setattr(search_index, "request_sync", request_sync)
    runs: list[int] = []
    real_run = search_index._run

    def run(state: Any, project_id: int, a_run: Any):
        runs.append(project_id)
        return real_run(state, project_id, a_run)

    monkeypatch.setattr(search_index, "_run", run)
    yield SimpleNamespace(wire=wire, requests=requests, runs=runs)
    # No thread of this test outlives it.
    wire.before_call = lambda number: None
    search_index.stop(list(jobs), wait=10)
    wait_until(lambda: not jobs)


def wait_until(predicate: Any, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


def idle(*project_ids: int) -> None:
    """Wait until no sync of ``project_ids`` is in flight."""
    wait_until(lambda: not any(search_index.running(pid) for pid in project_ids))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def add_commits(
    root: Path, count: int, start: int = 1, *, slug: str = "api", org: str = "acme"
) -> None:
    with use_project(manual_ctx(root, slug, org)), project_session() as session:
        session.add_all([_commit(n) for n in range(start, start + count)])


def embedding_rows(
    root: Path, *, slug: str = "api", org: str = "acme"
) -> list[tuple[str, str, str]]:
    """``(sha, space, status)`` of every stored row, by sha."""
    with use_project(manual_ctx(root, slug, org)), project_session() as session:
        rows = session.exec(
            select(
                CommitEmbedding.sha, CommitEmbedding.model, CommitEmbedding.status
            ).order_by(col(CommitEmbedding.sha))
        ).all()
        return [tuple(row) for row in rows]


def set_layer(t: SimpleNamespace, search: dict | None, *, project: bool = True) -> None:
    """Store ``[search]`` in the project (or the org) layer with no route, so no trigger."""
    with portal_db.get_session() as session:
        save_layer(
            session,
            t.project_id if project else None,
            {} if search is None else {"search": search},
            org_id=t.org_id,
        )
    t.state.contexts.invalidate()


def openai_key(t: SimpleNamespace) -> None:
    with portal_db.get_session() as session:
        put_secret(
            session,
            kind=LLM_API_KEY,
            value="sk-test-key",
            provider="openai",
            org_id=t.org_id,
        )
    t.state.contexts.invalidate()


def ledger() -> list[UsageEvent]:
    with portal_db.get_session() as session:
        rows = session.exec(select(UsageEvent).order_by(UsageEvent.id)).all()
        for row in rows:
            session.expunge(row)
        return list(rows)


def view(t: SimpleNamespace, who: str = "ben") -> dict:
    response = call(t, who, "GET", S)
    assert response.status_code == 200, response.text
    return response.json()


def start(t: SimpleNamespace, reason: str = "scan") -> str:
    return search_index.request_sync(t.state, t.project_id, reason=reason)


def start_project(t: SimpleNamespace, project_id: int) -> str:
    return search_index.request_sync(t.state, project_id, reason="scan")


@pytest.fixture
def acme(api: SimpleNamespace, index: SimpleNamespace) -> Iterator[SimpleNamespace]:
    """``api`` with three commits, an OpenAI key and the fake provider; keyword mode."""
    t = api
    t.state = t.client.app.state.portal
    t.index, t.wire = index, index.wire
    add_commits(t.root, 3)
    openai_key(t)
    yield t
    t.wire.before_call = lambda number: None
    search_index.stop([t.project_id], wait=10)
    idle(t.project_id)


@pytest.fixture
def sem(acme: SimpleNamespace) -> SimpleNamespace:
    """``acme`` whose project layer says semantic on OpenAI; nothing embedded yet."""
    set_layer(acme, OPENAI)
    return acme


# ---------------------------------------------------------------------------
# GET
# ---------------------------------------------------------------------------


def test_get_in_keyword_mode(acme: SimpleNamespace) -> None:
    t = acme
    body = view(t)
    assert body == {
        "mode": "keyword",
        "provider": None,
        "model": None,
        "inherited": ALL_INHERITED,
        "key": "not_needed",
        "embedded": 0,
        "failed": 0,
        "total": 0,  # no provider, so no space to count in
        "running": False,
        "last_error": None,
    }
    # With a stored provider, the counts are those of the space it names.
    set_layer(t, {"provider": "openai"})
    sha = _commit(1).sha
    with use_project(manual_ctx(t.root, "api", "acme")), project_session() as session:
        session.add(
            CommitEmbedding(
                sha=sha,
                model=OPENAI_SPACE,
                dims=8,
                text_hash="h",
                vector=_vector("m", "t").tobytes(),
                status="ok",
                embedded_at="2026-07-30T00:00:00+00:00",
            )
        )
    body = view(t, "eve")  # a viewer reads it too
    assert (body["mode"], body["provider"], body["model"]) == (
        "keyword",
        "openai",
        "text-embedding-3-small",
    )
    assert body["inherited"] == {"mode": True, "provider": False, "model": True}
    assert body["key"] == "not_needed"
    assert (body["embedded"], body["failed"], body["total"]) == (1, 0, 3)
    assert t.wire.calls == [] and t.index.requests == []


def test_get_in_semantic_mode_shows_the_key_and_what_is_inherited(
    api: SimpleNamespace, index: SimpleNamespace
) -> None:
    t = api
    t.state = t.client.app.state.portal
    add_commits(t.root, 3)
    set_layer(t, OPENAI, project=False)  # the org defaults
    body = view(t, "dee")
    assert set(body) == FIELDS
    assert body == {
        "mode": "semantic",
        "provider": "openai",
        "model": "text-embedding-3-small",
        "inherited": ALL_INHERITED,
        "key": "missing",
        "embedded": 0,
        "failed": 0,
        "total": 3,
        "running": False,
        "last_error": None,
    }
    openai_key(t)
    assert view(t)["key"] == "set"
    # The project sets one key of its own: the other two stay inherited.
    set_layer(t, {"model": "text-embedding-3-large"})
    body = view(t)
    assert body["model"] == "text-embedding-3-large"
    assert body["inherited"] == {"mode": True, "provider": True, "model": False}
    # Ollama needs no key, and has no default model.
    set_layer(t, {"provider": "ollama"})
    body = view(t)
    assert (body["provider"], body["model"], body["key"]) == (
        "ollama",
        None,
        "not_needed",
    )
    assert (body["embedded"], body["total"]) == (0, 3)
    # Semantic mode with no provider at all: there is no key to find.
    set_layer(t, None)
    set_layer(t, {"mode": "semantic"}, project=False)
    body = view(t)
    assert (body["provider"], body["model"], body["key"]) == (None, None, "missing")
    assert index.wire.calls == [] and index.requests == []


# ---------------------------------------------------------------------------
# POST /rebuild
# ---------------------------------------------------------------------------


def test_rebuild_guards(acme: SimpleNamespace) -> None:
    t = acme
    # Keyword mode: nothing to update.
    refused = call(t, "ben", "POST", REBUILD)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "search_not_semantic"
    set_layer(t, OPENAI)
    # A contributor and a viewer may not configure; the role comes first.
    for who in ("dee", "eve"):
        forbidden = call(t, who, "POST", REBUILD)
        assert forbidden.status_code == 403, (who, forbidden.text)
        assert forbidden.json()["code"] == "forbidden"
    assert t.index.requests == [] and t.wire.calls == []
    # An org admin is a project admin.
    accepted = call(t, "cy", "POST", REBUILD)
    assert accepted.status_code == 202, accepted.text
    body = accepted.json()
    assert set(body) == FIELDS | {"queued"}
    assert body["queued"] is False and body["mode"] == "semantic"
    idle(t.project_id)
    assert t.index.requests == ["rebuild"]
    assert (view(t)["embedded"], view(t)["total"]) == (3, 3)


def test_a_second_start_while_one_runs_sets_the_rerun_flag(
    sem: SimpleNamespace,
) -> None:
    t = sem
    gate = Gate(t.wire)
    first = call(t, "ben", "POST", REBUILD)
    assert first.status_code == 202 and first.json()["queued"] is False
    assert gate.entered.wait(10)
    add_commits(t.root, 1, start=10)  # after the batch chose its commits
    for _ in range(3):  # the flag is one flag: three requests, one more run
        again = call(t, "ben", "POST", REBUILD)
        assert again.status_code == 202, again.text
        assert again.json()["queued"] is True and again.json()["running"] is True
    assert view(t)["running"] is True
    assert len(t.wire.calls) == 1
    gate.release.set()
    idle(t.project_id)
    assert t.index.runs == [t.project_id] * 2
    assert t.wire.calls == [
        ["change number 3", "change number 2", "change number 1"],
        ["change number 10"],
    ]
    body = view(t)
    assert (body["embedded"], body["failed"], body["total"]) == (4, 0, 4)
    assert body["running"] is False and body["last_error"] is None


def test_rebuild_tries_the_refused_rows_again(sem: SimpleNamespace) -> None:
    t = sem
    t.wire.refuse = lambda text: text.endswith("number 2")
    assert start(t) == search_index.STARTED
    idle(t.project_id)
    body = view(t)
    assert (body["embedded"], body["failed"], body["total"]) == (2, 1, 3)
    assert body["last_error"] == "input_rejected"
    # A scan-started sync skips the refused row; "Update index" tries it.
    calls = len(t.wire.calls)
    assert start(t) == search_index.STARTED
    idle(t.project_id)
    assert len(t.wire.calls) == calls
    t.wire.refuse = lambda text: False
    assert call(t, "ben", "POST", REBUILD).status_code == 202
    idle(t.project_id)
    body = view(t)
    assert (body["embedded"], body["failed"], body["last_error"]) == (3, 0, None)


# ---------------------------------------------------------------------------
# The backoff and last_error
# ---------------------------------------------------------------------------


def test_a_failed_sync_backs_searches_off_and_never_shows_the_provider_text(
    sem: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    t = sem

    def fail(number: int) -> None:
        raise RuntimeError("provider said: SECRET-INTERNAL at http://10.0.0.5/v1")

    t.wire.before_call = fail
    seam = t.state.contexts.get(t.project_id).request_embed_sync
    assert seam is not None
    with caplog.at_level(logging.DEBUG):
        for _ in range(10):  # ten searches that find a commit without a vector
            seam()
            idle(t.project_id)
        response = call(t, "ben", "GET", S)
    assert t.index.requests == ["search"] * 10
    assert t.index.runs == [t.project_id]  # one sync: the other nine were ignored
    assert len(t.wire.calls) == 2  # the batch, and its shortest text as a probe
    assert embedding_rows(t.root) == []  # an outage refuses no commit
    assert response.json()["last_error"] == "unexpected"
    assert response.json()["embedded"] == 0
    assert "SECRET-INTERNAL" not in response.text and "10.0.0.5" not in response.text
    assert "SECRET-INTERNAL" not in caplog.text and "10.0.0.5" not in caplog.text
    # A scan end is not a search: it starts a sync. So does "Update index".
    assert start(t, "scan") == search_index.STARTED
    idle(t.project_id)
    with caplog.at_level(logging.DEBUG):
        accepted = call(t, "ben", "POST", REBUILD)
        assert accepted.status_code == 202, accepted.text
        idle(t.project_id)
    assert len(t.wire.calls) == 6
    assert embedding_rows(t.root) == []
    assert "SECRET-INTERNAL" not in accepted.text
    assert "SECRET-INTERNAL" not in caplog.text
    # The provider works again: a member's rebuild clears the error and the backoff.
    t.wire.before_call = lambda number: None
    assert call(t, "ben", "POST", REBUILD).status_code == 202
    idle(t.project_id)
    assert view(t)["last_error"] is None and view(t)["embedded"] == 3
    add_commits(t.root, 1, start=10)
    seam()
    idle(t.project_id)
    assert view(t)["embedded"] == 4


def test_a_model_the_provider_refuses_is_bad_request_and_refuses_no_commit(
    sem: SimpleNamespace,
) -> None:
    t = sem
    assert start(t) == search_index.STARTED
    idle(t.project_id)
    assert (view(t)["embedded"], view(t)["last_error"]) == (3, None)
    calls = len(t.wire.calls)
    # A model that the provider answers with HTTP 400 for every text.
    add_commits(t.root, 2, start=10)
    set_layer(t, LARGE)
    t.wire.refuse = lambda text: True
    assert start(t) == search_index.STARTED
    idle(t.project_id)
    body = view(t)
    assert body["last_error"] == "bad_request"
    assert (body["embedded"], body["failed"], body["total"]) == (0, 0, 5)
    assert len(t.wire.calls) == calls + 2  # the batch and the probe
    # No commit is marked as refused, and the old space keeps its vectors.
    assert embedding_rows(t.root) == [
        (f"{n:040x}", OPENAI_SPACE, "ok") for n in (1, 2, 3)
    ]
    # It is a failure: the searches back off.
    seam = t.state.contexts.get(t.project_id).request_embed_sync
    seam()
    idle(t.project_id)
    assert len(t.wire.calls) == calls + 2
    # The provider takes the model: the new space fills, the old one goes.
    t.wire.refuse = lambda text: False
    assert call(t, "ben", "POST", REBUILD).status_code == 202
    idle(t.project_id)
    body = view(t)
    assert (body["embedded"], body["failed"], body["last_error"]) == (5, 0, None)
    assert {space for _sha, space, _status in embedding_rows(t.root)} == {LARGE_SPACE}


def test_a_sync_whose_thread_cannot_start_leaves_no_job_behind(
    sem: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t = sem

    class NoThread(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread: SECRET-INTERNAL")

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(search_index.threading, "Thread", NoThread)
        assert start(t) == search_index.SKIPPED
    # Before the fix the job stayed in the map: every later request was
    # "queued" behind a sync that never ran, and a removal waited for it.
    assert search_index.running(t.project_id) is False
    assert search_index._JOBS == {}
    assert search_index.stop([t.project_id], wait=1) is True
    assert "no sync thread" in caplog.text and "RuntimeError" in caplog.text
    assert "SECRET-INTERNAL" not in caplog.text
    assert t.wire.calls == []
    # The next request starts a sync.
    assert start(t) == search_index.STARTED
    idle(t.project_id)
    assert view(t)["embedded"] == 3


def test_a_sync_stops_on_a_spent_budget(
    sem: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = sem
    # A System sync is charged to no member: the project and org budgets cover it.
    asked: list[tuple] = []

    def blocked_scope(org_id: int, project_id: int, user_id: int | None) -> str:
        asked.append((org_id, project_id, user_id))
        return "project"

    with monkeypatch.context() as patch:
        patch.setattr(t.state.budgets, "blocked_scope", blocked_scope)
        assert start(t) == search_index.STARTED
        idle(t.project_id)
    assert t.wire.calls == []
    assert asked == [(t.org_id, t.project_id, None)]
    assert view(t)["last_error"] == "budget"


# ---------------------------------------------------------------------------
# Triggers and attribution
# ---------------------------------------------------------------------------


def test_a_defaults_save_starts_nothing_and_the_first_search_is_system(
    acme: SimpleNamespace,
) -> None:
    t = acme
    saved = call(t, "ben", "PUT", DEFAULTS, json={"config": {"search": OPENAI}})
    assert saved.status_code == 200, saved.text
    # The project inherits semantic mode, and nothing started.
    body = view(t)
    assert body["mode"] == "semantic" and body["inherited"] == ALL_INHERITED
    assert (body["embedded"], body["total"], body["running"]) == (0, 3, False)
    assert t.index.requests == [] and t.index.runs == [] and t.wire.calls == []
    assert t.state.usage_writer.flush() and ledger() == []
    # Its first semantic search asks through the seam: a System sync.
    t.state.contexts.get(t.project_id).request_embed_sync()
    idle(t.project_id)
    assert t.index.requests == ["search"] and len(t.wire.calls) == 1
    assert t.state.usage_writer.flush()
    (usage,) = ledger()
    assert (usage.actor_kind, usage.user_id, usage.actor_label) == (
        "system",
        None,
        "System",
    )
    assert (usage.source, usage.task, usage.subject) == (
        "scan",
        "embed",
        "search-index",
    )
    assert (usage.org_id, usage.project_id) == (t.org_id, t.project_id)
    assert (usage.provider, usage.model_requested, usage.key_scope) == (
        "openai",
        "text-embedding-3-small",
        "org",
    )
    assert usage.input_tokens and usage.cost_source == "estimated"
    assert view(t)["embedded"] == 3


def test_a_project_save_starts_a_sync_charged_to_the_member(
    acme: SimpleNamespace,
) -> None:
    t = acme
    saved = call(t, "cy", "PUT", CONFIG, json={"config": {"search": OPENAI}})
    assert saved.status_code == 200, saved.text
    idle(t.project_id)
    assert t.index.requests == ["save"] and len(t.wire.calls) == 1
    assert t.state.usage_writer.flush()
    (usage,) = ledger()
    assert (usage.actor_kind, usage.user_id) == ("member", t.ids["cy"])
    assert "Cy" in usage.actor_label
    assert (usage.source, usage.task) == ("scan", "embed")
    assert view(t)["embedded"] == 3
    # A save that leaves [search] as it was starts nothing.
    same = call(
        t,
        "cy",
        "PUT",
        CONFIG,
        json={"config": {"search": OPENAI, "chat": {"max_tool_rounds": 9}}},
    )
    assert same.status_code == 200, same.text
    assert t.index.requests == ["save"]
    # A linked project is refused before any of this (test_portal_linked_manage).


def test_three_projects_run_at_most_two_batches_at_a_time(
    acme: SimpleNamespace,
    production_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = acme
    monkeypatch.setattr(embeddings, "BATCH_MAX_TEXTS", 2)
    ids = [t.project_id]  # three commits: two batches
    for slug in ("web", "ops"):
        root = make_repo(production_env.tmp, slug)
        ids.append(_insert_project(t.org_id, slug, slug, root, t.ids["ben"]))
        add_commits(root, 5, slug=slug)  # three batches
    set_layer(t, OPENAI, project=False)  # all three inherit it
    lock = threading.Lock()
    release = threading.Event()
    counts = {"active": 0, "peak": 0}

    def before(number: int) -> None:
        with lock:
            counts["active"] += 1
            counts["peak"] = max(counts["peak"], counts["active"])
        assert release.wait(30)

    def after(number: int) -> None:
        with lock:
            counts["active"] -= 1

    t.wire.before_call, t.wire.after_call = before, after
    try:
        for project_id in ids:
            assert (
                search_index.request_sync(t.state, project_id, reason="scan")
                == search_index.STARTED
            )
        wait_until(lambda: counts["active"] == 2)
        time.sleep(0.6)  # the third waits for a slot: it never reaches the provider
        assert counts == {"active": 2, "peak": 2} and len(t.wire.calls) == 2
        # A sync that waits for a slot is still a running sync.
        assert all(search_index.running(project_id) for project_id in ids)
    finally:
        release.set()
    idle(*ids)
    # Eight batches in all, and never more than two in flight at any moment.
    assert len(t.wire.calls) == 8 and counts == {"active": 0, "peak": 2}
    search_index.stop(ids, wait=5)


def test_a_third_project_gets_a_turn_while_two_long_syncs_run(
    acme: SimpleNamespace,
    production_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = acme
    monkeypatch.setattr(embeddings, "BATCH_MAX_TEXTS", 2)
    add_commits(t.root, 57, start=10)  # sixty commits: thirty batches
    long_ids = [t.project_id]
    root = make_repo(production_env.tmp, "web")
    long_ids.append(_insert_project(t.org_id, "web", "web", root, t.ids["ben"]))
    add_commits(root, 60, slug="web")
    small_root = make_repo(production_env.tmp, "ops")
    small = _insert_project(t.org_id, "ops", "ops", small_root, t.ids["ben"])
    add_commits(small_root, 2, slug="ops")  # one batch
    set_layer(t, OPENAI, project=False)
    lock = threading.Lock()
    counts = {"active": 0, "peak": 0}
    long_threads = {f"search-index-{project_id}" for project_id in long_ids}

    def before(number: int) -> None:
        with lock:
            counts["active"] += 1
            counts["peak"] = max(counts["peak"], counts["active"])
        if threading.current_thread().name in long_threads:
            time.sleep(0.05)  # thirty batches: a sync of 1.5 s or more

    def after(number: int) -> None:
        with lock:
            counts["active"] -= 1

    t.wire.before_call, t.wire.after_call = before, after
    try:
        for project_id in long_ids:
            assert start_project(t, project_id) == search_index.STARTED
        wait_until(lambda: len(t.wire.calls) >= 2)  # both hold a slot
        assert start_project(t, small) == search_index.STARTED
        idle(small)
        # The small sync is complete while both long ones still run: a slot
        # is held for one batch, and it goes to the sync that waited longest.
        assert all(search_index.running(project_id) for project_id in long_ids)
        assert len(embedding_rows(small_root, slug="ops")) == 2
    finally:
        search_index.stop(long_ids, wait=10)
    idle(*long_ids, small)
    assert counts["peak"] <= search_index.MAX_CONCURRENT


# ---------------------------------------------------------------------------
# Removal, a model change and a switch to keyword during a sync
# ---------------------------------------------------------------------------


@pytest.fixture
def batches_of_two(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two commits a batch, so a sync of a few commits has several."""
    monkeypatch.setattr(embeddings, "BATCH_MAX_TEXTS", 2)


def test_a_removal_during_a_sync_succeeds_and_the_sync_writes_no_more(
    sem: SimpleNamespace, batches_of_two: None
) -> None:
    t = sem
    add_commits(t.root, 3, start=10)  # six commits: three batches
    gate = Gate(t.wire)
    assert start(t) == search_index.STARTED
    assert gate.entered.wait(10)
    timer = threading.Timer(0.4, gate.release.set)
    timer.start()
    began = time.monotonic()
    removed = call(
        t, "ben", "DELETE", "/api/projects/api", json={"confirm_name": "Acme API"}
    )
    took = time.monotonic() - began
    timer.join()
    assert removed.status_code == 200, removed.text
    assert 0.3 < took < t.state.runner.org_delete_wait
    idle(t.project_id)
    assert len(t.wire.calls) == 1  # the batch in flight ended; no other began
    assert len(embedding_rows(t.root)) == 2
    # Nothing starts for the removed project afterwards either.
    assert start(t) in (search_index.STARTED, search_index.SKIPPED)
    idle(t.project_id)
    assert len(t.wire.calls) == 1 and len(embedding_rows(t.root)) == 2


def test_an_org_deletion_during_a_sync_succeeds_and_the_sync_writes_no_more(
    sem: SimpleNamespace, batches_of_two: None
) -> None:
    t = sem
    add_commits(t.root, 3, start=10)
    gate = Gate(t.wire)
    assert start(t) == search_index.STARTED
    assert gate.entered.wait(10)
    timer = threading.Timer(0.4, gate.release.set)
    timer.start()
    began = time.monotonic()
    be(t, "ben")
    deleted = t.client.request(
        "DELETE", at("acme") + "/api/org", json={"confirm_slug": "acme"}
    )
    took = time.monotonic() - began
    timer.join()
    assert deleted.status_code == 200, deleted.text
    assert took < t.state.runner.org_delete_wait
    idle(t.project_id)
    assert len(t.wire.calls) == 1  # the batch in flight ended; no other began
    # A soft delete keeps the history: only the first batch is in it.
    assert len(embedding_rows(t.root)) == 2


def test_a_model_change_during_a_sync_gives_one_rerun_in_the_new_space(
    sem: SimpleNamespace, batches_of_two: None
) -> None:
    t = sem
    add_commits(t.root, 1, start=10)  # four commits: two batches
    gate = Gate(t.wire)
    assert start(t) == search_index.STARTED
    assert gate.entered.wait(10)
    saved = call(t, "ben", "PUT", CONFIG, json={"config": {"search": LARGE}})
    assert saved.status_code == 200, saved.text
    assert search_index.running(t.project_id)
    gate.release.set()
    idle(t.project_id)
    assert t.index.requests == ["scan", "save"]
    assert t.index.runs == [t.project_id] * 2  # the sync, then one rerun
    # One batch in the old space, then the whole branch in the new one.
    assert [len(texts) for texts in t.wire.calls] == [2, 2, 2]
    rows = embedding_rows(t.root)
    assert len(rows) == 4
    assert {space for _, space, _ in rows} == {LARGE_SPACE}
    body = view(t)
    assert (body["model"], body["embedded"], body["total"]) == (
        "text-embedding-3-large",
        4,
        4,
    )
    assert body["last_error"] is None
    # The rerun was the member's save: the first batch System, the rest Ben's.
    assert t.state.usage_writer.flush()
    assert [(u.actor_kind, u.user_id) for u in ledger()] == [
        ("system", None),
        ("member", t.ids["ben"]),
        ("member", t.ids["ben"]),
    ]


def test_a_switch_to_keyword_during_a_sync_makes_no_more_calls(
    sem: SimpleNamespace, batches_of_two: None
) -> None:
    t = sem
    add_commits(t.root, 1, start=10)
    gate = Gate(t.wire)
    assert start(t) == search_index.STARTED
    assert gate.entered.wait(10)
    saved = call(
        t,
        "ben",
        "PUT",
        CONFIG,
        json={"config": {"search": {"mode": "keyword", "provider": "openai"}}},
    )
    assert saved.status_code == 200, saved.text  # it did not wait for the batch
    gate.release.set()
    idle(t.project_id)
    assert len(t.wire.calls) == 1 and t.index.runs == [t.project_id]
    # The vectors of the batch in flight stay, for the next switch back.
    rows = embedding_rows(t.root)
    assert len(rows) == 2 and {space for _, space, _ in rows} == {OPENAI_SPACE}
    body = view(t)
    assert (body["mode"], body["embedded"], body["total"]) == ("keyword", 2, 4)
    assert body["running"] is False and body["last_error"] is None
    # In keyword mode nothing starts a sync.
    assert start(t) == search_index.SKIPPED
    assert start(t, "rebuild") == search_index.SKIPPED
    # Back to semantic: the stored vectors are reused, only the rest is sent.
    assert (
        call(t, "ben", "PUT", CONFIG, json={"config": {"search": OPENAI}}).status_code
        == 200
    )
    idle(t.project_id)
    assert [len(texts) for texts in t.wire.calls] == [2, 2]
    assert view(t)["embedded"] == 4


def test_stop_ends_a_sync_that_waits_for_nothing(sem: SimpleNamespace) -> None:
    t = sem
    assert search_index.stop([t.project_id, 999_999]) is True  # nothing runs
    assert search_index.running(t.project_id) is False
    with pytest.raises(ValueError, match="unknown sync reason"):
        search_index.request_sync(t.state, t.project_id, reason="nightly")
    assert search_index.request_sync(t.state, 999_999, reason="scan") == "skipped"


# ---------------------------------------------------------------------------
# The scan end, with the fake scanner (local mode)
# ---------------------------------------------------------------------------


def test_the_first_scan_starts_no_sync_and_the_next_hook_scan_does(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    index: SimpleNamespace,
) -> None:
    saved = portal.put(
        DEFAULTS,
        json={"config": {"search": OPENAI}, "secrets": {"llm": {"openai": "sk-test"}}},
    )
    assert saved.status_code == 200, saved.text
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    add_local(portal, root)
    # Hold the first scan, so the commits are there before it ends.
    scanner.hold.touch()
    init = portal.post("/api/projects/demo/init", json={"agents": []})
    assert init.status_code == 200, init.text
    add_commits(root, 3, slug="demo", org="local")
    scanner.hold.unlink()
    first = wait_run(portal, "demo", init.json()["initial_run_id"])
    assert (first["status"], first["trigger"]) == ("ok", "initial")
    with portal_db.get_session() as session:
        project_id = session.exec(
            select(Project.id).where(Project.slug == "demo")
        ).one()
    body = portal.get("/api/projects/demo/search-index").json()
    assert (body["mode"], body["embedded"], body["total"]) == ("semantic", 0, 3)
    # The project inherits semantic mode, and its first scan asked for nothing.
    assert index.requests == [] and index.wire.calls == []

    hook = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))
    assert (hook["status"], hook["trigger"]) == ("ok", "hook")
    assert index.requests == ["scan"]
    idle(project_id)
    assert len(index.wire.calls) == 1
    state = portal.app.state.portal
    assert state.usage_writer.flush()
    (usage,) = ledger()
    assert (usage.actor_kind, usage.user_id, usage.actor_label) == (
        "system",
        None,
        "System",
    )
    assert (usage.source, usage.task, usage.scan_run_id) == ("scan", "embed", None)
    body = portal.get("/api/projects/demo/search-index").json()
    assert (body["embedded"], body["running"], body["last_error"]) == (3, False, None)
