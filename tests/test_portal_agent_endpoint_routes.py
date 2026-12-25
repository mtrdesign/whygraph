"""The agent endpoint's Settings routes (plan 77 section 5.5, tests 21-26).

Roles and the org come from ``test_portal_access.py``'s ``acme`` fixture
(Ben owns ``acme``; Cy and Dee are members, Eve an admin; ``api`` and
``notes``); the end-to-end test uses ``test_portal_agent_endpoint.py``'s
``world`` (an initialized ``api``) and signs in as its owner.
"""

# ruff: noqa: F811 -- pytest fixtures are imported

from __future__ import annotations

import logging
import re
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import select

from test_portal_access import acme  # noqa: F401 -- fixture
from test_portal_agent_endpoint import (  # noqa: F401 -- fixtures
    LIST,
    ORG,
    World,
    assert_invalid_token,
    send,
    tool_names,
    world,
)
from test_portal_app import (  # noqa: F401 -- fixtures
    at,
    env,
    github_fake,
    make_repo,
    portal_client,
    production_env,
    signed_in,
)
from test_portal_hosts_isolation import _insert_project
from test_portal_identity_routes import audit_log, events  # noqa: F401 -- fixture
from test_portal_members import be, be_reader, team  # noqa: F401 -- fixture
from whygraph.portal import agent_tokens, orgs
from whygraph.portal import db as portal_db
from whygraph.portal.models import AgentToken, Organization, Project, User

TOKEN_RE = re.compile(r"wga_[A-Za-z0-9_-]{43}")
ROW_KEYS = {
    "uid",
    "name",
    "created_by",
    "created_at",
    "last_used_at",
    "revoked_at",
    "revoked_reason",
}


def _url(slug: str = "api", tail: str = "") -> str:
    return at("acme") + f"/api/projects/{slug}/agent-endpoint{tail}"


def _make(
    t: SimpleNamespace, name: str = "engage", slug: str = "api"
) -> httpx.Response:
    return t.client.post(_url(slug, "/tokens"), json={"name": name})


def _project(t: SimpleNamespace, slug: str = "api") -> Project:
    with portal_db.get_session() as session:
        row = session.get(Project, t.projects[slug])
        session.expunge(row)
        return row


# ---------------------------------------------------------------------------
# Test 21: who may call
# ---------------------------------------------------------------------------


def _all_four(t: SimpleNamespace) -> list[int]:
    return [
        t.client.get(_url()).status_code,
        t.client.patch(_url(), json={"enabled": True}).status_code,
        t.client.post(_url(tail="/tokens"), json={"name": "x"}).status_code,
        t.client.delete(_url(tail="/tokens/none")).status_code,
    ]


def test_members_and_readers_are_refused_on_all_four_routes(
    acme: SimpleNamespace,
) -> None:
    t = acme
    be(t, "cy")
    assert _all_four(t) == [403, 403, 403, 403]
    be_reader(t)
    assert _all_four(t) == [403, 403, 403, 403]
    assert _project(t).agent_endpoint is False
    be(t, "ben")
    assert t.client.get(_url()).status_code == 200


def test_a_project_admin_by_grant_may_configure_that_project_only(
    acme: SimpleNamespace,
) -> None:
    t = acme
    be(t, "ben")
    granted = t.client.put(
        at("acme") + f"/api/projects/api/access/{t.uids['cy']}", json={"role": "admin"}
    )
    assert granted.status_code == 200, granted.text
    be(t, "cy")
    assert t.client.get(_url()).status_code == 200
    assert t.client.get(_url("notes")).status_code == 403


def test_a_suspended_org_is_refused(acme: SimpleNamespace) -> None:
    t = acme
    be(t, "ben")
    with portal_db.get_session() as session:
        org = session.get(Organization, t.org_id)
        org.suspended_at = "2026-12-01T00:00:00+00:00"
        session.add(org)
    # Reading still works; nobody can write in a suspended org.
    assert _all_four(t) == [200, 403, 403, 403]


def test_local_mode_answers_404(env: SimpleNamespace) -> None:
    with portal_client() as client:
        base = "/api/projects/demo/agent-endpoint"
        assert client.get(base).status_code == 404
        assert client.patch(base, json={"enabled": True}).status_code == 404
        assert client.post(base + "/tokens", json={"name": "x"}).status_code == 404
        assert client.delete(base + "/tokens/x").status_code == 404


# ---------------------------------------------------------------------------
# GET and PATCH (test 22)
# ---------------------------------------------------------------------------


def test_get_has_the_shape_and_the_url_of_the_org_host(acme: SimpleNamespace) -> None:
    t = acme
    be(t, "ben")
    body = t.client.get(_url()).json()
    assert body == {
        "enabled": False,
        "files": False,
        "url": at("acme") + "/mcp/api/agent",
        "max_tokens": 20,
        "tokens": [],
    }


