"""The Suggest notes card over REST (plan 72 sections 6.6 and 7.2, tests 11.1).

``GET`` / ``POST /api/projects/{slug}/note-suggestions`` through a production
portal with four roles on one project (Ben the org owner, Cy an org admin,
Dee a member and Eve a viewer by grant). The model is a stub completion
client that answers from a queue (no network, no spend): the usage ledger,
the run rows, the audit log and the notes are real. The one source is a
committed ``CONTRIBUTING.md`` and one commit row, so the whole path from
collection to the written note runs.

The collection, the checks and the caps have their own tests
(``test_note_candidates.py``, ``test_note_suggestions.py``, and the writer in
``test_mcp_notes.py``). The linked refusal is in ``test_portal_linked_manage.py``'s
``REFUSED`` table; the route inventories are in ``test_portal_app.py`` and
``test_portal_tenancy.py``.
"""

# ruff: noqa: F811 -- pytest fixtures (`api`, `team`, ...) are imported

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from sqlmodel import col, select

from test_chat_tools import (  # noqa: F401 -- fixtures
    _notes_project,
    _result,
    note_project,
    notes_registry,
)
from test_mcp_notes import PROJECT, _confirmed
from test_portal_agent_hooks import (  # noqa: F401 -- fixtures
    SESSION,
    context_of,
    hooked,
    post,
    ready,
)
from test_portal_app import (  # noqa: F401 -- fixtures
    at,
    client,
    env,
    github_fake,
    manual_ctx,
    production_env,
)
from test_portal_identity_routes import audit_log, create_org, events  # noqa: F401
from test_portal_members import be, team, with_roles  # noqa: F401 -- fixture
from test_portal_notes import api, call  # noqa: F401 -- fixture
from test_portal_purpose import commit_file, ledger, org_key
from test_portal_v1 import call as v1_call
from test_portal_v1 import seed_notes, v1  # noqa: F401 -- fixture
from whygraph.core.context import use_project
from whygraph.db.engine import get_session as project_session
from whygraph.db.models import Commit, ProjectNote, PullRequest
from whygraph.db.models.note_suggest_run import NoteSuggestRun
from whygraph.db.models.note_suggestion import NoteSuggestion
from whygraph.mcp import notes
from whygraph.portal import db as portal_db
from whygraph.portal import suggest_routes
from whygraph.portal.models import Project
from whygraph.portal.secrets import LLM_API_KEY, put_secret
from whygraph.services.git.credentials import github_git_host
from whygraph.services.llm import (
    CompletionRequest,
    CompletionResponse,
    LlmClient,
    LlmClientFactory,
    LlmError,
)

P = "/api/projects/api/note-suggestions"
NOTES = "/api/projects/api/notes"

GUIDE = (
    "# Generated files\n\n"
    "Never edit generated files by hand because the build overwrites them every night.\n"
)
QUOTE = "Never edit generated files by hand because the build overwrites them"
RULE = {
    "from": ["c1"],
    "kind": "constraint",
    "anchor": "(project)",
    "body": "Do not edit generated files by hand. The build overwrites them.",
    "quote": QUOTE,
    "quote_from": "c1",
}
EXTRACT = json.dumps({"rules": [RULE]})
JUDGE = json.dumps({"verdicts": [{"id": "r1", "stated": "no", "contradicted": False}]})
EMPTY = json.dumps({"rules": []})


# ---------------------------------------------------------------------------
# The stub model
# ---------------------------------------------------------------------------


