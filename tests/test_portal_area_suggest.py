"""Suggest areas with AI over REST (plan 78 section 4.5, tests 8 "Integration").

``GET /areas/ai/estimate`` and ``POST /areas/ai`` through a production portal
with the roles of ``test_portal_suggest.py`` (Ben owner, Cy admin, Dee a
member, Eve a viewer). The model is that module's stub client (no network):
the usage ledger, the audit log and the project config are real. The linked
refusal is also in ``test_portal_linked_manage.py``'s ``REFUSED`` table.
"""

# ruff: noqa: F811 -- pytest fixtures (`api`, `model`, ...) are imported

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from test_chat_tools import (  # noqa: F401 -- fixtures
    _notes_project,
    note_project,
    notes_registry,
)
from test_portal_agent_hooks import (  # noqa: F401 -- fixtures
    SESSION,
    context_of,
    hooked,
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
from test_portal_identity_routes import audit_log, events  # noqa: F401
from test_portal_members import be, team, with_roles  # noqa: F401 -- fixture
from test_portal_notes import api, call  # noqa: F401 -- fixture
from test_portal_purpose import org_key
from test_portal_suggest import _Client, audits, model  # noqa: F401 -- fixture
from whygraph.core.context import use_project
from whygraph.db.engine import get_session as project_session
from whygraph.db.models import Commit, CommitFileChange
from whygraph.mcp import notes
from whygraph.portal import area_suggest_routes
from whygraph.services.llm import LlmError

P = "/api/projects/api/areas/ai"
ANSWER = json.dumps(
    {
        "areas": [
            {
                "name": "billing",
                "paths": ["src/billing/", "src/nowhere/"],
                "labels": [],
                "description": "Invoices and payments.",
            },
            {"name": "Bad Name!", "paths": ["src/billing/"], "labels": []},
        ]
    }
)
CHOICE = {"provider": "anthropic", "model": "chosen-model"}


def add_history(root: Path, org: str = "acme") -> None:
    """One recent default-branch commit that touched ``src/billing/``."""
    now = datetime.now(timezone.utc).isoformat()
    with use_project(manual_ctx(root, "api", org)), project_session() as session:
        session.add(
            Commit(
                sha="a" * 40,
                parent_shas="",
                author_name="Dev One",
                author_email="dev@example.com",
                authored_at=now,
                committed_at=now,
                subject="change billing",
                body="",
                files_changed=1,
                insertions=1,
                deletions=0,
                scanned_at=now,
                on_default_branch=1,
            )
        )
        session.flush()
        session.add(
            CommitFileChange(
                commit_sha="a" * 40, path="src/billing/invoice.py", change_type="M"
            )
        )
        session.commit()


def post(t: SimpleNamespace, who: str = "ben", body: Any = CHOICE) -> Any:
    return call(t, who, "POST", P, json=body)


@pytest.fixture
def acme(
    api: SimpleNamespace, model: type[_Client], monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """``api`` with recent history and an org key: ready to suggest."""
    t = api
    add_history(t.root)
    t.state = t.client.app.state.portal
    org_key(t.org_id, t.state)
    t.model = model
    model.answers = [ANSWER]
    monkeypatch.setattr(area_suggest_routes, "_RUNNING", set())
    return t


def test_estimate_default_explicit_and_hidden(acme: SimpleNamespace) -> None:
    t = acme
    default = call(t, "ben", "GET", P + "/estimate")
    assert default.status_code == 200, default.text
    body = default.json()
    assert body["tokens"]["input"] == 14_000 and body["tokens"]["output"] == 3_000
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
    viewer = call(t, "eve", "GET", P + "/estimate")
    assert viewer.status_code == 403


def test_estimate_hides_cost_without_project_usage(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(area_suggest_routes, "_show_cost", lambda project: False)
    body = call(acme, "ben", "GET", P + "/estimate").json()
    assert body["cost"] is None and body["tokens"] is None
    assert body["cost_hidden"] is True and body["model"]["provider"] == "anthropic"


def test_post_returns_checked_suggestions_and_saves_nothing(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    made = post(t)
    assert made.status_code == 200, made.text
    body = made.json()
    assert [s["name"] for s in body["suggestions"]] == ["billing"]
    assert body["suggestions"][0]["paths"] == ["src/billing/"]
    assert body["model"] == CHOICE
    assert (body["tokens_in"], body["tokens_out"]) == (6000, 120)
    assert set(body["dropped"]) == {"areas", "paths", "labels", "descriptions"}
    assert body["dropped"]["areas"] == 1 and body["dropped"]["paths"] >= 1
    assert len(t.model.calls) == 1
    config = call(t, "ben", "GET", "/api/projects/api/config").json()
    assert "billing" not in json.dumps(config.get("areas", config.get("config", {})))
    (event,) = audits(audit_log, "areas_suggested")
    assert event["status"] == "ok" and event["count"] == 1
    assert event["provider"] == "anthropic" and event["model"] == "chosen-model"
    assert event["prompt_version"]
    assert event["dropped_areas"] == 1 and event["dropped_paths"] >= 1
    assert "dropped_labels" in event and "dropped_descriptions" in event
    dumped = json.dumps(events(audit_log))
    assert "billing" not in dumped and "Invoices" not in dumped
    assert t.state.usage_writer.flush()


def test_a_confirmed_purpose_is_sent_to_the_model(acme: SimpleNamespace) -> None:
    t = acme
    text = "Engage helps teams plan billing work."
    with use_project(manual_ctx(t.root, "api", "acme")):
        view, _ = notes.propose_purpose(text, actor_uid="u1")
        notes.confirm(view["id"], actor_uid="u2", actor_can_configure=True)
    made = post(t)
    assert made.status_code == 200, made.text
    (request,) = t.model.calls
    assert text in "".join(str(m.content) for m in request.messages)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"provider": "nope", "model": "m"}, "bad_provider"),
        ({"provider": "anthropic", "model": "bad model"}, "bad_model"),
        ({"provider": "anthropic", "model": ""}, "bad_model"),
        ({"provider": "anthropic"}, "bad_model"),
        ({"provider": "anthropic", "model": "x" * 201}, "bad_model"),
    ],
)
def test_bad_provider_and_model_are_422(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture, body: dict, code: str
) -> None:
    refused = post(acme, body=body)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == code
    assert acme.model.calls == [] and audits(audit_log, "areas_suggested") == []