def test_patch_flips_each_flag_and_audits_only_a_real_change(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    be(t, "ben")
    audit_log.clear()

    def patch(**body: bool) -> dict:
        response = t.client.patch(_url(), json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def names() -> list[str]:
        return [e["event"] for e in events(audit_log)]

    assert patch(enabled=True) == {"enabled": True, "files": False}
    assert names() == ["agent_endpoint_enabled"]
    assert patch(enabled=True) == {"enabled": True, "files": False}
    assert names() == ["agent_endpoint_enabled"]  # no change, no event
    assert patch(files=True) == {"enabled": True, "files": True}
    assert names()[-1] == "agent_endpoint_files_changed"
    assert events(audit_log)[-1]["files"] is True
    assert patch(files=True) == {"enabled": True, "files": True}
    assert len(names()) == 2
    assert patch(enabled=False) == {"enabled": False, "files": True}
    assert names()[-1] == "agent_endpoint_disabled"
    record = events(audit_log)[-1]
    assert record["org"] == "acme" and record["project"] == "api"
    assert record["org_id"] == t.org_id and record["uid"] == t.uids["ben"]
    row = _project(t)
    assert (row.agent_endpoint, row.agent_endpoint_files) == (False, True)
    assert t.client.get(_url()).json()["files"] is True


def test_files_true_while_off_is_stored(acme: SimpleNamespace) -> None:
    t = acme
    be(t, "ben")
    assert t.client.patch(_url(), json={"files": True}).json() == {
        "enabled": False,
        "files": True,
    }
    row = _project(t)
    assert (row.agent_endpoint, row.agent_endpoint_files) == (False, True)


@pytest.mark.parametrize(
    "body",
    [{}, {"other": 1}, {"enabled": True, "other": 1}, {"enabled": "yes"}, {"files": 1}],
)
def test_patch_refuses_an_empty_unknown_or_non_boolean_body(
    acme: SimpleNamespace, body: dict
) -> None:
    t = acme
    be(t, "ben")
    assert t.client.patch(_url(), json=body).status_code == 422
    row = _project(t)
    assert (row.agent_endpoint, row.agent_endpoint_files) == (False, False)


# ---------------------------------------------------------------------------
# POST (tests 23 and 24)
# ---------------------------------------------------------------------------


def test_post_returns_the_token_once_and_it_leaks_nowhere(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    be(t, "ben")
    audit_log.set_level(logging.DEBUG)  # every logger, not only the audit one
    audit_log.clear()
    response = _make(t, "  Engage admin chat  ")  # endpoint is off: allowed
    assert response.status_code == 201, response.text
    body = response.json()
    token = body.pop("token")
    assert TOKEN_RE.fullmatch(token)
    assert set(body) == ROW_KEYS
    assert body["name"] == "Engage admin chat"
    assert body["created_by"] == "Ben"
    assert body["last_used_at"] is None and body["revoked_at"] is None
    listed = t.client.get(_url())
    assert token not in listed.text
    assert listed.json()["tokens"] == [body]
    (record,) = [e for e in events(audit_log) if e["event"] == "agent_token_created"]
    assert record["agent_token"] == body["uid"]
    assert record["name"] == "Engage admin chat"
    assert record["org_id"] == t.org_id and record["project"] == "api"
    assert token not in repr(events(audit_log))
    assert token not in audit_log.text
    assert all(token not in r.getMessage() for r in audit_log.records)
    with portal_db.get_session() as session:
        assert token not in repr(session.exec(select(AgentToken)).all())


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "bad/name", "a;b"])
def test_post_refuses_a_bad_name(acme: SimpleNamespace, name: str) -> None:
    t = acme
    be(t, "ben")
    response = _make(t, name)
    assert response.status_code == 422
    assert response.json()["code"] == "bad_token_name"
    assert response.json()["error"] == (
        "Use a token name of 1-64 letters, digits, dots, underscores, dashes and spaces."
    )
    assert t.client.post(_url(tail="/tokens"), json={"name": 5}).status_code == 422


def test_the_21st_live_token_is_409_and_a_revoked_one_frees_a_place(
    acme: SimpleNamespace,
) -> None:
    t = acme
    be(t, "ben")
    first = None
    for n in range(20):
        response = _make(t, f"t{n}")
        assert response.status_code == 201, response.text
        first = first or response.json()["uid"]
    refused = _make(t, "one too many")
    assert refused.status_code == 409
    assert refused.json()["code"] == "agent_token_limit"
    assert refused.json()["error"] == (
        "This project has 20 agent tokens, the most allowed. Revoke one first."
    )
    assert t.client.delete(_url(tail=f"/tokens/{first}")).status_code == 204
    assert _make(t, "again").status_code == 201


# ---------------------------------------------------------------------------
# DELETE (test 24)
# ---------------------------------------------------------------------------


def test_delete_revokes_once_audits_and_404s_a_repeat(
    acme: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    t = acme
    be(t, "ben")
    uid = _make(t, "engage").json()["uid"]
    audit_log.clear()
    assert t.client.delete(_url(tail=f"/tokens/{uid}")).status_code == 204
    (record,) = [e for e in events(audit_log) if e["event"] == "agent_token_revoked"]
    assert record["agent_token"] == uid and record["name"] == "engage"
    assert record["org_id"] == t.org_id and record["project"] == "api"
    again = t.client.delete(_url(tail=f"/tokens/{uid}"))
    assert again.status_code == 404
    assert t.client.delete(_url(tail="/tokens/nope")).status_code == 404
    (row,) = t.client.get(_url()).json()["tokens"]
    assert row["revoked_reason"] == "revoked" and row["revoked_at"]


def test_a_foreign_uid_is_404_in_the_org_and_across_orgs(
    acme: SimpleNamespace, production_env: SimpleNamespace
) -> None:
    t = acme
    be(t, "ben")
    notes_uid = _make(t, "notes token", "notes").json()["uid"]
    with portal_db.get_session() as session:
        other = orgs.create_org(session, slug="globex", name="Globex").id
    pid = _insert_project(
        other,
        "api",
        "Globex api",
        make_repo(production_env.tmp, "globex"),
        t.ids["ben"],
    )
    with portal_db.get_session() as session:
        agent_tokens.issue(
            session, project=session.get(Project, pid), name="globex", created_by=None
        )
        foreign = session.exec(
            select(AgentToken.uid).where(AgentToken.project_id == pid)
        ).one()
    assert t.client.delete(_url(tail=f"/tokens/{notes_uid}")).status_code == 404
    assert t.client.delete(_url(tail=f"/tokens/{foreign}")).status_code == 404
    with portal_db.get_session() as session:
        live = session.exec(
            select(AgentToken).where(AgentToken.revoked_at.is_(None))  # type: ignore[union-attr]
        ).all()
    assert len(live) == 2


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def test_the_list_orders_live_first_then_revoked_newest_first(
    acme: SimpleNamespace,
) -> None:
    t = acme
    be(t, "ben")
    uids = [_make(t, f"t{n}").json()["uid"] for n in range(4)]
    with portal_db.get_session() as session:
        for n, uid in enumerate(uids):
            row = session.exec(select(AgentToken).where(AgentToken.uid == uid)).one()
            row.created_at = f"2026-12-0{n + 1}T00:00:00+00:00"
            session.add(row)
    assert t.client.delete(_url(tail=f"/tokens/{uids[1]}")).status_code == 204
    assert t.client.delete(_url(tail=f"/tokens/{uids[2]}")).status_code == 204
    got = [row["name"] for row in t.client.get(_url()).json()["tokens"]]
    assert got == ["t3", "t0", "t2", "t1"]


def test_created_by_is_null_once_the_creator_row_is_gone(acme: SimpleNamespace) -> None:
    t = acme
    be(t, "ben")
    with portal_db.get_session() as session:
        agent_tokens.issue(
            session,
            project=session.get(Project, t.projects["api"]),
            name="orphan",
            created_by=t.ids["cy"],
        )
    (row,) = t.client.get(_url()).json()["tokens"]
    assert row["created_by"] == "Cy"
    with portal_db.get_session() as session:
        session.delete(session.get(User, t.ids["cy"]))
    (row,) = t.client.get(_url()).json()["tokens"]
    assert row["created_by"] is None


# ---------------------------------------------------------------------------
# Test 26: end to end
# ---------------------------------------------------------------------------


def test_create_enable_call_revoke_end_to_end(world: World) -> None:
    w = world
    base = at(ORG) + "/api/projects/api/agent-endpoint"
    with portal_db.get_session() as session:  # start from a project that is off
        row = session.get(Project, w.project_id)
        row.agent_endpoint = False
        session.add(row)
        for token in session.exec(select(AgentToken)).all():
            session.delete(token)
    w.client.cookies.clear()
    signed_in(w.client, w.user_id)
    created = w.client.post(base + "/tokens", json={"name": "engage"})
    assert created.status_code == 201, created.text
    token = created.json()["token"]
    uid = created.json()["uid"]
    assert w.client.patch(base, json={"enabled": True}).status_code == 200
    assert len(tool_names(send(w, LIST, token=token))) == 20
    w.client.cookies.clear()
    signed_in(w.client, w.user_id)
    assert w.client.delete(f"{base}/tokens/{uid}").status_code == 204
    assert_invalid_token(send(w, LIST, token=token))