class _Client(LlmClient):
    """Every client the factory makes: records the request, answers from a queue."""

    provider = "stub"
    calls: list[CompletionRequest] = []
    made: list[tuple[str, str]] = []
    answers: list[str] = []
    served: str | None = None
    error: Exception | None = None
    during: Callable[[], None] | None = None

    def __init__(self, provider: str, model: str) -> None:
        super().__init__(model=model)
        self.provider = provider

    @classmethod
    def from_config(cls, config: Any, **overrides: Any) -> "_Client":
        raise NotImplementedError

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        type(self).calls.append(request)
        if type(self).during is not None:
            type(self).during()
        if type(self).error is not None:
            raise type(self).error
        return CompletionResponse(
            text=type(self).answers.pop(0),
            model=type(self).served or self.model,
            provider=self.provider,
            input_tokens=6000,
            output_tokens=120,
            finish_reason="stop",
        )


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> type[_Client]:
    """Route every completion through :class:`_Client` (fresh per test)."""

    def make(self, provider: str, *, model: str | None = None, **kw: Any) -> LlmClient:
        _Client.made.append((provider, model or "default-model"))
        return _Client(provider, model or "default-model")

    monkeypatch.setattr(LlmClientFactory, "make", make)
    monkeypatch.setattr(_Client, "calls", [])
    monkeypatch.setattr(_Client, "made", [])
    monkeypatch.setattr(_Client, "answers", [EXTRACT, JUDGE])
    monkeypatch.setattr(_Client, "served", None)
    monkeypatch.setattr(_Client, "error", None)
    monkeypatch.setattr(_Client, "during", None)
    monkeypatch.setattr(suggest_routes, "_RUNNING", set())
    monkeypatch.setattr(
        suggest_routes,
        "_SLOTS",
        threading.BoundedSemaphore(suggest_routes.MAX_CONCURRENT),
    )
    return _Client


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def add_commit(root: Path, org: str = "acme") -> None:
    """One default-branch commit row, so that the project has reach."""
    with use_project(manual_ctx(root, "api", org)), project_session() as session:
        session.add(
            Commit(
                sha="a" * 40,
                parent_shas="[]",
                author_name="Dev One",
                author_email="dev@example.com",
                authored_at="2026-12-01T00:00:00+00:00",
                committed_at="2026-12-01T00:00:00+00:00",
                subject="change",
                body="",
                files_changed=1,
                insertions=1,
                deletions=0,
                scanned_at="2026-12-01T00:00:00+00:00",
                on_default_branch=1,
            )
        )
        session.commit()


def runs(root: Path, org: str = "acme") -> list[NoteSuggestRun]:
    with use_project(manual_ctx(root, "api", org)), project_session() as session:
        rows = session.exec(
            select(NoteSuggestRun).order_by(col(NoteSuggestRun.id))
        ).all()
        for row in rows:
            session.expunge(row)
        return list(rows)


def add_runs(root: Path, count: int, **values: Any) -> None:
    with use_project(manual_ctx(root, "api", "acme")), project_session() as session:
        for _ in range(count):
            row = {
                "requested_by": "someone",
                "started_at": "2026-10-31T00:00:00+00:00",
                "finished_at": "2026-10-31T00:00:01+00:00",
                "status": "failed",
                "error_code": "provider_error",
            }
            row.update(values)
            session.add(NoteSuggestRun(**row))
        session.commit()


def note_rows(root: Path) -> list[ProjectNote]:
    with use_project(manual_ctx(root, "api", "acme")), project_session() as session:
        rows = session.exec(select(ProjectNote).order_by(col(ProjectNote.id))).all()
        for row in rows:
            session.expunge(row)
        return list(rows)


def audits(log: pytest.LogCaptureFixture, event: str) -> list[dict]:
    return [e for e in events(log) if e["event"] == event]


def seed_suggested(
    root: Path,
    count: int = 1,
    *,
    ref: str | None = None,
    status: str = "proposed",
    kind: str = "constraint",
    anchor_path: str | None = None,
    org: str = "acme",
) -> list[int]:
    """Raw suggested notes with an evidence row (the quote is :data:`QUOTE`)."""
    ids = []
    with use_project(manual_ctx(root, "api", org)), project_session() as session:
        for n in range(count):
            note = ProjectNote(
                kind=kind,
                body=f"Suggested rule number {n}.",
                status=status,
                anchor_kind="path" if anchor_path else "project",
                anchor_path=anchor_path,
                source="analysis",
                origin="suggest:1",
                proposed_by="someone",
                proposed_at="2026-12-01T00:00:00+00:00",
                **(
                    {
                        "confirmed_by": "other",
                        "confirmed_at": "2026-12-02T00:00:00+00:00",
                    }
                    if status == "confirmed"
                    else {}
                ),
            )
            session.add(note)
            session.flush()
            session.add(
                NoteSuggestion(
                    note_id=int(note.id or 0),
                    run_id=1,
                    quote=QUOTE,
                    ref=ref,
                    path="CONTRIBUTING.md" if ref is None else None,
                    score=1.0,
                    fingerprints="[]",
                )
            )
            ids.append(int(note.id or 0))
        session.commit()
    return ids


def suggest(t: SimpleNamespace, who: str = "ben") -> Any:
    return call(t, who, "POST", P)