def test_no_key_is_409_and_writes_no_event(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    refused = post(acme, body={"provider": "openai", "model": "gpt-x"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "no_llm_key"
    assert acme.model.calls == [] and audits(audit_log, "areas_suggested") == []


def test_a_blocked_budget_refuses_with_no_call(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acme.state.budgets, "blocked_scope", lambda *a, **k: "project")
    refused = post(acme)
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "budget_exceeded"
    assert refused.json()["scope"] == "project"
    assert acme.model.calls == []


def test_no_history_is_422(
    api: SimpleNamespace, model: type[_Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    t = api
    org_key(t.org_id, t.client.app.state.portal)
    refused = post(t)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "area_suggest_no_input"
    assert model.calls == []


def test_an_unusable_answer_is_502_and_audited_failed(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    acme.model.answers = ["not json"]
    refused = post(acme)
    assert refused.status_code == 502, refused.text
    assert refused.json()["code"] == "area_suggest_invalid"
    (event,) = audits(audit_log, "areas_suggested")
    assert event["status"] == "failed"
    assert event["error_code"] == "area_suggest_invalid"
    assert (event["tokens_in"], event["tokens_out"]) == (6000, 120)
    assert acme.state.usage_writer.flush()


def test_a_provider_failure_is_502_provider_error(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    acme.model.error = LlmError("boom secret detail")
    refused = post(acme)
    assert refused.status_code == 502, refused.text
    assert refused.json()["code"] == "provider_error"
    assert "secret detail" not in refused.text and "LlmError" in refused.text
    (event,) = audits(audit_log, "areas_suggested")
    assert event["status"] == "failed" and event["error_code"] == "provider_error"


def test_a_second_request_while_one_runs_is_409(acme: SimpleNamespace) -> None:
    t = acme
    seen: dict[str, Any] = {}

    def during() -> None:
        seen["again"] = t.client.post(at("acme") + P, json=CHOICE)

    be(t, "ben")
    t.model.during = during
    made = t.client.post(at("acme") + P, json=CHOICE)
    assert made.status_code == 200, made.text
    assert seen["again"].status_code == 409
    assert seen["again"].json()["code"] == "area_suggest_in_progress"
    assert not t.state.runner._requesting.get(t.project_id)


def test_single_flight_is_by_project_id(acme: SimpleNamespace) -> None:
    area_suggest_routes._RUNNING.add(acme.project_id)
    busy = post(acme)
    assert busy.status_code == 409
    assert busy.json()["code"] == "area_suggest_in_progress"


def test_the_throttle_counts_per_member(
    acme: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = acme
    monkeypatch.setattr(area_suggest_routes, "USER_LIMIT", 2)
    t.model.answers = [ANSWER, ANSWER]
    assert post(t).status_code == 200
    assert post(t).status_code == 200
    refused = post(t)
    assert refused.status_code == 429 and refused.json()["code"] == "throttled"
    assert len(t.model.calls) == 2


def test_a_member_cannot_suggest(acme: SimpleNamespace) -> None:
    t = acme
    for who in ("dee", "eve"):
        refused = post(t, who)
        assert refused.status_code == 403, refused.text
        assert call(t, who, "GET", P + "/estimate").status_code == 403
    assert t.model.calls == []
    assert post(t, "cy").status_code == 200
