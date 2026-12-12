"""Agent tokens: a project's agent endpoint credential (plan 77, section 5.2).

Cases #1 to #5 of the plan's section 9.1, on a migrated portal database with
no portal running: :func:`~whygraph.portal.agent_tokens.issue`,
:func:`~whygraph.portal.agent_tokens.lookup` and its refusals in order, the
live limit, the revoke helpers, the sweep, and the redaction pattern. The
lifecycle call sites (project and org delete, restore) are covered through
their routes in ``tests/test_portal_soft_delete.py``.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Iterator

import anyio
import pytest
from sqlalchemy import update
from sqlmodel import col, select

from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.notes import refuse_secret_text
from whygraph.portal import agent_tokens
from whygraph.portal import db as portal_db
from whygraph.portal.models import AgentToken, Organization, Project, User
from whygraph.portal.sessions import hash_token
from whygraph.services.git import redact_tokens
from whygraph.services.git.credentials import TOKEN_PATTERN


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _ago(**delta: float) -> str:
    return _iso(datetime.now(timezone.utc) - timedelta(**delta))


@pytest.fixture
def world(portal_database: str) -> Iterator[SimpleNamespace]:
    """Two orgs, ``acme`` (projects ``api``, ``web``) and ``bravo`` (``lib``), and one admin."""
    with portal_db.get_session() as db:
        admin = User(display_name="Ada")
        db.add(admin)
        ids: dict[str, int] = {}
        orgs: dict[str, int] = {}
        for org_slug, slugs in (("acme", ("api", "web")), ("bravo", ("lib",))):
            org = Organization(slug=org_slug, name=org_slug.title())
            db.add(org)
            db.flush()
            orgs[org_slug] = org.id
            for slug in slugs:
                project = Project(
                    org_id=org.id, slug=slug, name=slug, source="github", root=slug
                )
                db.add(project)
                db.flush()
                ids[slug] = project.id
        db.flush()
        admin_id = admin.id
    yield SimpleNamespace(ids=ids, orgs=orgs, admin=admin_id)


def _project(project_id: int) -> Project:
    with portal_db.get_session() as db:
        row = db.get(Project, project_id)
        db.expunge(row)
        return row


def issue(w: SimpleNamespace, slug: str = "api", name: str = "Engage chat") -> str:
    with portal_db.get_session() as db:
        return agent_tokens.issue(
            db, project=_project(w.ids[slug]), name=name, created_by=w.admin
        )


def lookup(raw: str) -> agent_tokens.AgentAccess | agent_tokens.Refusal:
    with portal_db.get_session() as db:
        return agent_tokens.lookup(db, raw)


def row(token: str) -> AgentToken:
    with portal_db.get_session() as db:
        found = db.exec(
            select(AgentToken).where(AgentToken.token_hash == hash_token(token))
        ).one()
        db.expunge(found)
        return found


def set_token(token: str, **values: object) -> None:
    with portal_db.get_session() as db:
        db.exec(
            update(AgentToken)
            .where(col(AgentToken.token_hash) == hash_token(token))
            .values(**values)
        )


def set_row(model: type, row_id: int, **values: object) -> None:
    with portal_db.get_session() as db:
        db.exec(update(model).where(col(model.id) == row_id).values(**values))


def live_count(project_id: int) -> int:
    with portal_db.get_session() as db:
        return len(
            db.exec(
                select(AgentToken.id).where(
                    AgentToken.project_id == project_id,
                    col(AgentToken.revoked_at).is_(None),
                )
            ).all()
        )


# ---------------------------------------------------------------------------
# #1 issue
# ---------------------------------------------------------------------------


def test_issue_returns_a_token_and_stores_only_its_hash(world: SimpleNamespace) -> None:
    token = issue(world)
    assert re.fullmatch(r"wga_[A-Za-z0-9_-]{43}", token)
    assert agent_tokens.TOKEN_RE.fullmatch(token)
    assert token.startswith(agent_tokens.TOKEN_PREFIX)
    stored = row(token)
    assert stored.token_hash == hash_token(token) and token not in stored.token_hash
    assert (stored.org_id, stored.project_id) == (world.orgs["acme"], world.ids["api"])
    assert (stored.name, stored.created_by) == ("Engage chat", world.admin)
    assert stored.last_used_at is None and stored.revoked_at is None
    with portal_db.get_session() as db:
        values = db.exec(select(AgentToken)).one().model_dump().values()
    assert all(token not in str(value) for value in values)
    assert issue(world) != token


def test_issue_refuses_a_bad_name_and_a_deleted_project_or_org(
    world: SimpleNamespace,
) -> None:
    for bad in ("", " x", "x" * 65, "a/b", "naïve", "line\nbreak"):
        with pytest.raises(ValueError):
            issue(world, name=bad)
    set_row(Project, world.ids["web"], deleted_at=_ago(minutes=1))
    with pytest.raises(agent_tokens.ProjectGone):
        issue(world, "web")
    set_row(Organization, world.orgs["bravo"], deleted_at=_ago(minutes=1))
    with pytest.raises(agent_tokens.ProjectGone):
        issue(world, "lib")
    with portal_db.get_session() as db:
        assert db.exec(select(AgentToken.id)).all() == []


def test_clean_name_strips_then_matches() -> None:
    assert agent_tokens.clean_name("  Engage admin chat ") == "Engage admin chat"
    assert agent_tokens.clean_name("ci-bot_2.0") == "ci-bot_2.0"
    assert agent_tokens.clean_name("x" * 64) == "x" * 64
    for bad in ("", "   ", "x" * 65, "a/b", "naïve", "tab\there", None, 7):
        assert agent_tokens.clean_name(bad) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# #2 lookup
# ---------------------------------------------------------------------------


def test_lookup_returns_the_project_row_and_the_org_state(
    world: SimpleNamespace,
) -> None:
    token = issue(world)
    found = lookup(token)
    assert isinstance(found, agent_tokens.AgentAccess)
    stored = row(token)
    assert (found.token_id, found.uid, found.name) == (
        stored.id,
        stored.uid,
        "Engage chat",
    )
    assert (found.last_used_at, found.created_at) == (None, stored.created_at)
    # The expunged row is usable after the session closed.
    assert (found.project.id, found.project.slug) == (world.ids["api"], "api")
    assert found.project.agent_endpoint is False
    assert (found.org_slug, found.org_suspended) == ("acme", False)
    # Read fresh on every call: a switch and a suspension show at once.
    set_row(Project, world.ids["api"], agent_endpoint=True)
    set_row(Organization, world.orgs["acme"], suspended_at=_ago(minutes=1))
    again = lookup(token)
    assert isinstance(again, agent_tokens.AgentAccess)
    assert again.project.agent_endpoint is True and again.org_suspended is True


class _NoQuery:
    def exec(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("lookup queried the database")

    execute = get = scalars = exec


def test_lookup_refuses_a_bad_shape_without_a_query() -> None:
    good = "wga_" + "a" * 43
    for raw in (
        "",
        "wga_",
        good[:-1],
        good + "a",
        "wgc_" + "a" * 43,
        "WGA_" + "a" * 43,
        "wga_" + "a" * 42 + "!",
        " " + good,
        good + "\n",
    ):
        assert agent_tokens.lookup(_NoQuery(), raw) == agent_tokens.INVALID  # type: ignore[arg-type]


def test_lookup_refuses_unknown_and_revoked(world: SimpleNamespace) -> None:
    assert lookup("wga_" + "a" * 43) == agent_tokens.Refusal("invalid_token")
    token = issue(world)
    with portal_db.get_session() as db:
        assert agent_tokens.revoke(
            db, row(token).uid, project_id=world.ids["api"], by=world.admin
        )
    assert lookup(token) == agent_tokens.Refusal("token_revoked", "revoked")


def test_lookup_refuses_a_soft_deleted_project_then_org(
    world: SimpleNamespace,
) -> None:
    token = issue(world)
    set_row(Project, world.ids["api"], deleted_at=_ago(minutes=1))
    set_row(Organization, world.orgs["acme"], deleted_at=_ago(minutes=1))
    # A soft delete without the revocation (a row the lifecycle line missed).
    assert lookup(token) == agent_tokens.Refusal("token_revoked", "project_deleted")
    set_row(Project, world.ids["api"], deleted_at=None)
    assert lookup(token) == agent_tokens.Refusal("token_revoked", "org_deleted")
    set_row(Organization, world.orgs["acme"], deleted_at=None)
    assert isinstance(lookup(token), agent_tokens.AgentAccess)
    # A token whose project or org row is gone (SET NULL).
    set_token(token, project_id=None)
    assert lookup(token) == agent_tokens.Refusal("token_revoked", "project_deleted")
    # Never a row of another org's project.
    set_token(token, project_id=world.ids["lib"])
    assert lookup(token) == agent_tokens.Refusal("token_revoked", "project_deleted")


def test_lookup_counts_idle_from_creation_without_an_unused_rule(
    world: SimpleNamespace,
) -> None:
    fresh = issue(world)
    set_token(fresh, created_at=_ago(hours=2))
    assert isinstance(lookup(fresh), agent_tokens.AgentAccess)
    assert row(fresh).revoked_at is None

    never_used = issue(world)
    set_token(never_used, created_at=_ago(days=91))
    assert lookup(never_used) == agent_tokens.Refusal("token_revoked", "idle")
    assert row(never_used).revoked_reason == "idle"
    assert row(never_used).revoked_by is None
    assert lookup(never_used) == agent_tokens.Refusal("token_revoked", "idle")

    used_long_ago = issue(world)
    set_token(used_long_ago, created_at=_ago(days=200), last_used_at=_ago(days=91))
    assert lookup(used_long_ago) == agent_tokens.Refusal("token_revoked", "idle")

    used_lately = issue(world)
    set_token(used_lately, created_at=_ago(days=200), last_used_at=_ago(days=89))
    assert isinstance(lookup(used_lately), agent_tokens.AgentAccess)


def test_touch_writes_the_first_use_then_every_five_minutes(
    world: SimpleNamespace,
) -> None:
    token = issue(world)
    found = lookup(token)
    assert isinstance(found, agent_tokens.AgentAccess)
    assert agent_tokens.is_stale(found)
    assert agent_tokens.touch(found.token_id) is True
    assert row(token).last_used_at is not None
    assert agent_tokens.touch(found.token_id) is False
    again = lookup(token)
    assert isinstance(again, agent_tokens.AgentAccess)
    assert again.last_used_at == row(token).last_used_at
    assert not agent_tokens.is_stale(again)
    set_token(token, last_used_at=_ago(minutes=6))
    stale = lookup(token)
    assert isinstance(stale, agent_tokens.AgentAccess) and agent_tokens.is_stale(stale)
    assert agent_tokens.touch(stale.token_id) is True
    # A revoked token is never touched.
    set_token(token, last_used_at=_ago(minutes=6), revoked_at=_ago(minutes=1))
    set_token(token, revoked_reason="revoked")
    assert agent_tokens.touch(stale.token_id) is False


# ---------------------------------------------------------------------------
# #3 the live limit
# ---------------------------------------------------------------------------


def test_the_twenty_first_live_token_is_refused(world: SimpleNamespace) -> None:
    assert agent_tokens.MAX_LIVE == 20
    tokens = [issue(world, name=f"t{n}") for n in range(agent_tokens.MAX_LIVE)]
    with pytest.raises(agent_tokens.TokenLimit):
        issue(world)
    assert live_count(world.ids["api"]) == 20
    # The limit is per project.
    issue(world, "web")
    # A revoked token frees a place; an idle-revoked one too.
    with portal_db.get_session() as db:
        assert agent_tokens.revoke(
            db, row(tokens[0]).uid, project_id=world.ids["api"], by=world.admin
        )
    issue(world)
    with pytest.raises(agent_tokens.TokenLimit):
        issue(world)
    set_token(tokens[1], created_at=_ago(days=91))
    assert lookup(tokens[1]) == agent_tokens.Refusal("token_revoked", "idle")
    issue(world)
    assert live_count(world.ids["api"]) == 20


# ---------------------------------------------------------------------------
# #4 revoke, revoke_for_*, sweep
# ---------------------------------------------------------------------------


def test_revoke_only_a_live_token_of_the_named_project(world: SimpleNamespace) -> None:
    token = issue(world)
    uid = row(token).uid
    with portal_db.get_session() as db:
        assert not agent_tokens.revoke(
            db, uid, project_id=world.ids["web"], by=world.admin
        )
        assert not agent_tokens.revoke(
            db, uid, project_id=world.ids["lib"], by=world.admin
        )
        assert not agent_tokens.revoke(
            db, "no-such-uid", project_id=world.ids["api"], by=world.admin
        )
    assert row(token).revoked_at is None
    with portal_db.get_session() as db:
        assert agent_tokens.revoke(db, uid, project_id=world.ids["api"], by=world.admin)
    stored = row(token)
    assert (stored.revoked_reason, stored.revoked_by) == ("revoked", world.admin)
    assert stored.revoked_at is not None
    with portal_db.get_session() as db:
        assert not agent_tokens.revoke(
            db, uid, project_id=world.ids["api"], by=world.admin
        )
    assert row(token).revoked_at == stored.revoked_at


def test_revoke_for_project_and_org(world: SimpleNamespace) -> None:
    api, web, lib = issue(world), issue(world, "web"), issue(world, "lib")
    with portal_db.get_session() as db:
        assert agent_tokens.revoke_for_project(db, world.ids["api"], "project_deleted")
        assert (
            agent_tokens.revoke_for_project(db, world.ids["api"], "project_deleted")
            == 0
        )
    assert row(api).revoked_reason == "project_deleted"
    assert row(web).revoked_at is None and row(lib).revoked_at is None
    with portal_db.get_session() as db:
        assert agent_tokens.revoke_for_org(db, world.orgs["acme"], "org_deleted") == 1
    assert row(api).revoked_reason == "project_deleted"
    assert row(web).revoked_reason == "org_deleted"
    assert row(lib).revoked_at is None


def test_sweep_revokes_idle_and_project_less_rows_and_purges_old_ones(
    world: SimpleNamespace,
) -> None:
    fresh = issue(world)
    set_token(fresh, created_at=_ago(hours=2))
    never_used = issue(world)
    set_token(never_used, created_at=_ago(days=91))
    used_long_ago = issue(world)
    set_token(used_long_ago, created_at=_ago(days=200), last_used_at=_ago(days=91))
    used_lately = issue(world)
    set_token(used_lately, created_at=_ago(days=200), last_used_at=_ago(days=1))
    orphan = issue(world, "web")
    set_token(orphan, project_id=None)
    recent = issue(world, "lib")
    set_token(recent, revoked_at=_ago(days=29), revoked_reason="revoked")
    old = issue(world, "lib")
    set_token(old, revoked_at=_ago(days=31), revoked_reason="revoked")
    old_orphan = issue(world, "lib")
    set_token(
        old_orphan,
        revoked_at=_ago(days=31),
        revoked_reason="project_deleted",
        project_id=None,
        org_id=None,
    )

    assert agent_tokens.sweep() == (3, 2)

    assert row(fresh).revoked_at is None and row(used_lately).revoked_at is None
    assert row(never_used).revoked_reason == "idle"
    assert row(used_long_ago).revoked_reason == "idle"
    assert row(orphan).revoked_reason == "project_deleted"
    assert row(recent).revoked_reason == "revoked"
    with portal_db.get_session() as db:
        hashes = set(db.exec(select(AgentToken.token_hash)).all())
    assert hash_token(old) not in hashes and hash_token(old_orphan) not in hashes
    assert agent_tokens.sweep() == (0, 0)


# ---------------------------------------------------------------------------
# #5 redaction
# ---------------------------------------------------------------------------


def test_token_pattern_redacts_an_agent_token(world: SimpleNamespace) -> None:
    token = issue(world)
    assert TOKEN_PATTERN.search(token)
    text = f"Authorization: Bearer {token} sent"
    assert redact_tokens(text) == "Authorization: Bearer wga_*** sent"
    assert token not in redact_tokens(text)
    # The other kinds still redact; a short `wga_` word is left alone.
    assert redact_tokens("wgc_" + "b" * 43) == "wgc_***"
    assert redact_tokens("ghs_" + "c" * 36) == "ghs_***"
    assert redact_tokens("see wga_x") == "see wga_x"


def test_a_note_with_an_agent_token_is_refused(world: SimpleNamespace) -> None:
    token = issue(world)
    with pytest.raises(WhyGraphError) as caught:
        refuse_secret_text(f"use {token} for the endpoint")
    assert caught.value.code == "note_invalid"
    assert token not in str(caught.value)
    refuse_secret_text("the agent endpoint takes a wga_ token")


# ---------------------------------------------------------------------------
# The hourly task
# ---------------------------------------------------------------------------


class _Stop(Exception):
    pass


@pytest.mark.parametrize("failing", ["connections", "agent_tokens"])
def test_one_failed_sweep_does_not_stop_the_other(
    failing: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from whygraph.portal import app as app_mod

    ran: list[str] = []

    def sweeper(name: str):  # noqa: ANN202
        def sweep() -> tuple[int, int]:
            ran.append(name)
            if name == failing:
                raise RuntimeError("database down")
            return (1, 2)

        return sweep

    async def stop(_seconds: float) -> None:
        raise _Stop

    monkeypatch.setattr(app_mod.connections, "sweep", sweeper("connections"))
    monkeypatch.setattr(app_mod.agent_tokens, "sweep", sweeper("agent_tokens"))
    monkeypatch.setattr(app_mod.anyio, "sleep", stop)
    with caplog.at_level("INFO", logger=app_mod._log.name):
        with pytest.raises(_Stop):
            anyio.run(app_mod._sweep_connections)
    assert ran == ["connections", "agent_tokens"]
    messages = [r.getMessage() for r in caplog.records]
    other = "agent token" if failing == "connections" else "connection token"
    assert any(m.startswith(f"{other} sweep: 1 ") for m in messages), messages
    assert any(m.endswith("sweep failed") for m in messages), messages