@pytest.fixture
def acme(api: SimpleNamespace, model: type[_Client]) -> SimpleNamespace:
    """``api`` with a rule document, one commit and an org key: ready to suggest."""
    t = api
    commit_file(t.root, "CONTRIBUTING.md", GUIDE)
    add_commit(t.root)
    t.state = t.client.app.state.portal
    org_key(t.org_id, t.state)
    t.model = model
    return t


# ---------------------------------------------------------------------------
# Guards: role, budget, key, throttle
# ---------------------------------------------------------------------------


def test_a_viewer_and_a_contributor_cannot_suggest(acme: SimpleNamespace) -> None:
    t = acme
    for who in ("eve", "dee"):
        refused = suggest(t, who)
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "forbidden"
        state = call(t, who, "GET", P)
        assert state.status_code == 200, state.text
        assert state.json()["can_suggest"] is False
    assert call(t, "ben", "GET", P).json()["can_suggest"] is True
    assert t.model.calls == [] and runs(t.root) == []


def test_the_estimate_hides_its_cost_without_project_usage(
    acme: SimpleNamespace,
) -> None:
    t = acme
    admin = call(t, "cy", "GET", P).json()["estimate"]
    assert admin["tokens"]["input"] == 95_000 and admin["tokens"]["output"] == 15_000
    assert admin["missing_key"] is None and "cost_hidden" not in admin
    viewer = call(t, "eve", "GET", P).json()["estimate"]
    assert viewer["cost"] is None and viewer["tokens"] is None
    assert viewer["cost_hidden"] is True and viewer["model"] == admin["model"]


def test_no_key_is_409_no_llm_key_and_writes_nothing(
    api: SimpleNamespace, model: type[_Client]
) -> None:
    t = api
    commit_file(t.root, "CONTRIBUTING.md", GUIDE)
    add_commit(t.root)
    assert call(t, "ben", "GET", P).json()["estimate"]["missing_key"] == "anthropic"
    refused = suggest(t)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "no_llm_key"
    assert model.calls == [] and runs(t.root) == []


@pytest.mark.parametrize("where", ["context", "sink"])
def test_a_blocked_budget_refuses_with_no_call_and_a_blocked_row(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    t = acme
    if where == "context":
        monkeypatch.setattr(t.state.budgets, "blocked_scope", lambda *a, **k: "project")
    else:
        monkeypatch.setattr(suggest_routes, "usage_blocked", lambda: "project")
    refused = suggest(t)
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "budget_exceeded"
    assert refused.json()["scope"] == "project"
    assert t.model.calls == []
    (row,) = runs(t.root)
    assert (row.status, row.error_code) == ("blocked", "budget_exceeded")
    assert row.requested_by == t.uids["ben"] and row.tokens_in is None
    assert ledger() == []


def test_the_throttle_counts_per_member(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = acme
    monkeypatch.setattr(suggest_routes, "USER_LIMIT", 2)
    assert suggest(t).status_code == 200
    assert suggest(t).json()["unchanged"] is True
    refused = suggest(t)
    assert refused.status_code == 429 and refused.json()["code"] == "throttled"
    assert len(t.model.calls) == 2


def test_ten_waiting_suggestions_block_a_run_with_no_call_or_row(
    acme: SimpleNamespace,
) -> None:
    t = acme
    seed_suggested(t.root, 10)
    assert call(t, "ben", "GET", P).json()["pending"] == 10
    refused = suggest(t)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "suggestions_pending"
    assert t.model.calls == [] and runs(t.root) == []


# ---------------------------------------------------------------------------
# A run: the notes, the run row, the usage rows, the audit
# ---------------------------------------------------------------------------


def test_a_run_proposes_a_note_and_stores_the_run_usage_and_audit(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    state = call(t, "ben", "GET", P).json()
    assert state == {
        "running": False,
        "pending": 0,
        "can_suggest": True,
        "has_github_data": False,
        "stale_prs": 0,
        "estimate": state["estimate"],
        "last_run": None,
    }
    made = suggest(t)
    assert made.status_code == 200, made.text
    body = made.json()
    assert body["unchanged"] is False and body["running"] is False
    assert body["pending"] == 1
    last = body["last_run"]
    assert last["status"] == "ok" and last["proposed"] == 1
    assert last["sources"] == {"doc": ["CONTRIBUTING.md"]}
    assert (last["tokens_in"], last["tokens_out"]) == (12_000, 240)
    assert last["instructions_cut"] is False and last["error_code"] is None
    assert last["provider"] == "anthropic" and last["cost_usd"] is not None
    assert set(last) == {
        "id",
        "status",
        "proposed",
        "finished_at",
        "provider",
        "model",
        "tokens_in",
        "tokens_out",
        "sources",
        "instructions_cut",
        "error_code",
        "cost_usd",
    }
    # Two calls, never retried.
    assert len(t.model.calls) == 2
    assert all(request.max_retries == 0 for request in t.model.calls)
    (row,) = runs(t.root)
    assert (row.status, row.proposed, row.error_code) == ("ok", 1, None)
    assert row.prompt_version and row.input_bytes and row.requested_by == t.uids["ben"]
    assert row.provider == "anthropic" and row.read_sources
    (note,) = note_rows(t.root)[-1:]
    assert (note.kind, note.status, note.source) == (
        "constraint",
        "proposed",
        "analysis",
    )
    assert note.origin == f"suggest:{row.id}" and note.proposed_by == t.uids["ben"]
    # The usage ledger: both calls, charged to Ben from the Explorer.
    assert t.state.usage_writer.flush()
    usage = ledger()
    assert [u.subject for u in usage] == ["note-suggestions"] * 2
    assert {(u.task, u.source, u.user_id) for u in usage} == {
        ("analyze", "explorer", t.ids["ben"])
    }
    # The audit: ids, enums and counts only.
    (event,) = audits(audit_log, "notes_suggested")
    assert (event["run_id"], event["status"], event["count"]) == (row.id, "ok", 1)
    assert (event["tokens_in"], event["tokens_out"]) == (12_000, 240)
    assert event["model"] == row.model and event["project"] == "api"
    dumped = json.dumps(events(audit_log))
    assert "generated files" not in dumped.lower() and QUOTE not in dumped


def test_nothing_unread_is_unchanged_with_no_call_row_or_usage(
    acme: SimpleNamespace,
) -> None:
    t = acme
    t.model.served = "a-dated-model-id"  # the served name never counts
    assert suggest(t).json()["unchanged"] is False
    assert t.state.usage_writer.flush()
    again = suggest(t)
    assert again.status_code == 200, again.text
    assert again.json()["unchanged"] is True
    assert len(t.model.calls) == 2 and len(runs(t.root)) == 1
    assert t.state.usage_writer.flush()
    assert len(ledger()) == 2
    (row,) = runs(t.root)
    assert row.model != "a-dated-model-id"


def test_a_rejected_suggestion_does_not_come_back_with_another_model(
    acme: SimpleNamespace,
) -> None:
    t = acme
    assert suggest(t).status_code == 200
    nid = note_rows(t.root)[-1].id
    retired = call(
        t, "ben", "POST", f"{NOTES}/{nid}/retire", json={"reason": "rejected"}
    )
    assert retired.status_code == 200, retired.text
    with use_project(manual_ctx(t.root, "api", "acme")):
        assert notes.pending_suggestions() == 0
    # Another model: the read list is empty for it, the used list is not.
    add_runs(t.root, 1, status="ok", provider="x", model="y", prompt_version=1)
    again = suggest(t)
    assert again.json()["unchanged"] is True and len(t.model.calls) == 2


def test_too_little_input_is_422_with_no_call_and_a_no_input_row(
    api: SimpleNamespace, model: type[_Client]
) -> None:
    t = api  # sample.py only: no rule document, no pull request
    org_key(t.org_id, t.client.app.state.portal)
    refused = suggest(t)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "suggest_no_input"
    assert model.calls == []
    (row,) = runs(t.root)
    assert (row.status, row.error_code, row.proposed) == (
        "no_input",
        "suggest_no_input",
        0,
    )
    assert note_rows(t.root) == []


def test_an_unusable_extract_answer_is_502_and_a_failed_row_with_its_tokens(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    t.model.answers = ["sorry, no"]
    refused = suggest(t)
    assert refused.status_code == 502, refused.text
    assert refused.json()["code"] == "suggest_invalid"
    assert len(t.model.calls) == 1
    (row,) = runs(t.root)
    assert (row.status, row.error_code) == ("failed", "suggest_invalid")
    assert (row.tokens_in, row.tokens_out) == (6000, 120)
    assert note_rows(t.root) == []
    (event,) = audits(audit_log, "notes_suggested")
    assert (event["run_id"], event["status"], event["count"]) == (row.id, "failed", 0)
    assert t.state.usage_writer.flush() and len(ledger()) == 1
    # A failed run marks nothing as read: the next run reads the same text.
    t.model.answers = [EXTRACT, JUDGE]
    assert suggest(t).json()["unchanged"] is False


def test_an_unusable_judge_answer_adds_up_both_calls(acme: SimpleNamespace) -> None:
    t = acme
    t.model.answers = [EXTRACT, "not json"]
    refused = suggest(t)
    assert refused.json()["code"] == "suggest_invalid"
    (row,) = runs(t.root)
    assert (row.status, row.tokens_in, row.tokens_out) == ("failed", 12_000, 240)
    assert note_rows(t.root) == []


def test_a_provider_failure_is_502_provider_error_and_a_failed_row(
    acme: SimpleNamespace,
) -> None:
    t = acme
    t.model.error = LlmError("upstream said no")
    refused = suggest(t)
    assert refused.status_code == 502, refused.text
    assert refused.json()["code"] == "provider_error"
    assert "upstream said no" not in refused.text
    (row,) = runs(t.root)
    assert (row.status, row.error_code) == ("failed", "provider_error")
    assert row.provider == "anthropic" and row.tokens_in is None


def test_no_rule_makes_an_ok_run_with_no_judge_call(acme: SimpleNamespace) -> None:
    t = acme
    t.model.answers = [EMPTY]
    made = suggest(t)
    assert made.status_code == 200, made.text
    assert made.json()["unchanged"] is False and made.json()["pending"] == 0
    assert len(t.model.calls) == 1
    (row,) = runs(t.root)
    assert (row.status, row.proposed, row.tokens_in) == ("ok", 0, 6000)
    assert suggest(t).json()["unchanged"] is True
    assert len(t.model.calls) == 1


def test_a_budget_stop_between_the_calls_keeps_the_first_calls_tokens(
    acme: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    audit_log: pytest.LogCaptureFixture,
) -> None:
    t = acme
    answers = iter([None, "project"])
    monkeypatch.setattr(suggest_routes, "usage_blocked", lambda: next(answers))
    refused = suggest(t)
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "budget_exceeded"
    assert len(t.model.calls) == 1
    (row,) = runs(t.root)
    assert (row.status, row.tokens_in, row.tokens_out) == ("blocked", 6000, 120)
    (event,) = audits(audit_log, "notes_suggested")
    assert (event["status"], event["tokens_in"], event["run_id"]) == (
        "blocked",
        6000,
        row.id,
    )
    assert note_rows(t.root) == []


# ---------------------------------------------------------------------------
# Single-flight, the cap
# ---------------------------------------------------------------------------


def test_a_second_request_while_one_runs_is_409_and_removal_is_refused(
    acme: SimpleNamespace,
) -> None:
    t = acme
    seen: dict[str, Any] = {}

    def during() -> None:
        seen["again"] = t.client.post(at("acme") + P)
        seen["get"] = t.client.get(at("acme") + P)
        seen["remove"] = t.client.request(
            "DELETE",
            at("acme") + "/api/projects/api",
            json={"confirm_name": "Acme API"},
        )

    be(t, "ben")
    t.model.during = during
    made = t.client.post(at("acme") + P)
    assert made.status_code == 200, made.text
    assert seen["again"].status_code == 409
    assert seen["again"].json()["code"] == "suggest_in_progress"
    assert seen["get"].json()["running"] is True
    assert seen["remove"].status_code == 409, seen["remove"].text
    with portal_db.get_session() as session:
        assert session.get(Project, t.project_id) is not None
    assert call(t, "ben", "GET", P).json()["running"] is False
    assert not t.state.runner._requesting.get(t.project_id)


def test_single_flight_is_by_project_id_not_slug(acme: SimpleNamespace) -> None:
    t = acme
    suggest_routes._RUNNING.add(t.project_id)
    busy = suggest(t)
    assert busy.status_code == 409 and busy.json()["code"] == "suggest_in_progress"
    assert runs(t.root) == []


def test_the_portal_wide_cap_refuses_after_a_short_wait(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = acme
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(suggest_routes, "_SLOTS", slots)
    monkeypatch.setattr(suggest_routes, "SLOT_WAIT_SEC", 0.01)
    refused = suggest(t)
    assert refused.status_code == 409 and refused.json()["code"] == "busy"
    assert t.model.calls == [] and runs(t.root) == []
    assert suggest_routes.is_running(t.project_id) is False


# ---------------------------------------------------------------------------
# GET details and the prune
# ---------------------------------------------------------------------------


def test_stale_prs_count_merged_pull_requests_waiting_for_a_scan(
    acme: SimpleNamespace,
) -> None:
    t = acme

    def pr(number: int, **values: Any) -> PullRequest:
        base = dict(
            number=number,
            title=f"PR {number}",
            body="",
            state="closed",
            created_at="2026-11-01T00:00:00+00:00",
            updated_at="2026-11-02T00:00:00+00:00",
            merged_at="2026-11-02T00:00:00+00:00",
            head_sha="c" * 40,
            base_ref="main",
            author="alice",
            html_url=f"https://example.com/pull/{number}",
            labels="[]",
            fetched_at="2026-11-03T00:00:00+00:00",
            author_trusted=1,
        )
        base.update(values)
        return PullRequest(**base)

    with use_project(manual_ctx(t.root, "api", "acme")), project_session() as session:
        session.add(pr(1))  # fine
        session.add(pr(2, author_trusted=None))  # no trust yet
        session.add(pr(3, review_threads_total=2, review_threads_synced=0))
        session.add(pr(4, review_threads_total=2, review_threads_synced=2))
        session.add(pr(5, merged_at=None, author_trusted=None))  # not merged
        session.commit()
    state = call(t, "ben", "GET", P).json()
    assert state["has_github_data"] is True and state["stale_prs"] == 2


def test_ok_rows_survive_the_prune_and_the_others_are_kept_to_fifty(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = acme
    assert suggest(t).status_code == 200
    add_runs(t.root, 60)
    monkeypatch.setattr(suggest_routes, "usage_blocked", lambda: "org")
    assert suggest(t).status_code == 403  # a written row prunes
    kept = runs(t.root)
    assert [r.status for r in kept].count("ok") == 1
    assert len(kept) == suggest_routes.RUNS_KEPT + 1


# ---------------------------------------------------------------------------
# Evidence: only on the Notes page's three answers
# ---------------------------------------------------------------------------


def test_evidence_has_a_url_for_a_pull_request_and_a_commit(
    acme: SimpleNamespace,
) -> None:
    t = acme
    sha = "b" * 40
    with use_project(manual_ctx(t.root, "api", "acme")), project_session() as session:
        session.add(
            PullRequest(
                number=7,
                title="PR 7",
                body="",
                state="closed",
                created_at="2026-11-01T00:00:00+00:00",
                updated_at="2026-11-02T00:00:00+00:00",
                merged_at="2026-11-02T00:00:00+00:00",
                head_sha="c" * 40,
                base_ref="main",
                author="alice",
                html_url="https://example.com/pull/7",
                labels="[]",
                fetched_at="2026-11-03T00:00:00+00:00",
            )
        )
        session.commit()
    pr_id, commit_id, doc_id, plain = (
        *seed_suggested(t.root, 1, ref="#7"),
        *seed_suggested(t.root, 1, ref=sha),
        *seed_suggested(t.root, 1, ref=None, anchor_path="sample.py"),
        *[_confirmed_plain(t)],
    )
    # No GitHub name yet: a commit has no URL.
    listed = {n["id"]: n for n in call(t, "ben", "GET", NOTES).json()}
    assert listed[pr_id]["evidence"] == {
        "quote": QUOTE,
        "ref": "#7",
        "path": None,
        "run_id": 1,
        "url": "https://example.com/pull/7",
    }
    assert listed[commit_id]["evidence"]["url"] is None
    assert listed[doc_id]["evidence"]["url"] is None
    assert listed[doc_id]["evidence"]["path"] == "CONTRIBUTING.md"
    assert listed[plain]["evidence"] is None
    # A GitHub project: the commit URL.
    with portal_db.get_session() as session:
        row = session.get(Project, t.project_id)
        row.github_repo_id = 70
        row.remote_url = "https://github.com/acme/api"
        session.commit()
    one = call(t, "ben", "GET", f"{NOTES}/{commit_id}").json()
    host = github_git_host().url  # the portal's GitHub web root
    assert one["evidence"]["url"] == f"{host}/acme/api/commit/{sha}"
    target = call(
        t,
        "ben",
        "GET",
        f"{NOTES}/for-target",
        params={"path": "sample.py", "line_start": 1, "line_end": 2},
    )
    assert target.status_code == 200, target.text
    assert {n["id"]: n["evidence"] is not None for n in target.json()}[doc_id] is True
    # The other answers never carry it.
    confirmed = call(t, "ben", "POST", f"{NOTES}/{pr_id}/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    assert "evidence" not in confirmed.json() and QUOTE not in confirmed.text
    assert QUOTE not in call(t, "ben", "GET", f"{NOTES}/summary").text


def _confirmed_plain(t: SimpleNamespace) -> int:
    (nid,) = seed_suggested(t.root, 1, kind="decision", status="confirmed")
    with use_project(manual_ctx(t.root, "api", "acme")), project_session() as session:
        session.exec(  # type: ignore[call-overload]
            NoteSuggestion.__table__.delete().where(col(NoteSuggestion.note_id) == nid)
        )
        session.commit()
    return nid


def test_no_model_facing_surface_carries_a_quote(note_project: SimpleNamespace) -> None:
    """MCP notes, their rendered lines and Chat's ``find_notes`` never show it."""
    nid = _confirmed(PROJECT, "Never edit generated files by hand.")
    with project_session() as session:
        session.add(
            NoteSuggestion(
                note_id=nid, run_id=1, quote=QUOTE, ref="#1", path=None,
                score=1.0, fingerprints="[]",
            )
        )  # fmt: skip
        session.commit()
    view = notes.get_note(nid)
    surfaces = [
        json.dumps(view, default=str),
        json.dumps(notes.list_notes(), default=str),
        notes.render_note_line(view),
    ]
    assert all(QUOTE not in text and "evidence" not in text for text in surfaces)
    assert "evidence" not in notes.NoteView.__annotations__


def test_chat_find_notes_carries_no_quote(
    note_project: SimpleNamespace, notes_registry: Any
) -> None:
    nid = _confirmed(PROJECT, "Never edit generated files by hand.")
    with project_session() as session:
        session.add(
            NoteSuggestion(
                note_id=nid, run_id=1, quote=QUOTE, ref="#1", path=None,
                score=1.0, fingerprints="[]",
            )
        )  # fmt: skip
        session.commit()
    result = _result(notes_registry, "find_notes")
    assert [n["id"] for n in result["notes"]] == [nid]
    assert QUOTE not in json.dumps(result) and "evidence" not in json.dumps(result)


def test_the_agent_hooks_carry_no_quote(hooked: SimpleNamespace) -> None:
    hooked.note(source="analysis", body="Never edit generated files by hand.")
    with project_session() as session:
        session.add(
            NoteSuggestion(
                note_id=1, run_id=1, quote=QUOTE, ref="#1", path=None,
                score=1.0, fingerprints="[]",
            )
        )  # fmt: skip
        session.commit()
    answer = post(hooked, SESSION, {"session_id": "s-quote", "source": "startup"})
    text = context_of(answer.json())
    assert "Never edit generated files by hand." in text
    assert QUOTE not in answer.text and "evidence" not in answer.text


def test_api_v1_carries_no_quote(v1: Any) -> None:
    (nid,) = seed_notes(
        v1, {"kind": "constraint", "source": "analysis", "confirmed_by": None}
    )
    with use_project(v1.ctx()), project_session() as session:
        note = session.get(ProjectNote, nid)
        note.confirmed_by = None
        session.add(
            NoteSuggestion(
                note_id=nid, run_id=1, quote=QUOTE, ref="#1", path=None,
                score=1.0, fingerprints="[]",
            )
        )  # fmt: skip
        session.commit()
    got = v1_call(v1, "GET", "/notes/project")
    assert got.status_code == 200, got.text
    assert QUOTE not in got.text and "evidence" not in got.text


def test_only_the_notes_page_reads_the_evidence() -> None:
    """The one portal reader of ``suggestion_evidence`` is ``notes_routes``."""
    root = Path(suggest_routes.__file__).resolve().parents[1]
    users = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if re.search(r"\bsuggestion_evidence\b", path.read_text(encoding="utf-8"))
    }
    assert users == {"mcp/notes.py", "portal/notes_routes.py"}


# ---------------------------------------------------------------------------
# A model chosen on the card (plan 79)
# ---------------------------------------------------------------------------

CHOICE = {"provider": "openai", "model": "gpt-x"}


def openai_key(t: SimpleNamespace) -> None:
    """An org-level OpenAI key, beside the Anthropic one of ``acme``."""
    with portal_db.get_session() as session:
        put_secret(
            session,
            kind=LLM_API_KEY,
            value="sk-openai-test",
            provider="openai",
            org_id=t.org_id,
        )
    t.state.contexts.invalidate()


def test_a_chosen_model_reaches_both_calls_the_row_and_the_audit(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    openai_key(t)
    made = call(t, "ben", "POST", P, json=CHOICE)
    assert made.status_code == 200, made.text
    assert t.model.made == [("openai", "gpt-x")] * 2
    assert len(t.model.calls) == 2
    (row,) = runs(t.root)
    assert (row.provider, row.model) == ("openai", "gpt-x")
    last = made.json()["last_run"]
    assert (last["provider"], last["model"]) == ("openai", "gpt-x")
    (event,) = audits(audit_log, "notes_suggested")
    assert (event["provider"], event["model"]) == ("openai", "gpt-x")


@pytest.mark.parametrize(
    "body",
    [
        {"provider": "nope"},
        {"provider": "openai", "model": ""},
        {"provider": "openai", "model": "bad id"},
    ],
)
def test_bad_provider_and_model_are_422_with_no_call_or_row(
    acme: SimpleNamespace, body: dict
) -> None:
    t = acme
    openai_key(t)
    refused = call(t, "ben", "POST", P, json=body)
    assert refused.status_code == 422, refused.text
    code = "bad_provider" if body["provider"] == "nope" else "bad_model"
    assert refused.json()["code"] == code
    assert t.model.calls == [] and runs(t.root) == []


def test_validation_runs_before_the_throttle(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = acme
    monkeypatch.setattr(suggest_routes, "USER_LIMIT", 1)
    for _ in range(3):
        refused = call(t, "ben", "POST", P, json={"provider": "nope"})
        assert refused.status_code == 422, refused.text
    assert suggest(t).status_code == 200


def test_a_chosen_provider_without_a_key_is_409_no_llm_key(
    acme: SimpleNamespace,
) -> None:
    t = acme
    refused = call(t, "ben", "POST", P, json=CHOICE)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "no_llm_key"
    assert "openai" in refused.json()["error"]
    assert t.model.calls == [] and runs(t.root) == []


def test_the_read_list_follows_the_chosen_model(acme: SimpleNamespace) -> None:
    t = acme
    openai_key(t)
    a = {"provider": "openai", "model": "model-a"}
    b = {"provider": "openai", "model": "model-b"}
    t.model.answers = [EMPTY]
    assert call(t, "ben", "POST", P, json=a).status_code == 200
    assert len(t.model.calls) == 1
    again = call(t, "ben", "POST", P, json=a)
    assert again.json()["unchanged"] is True and len(t.model.calls) == 1
    t.model.answers = [EMPTY]
    other = call(t, "ben", "POST", P, json=b)
    assert other.status_code == 200, other.text
    assert other.json()["unchanged"] is False and len(t.model.calls) == 2
    assert [(r.model) for r in runs(t.root)] == ["model-a", "model-b"]


def test_estimate_default_explicit_and_hidden(acme: SimpleNamespace) -> None:
    t = acme
    default = call(t, "ben", "GET", P + "/estimate")
    assert default.status_code == 200, default.text
    body = default.json()
    assert body["tokens"]["input"] == 95_000 and body["tokens"]["output"] == 15_000
    assert body["missing_key"] is None and "cost_hidden" not in body
    assert body["model"]["provider"] == "anthropic"
    other = call(t, "ben", "GET", P + "/estimate?provider=openai&model=gpt-x").json()
    assert other["model"] == {"provider": "openai", "model": "gpt-x"}
    assert other["missing_key"] == "openai"
    only = call(t, "ben", "GET", P + "/estimate?provider=anthropic").json()
    assert only["model"]["provider"] == "anthropic" and only["model"]["model"]
    bad = call(t, "ben", "GET", P + "/estimate?provider=nope")
    assert bad.status_code == 422 and bad.json()["code"] == "bad_provider"
    bad = call(t, "ben", "GET", P + "/estimate?provider=openai&model=a b")
    assert bad.status_code == 422 and bad.json()["code"] == "bad_model"


def test_estimate_hides_cost_without_project_usage(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggest_routes, "_show_cost", lambda project: False)
    body = call(acme, "ben", "GET", P + "/estimate").json()
    assert body["cost"] is None and body["tokens"] is None
    assert body["cost_hidden"] is True and body["model"]["provider"] == "anthropic"


def test_a_viewer_and_a_contributor_cannot_price_a_model(
    acme: SimpleNamespace,
) -> None:
    for who in ("eve", "dee"):
        refused = call(acme, who, "GET", P + "/estimate")
        assert refused.status_code == 403, refused.text
