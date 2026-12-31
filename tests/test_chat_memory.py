"""Chat's private drafts and the notes they become (plan 87).

Three layers: ``notes.check_proposal`` (the dry run), ``ToolRegistry``'s two
drafting tools with the storage behind them, and the draft routes through a
production portal with several members of one project, which is where the
privacy of a draft is decided.
"""

# ruff: noqa: F811 -- pytest fixtures are imported

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlmodel import col, select

from test_mcp_notes import (  # noqa: F401 -- `project` is a fixture
    PROJECT,
    _confirmed,
    _index,
    _insert,
    _propose,
    _row,
    _set,
    project,
)
from test_portal_app import (  # noqa: F401 -- fixtures
    env,
    github_fake,
    manual_ctx,
    production_env,
)
from test_portal_members import team  # noqa: F401 -- fixture
from test_portal_notes import N, api, call, propose  # noqa: F401 -- `api` is a fixture
from whygraph.chat.harness import build_system_prompt
from whygraph.chat.tools import ToolRegistry
from whygraph.core.context import use_actor, use_project
from whygraph.db import get_session
from whygraph.db.models import ChatDraft, ChatPreference, ChatSession, ProjectNote
from whygraph.mcp import notes
from whygraph.mcp.errors import WhyGraphError
from whygraph.serve import chat as serve_chat
from whygraph.serve import chat_memory
from whygraph.serve.errors import ServeError
from whygraph.services.llm.chat import TextDelta, TurnDone

TOKEN = "ghp_" + "a" * 36
FACT = "Retries are capped at three."
RANGE = {"kind": "range", "path": "src/chat/x.py", "line_start": 2, "line_end": 3}


def _drafts() -> list[ChatDraft]:
    with get_session() as session:
        rows = list(session.exec(select(ChatDraft)).all())
        session.expunge_all()
    return rows


def _session(owner: str = "u1") -> int:
    now = "2026-10-30T10:00:00+00:00"
    with get_session() as session:
        row = ChatSession(
            title="t",
            provider="openai",
            model="m",
            owner_uid=owner,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        return int(row.id or 0)


# ---------------------------------------------------------------------------
# The dry run
# ---------------------------------------------------------------------------


def test_check_proposal_writes_nothing_and_cleans(project) -> None:
    checked = notes.check_proposal(
        f"  {FACT} ", "decision", {"kind": "symbol", "qualified_name": "pkg.a"}
    )
    assert (checked.body, checked.kind) == (FACT, "decision")
    assert checked.anchor == {"kind": "symbol", "qualified_name": "pkg.a"}
    assert checked.shown_anchor["path"] == "src/pkg/a.py"
    assert (checked.duplicate_id, checked.supersedes_id) == (None, None)
    with get_session() as session:
        assert session.exec(select(ProjectNote)).all() == []


@pytest.mark.parametrize("kind", ["instruction", "purpose", "nonsense"])
def test_check_proposal_refuses_kinds_chat_may_not_write(project, kind) -> None:
    with pytest.raises(WhyGraphError) as caught:
        notes.check_proposal(FACT, kind, PROJECT)
    assert caught.value.code == "note_invalid"


def test_check_proposal_refuses_a_token(project) -> None:
    with pytest.raises(WhyGraphError) as caught:
        notes.check_proposal(f"use {TOKEN}", "decision", PROJECT)
    assert caught.value.code == "note_invalid" and TOKEN not in str(caught.value)


def test_check_proposal_reports_a_confirmed_duplicate_only(project) -> None:
    _propose(FACT, actor="u2")
    assert notes.check_proposal(FACT, "decision", PROJECT).duplicate_id is None
    other = _confirmed(PROJECT, "Another fact.")
    found = notes.check_proposal("Another  fact.", "decision", PROJECT)
    assert found.duplicate_id == other


def test_replaces_takes_over_the_old_notes_anchor(project) -> None:
    wide = _confirmed(PROJECT, "Old fact.")
    checked = notes.check_proposal(
        FACT, "decision", {"kind": "path", "path": "README.md"}, replaces=wide
    )
    assert checked.anchor == {"kind": "project"}
    assert checked.supersedes_id == wide


@pytest.mark.parametrize(
    "which", ["proposed", "retired", "instruction", "purpose", 999]
)
def test_replaces_refuses_every_other_note_with_one_message(project, which) -> None:
    if which == "proposed":
        target = _propose("Pending.")["id"]
    elif which == "retired":
        target = _confirmed(PROJECT, "Gone.")
        notes.retire(
            target, reason="outdated", actor_uid="u2", actor_can_configure=True
        )
    elif which == 999:
        target = 999
    else:
        target = _insert(kind=which, status="confirmed", confirmed_by="u2")
    with pytest.raises(WhyGraphError) as caught:
        notes.check_proposal(FACT, "decision", PROJECT, replaces=target)
    assert caught.value.code == "note_invalid"
    assert "must be the id of a confirmed" in str(caught.value)


def test_replaces_on_a_moved_range_needs_its_new_lines(project) -> None:
    old = _confirmed(RANGE, "Old fact.")
    same = notes.check_proposal(FACT, "decision", replaces=old)
    assert same.anchor == RANGE
    path = project.root / "src/chat/x.py"
    path.write_text("new first line\n" + path.read_text())
    for anchor in (None, PROJECT, {**RANGE, "path": "src/pkg/a.py"}):
        with pytest.raises(WhyGraphError, match="lines of the note you replace"):
            notes.check_proposal(FACT, "decision", anchor, replaces=old)
    moved = {**RANGE, "line_start": 3, "line_end": 4}
    assert notes.check_proposal(FACT, "decision", moved, replaces=old).anchor == moved


def test_replaces_refuses_an_anchor_that_is_gone(project) -> None:
    symbol = _confirmed({"kind": "symbol", "qualified_name": "pkg.a"}, "Old fact.")
    path = _confirmed({"kind": "path", "path": "README.md"}, "Older fact.")
    _index(project.root, [])
    (project.root / "README.md").unlink()
    for note_id in (symbol, path):
        with pytest.raises(WhyGraphError, match="without replaces"):
            notes.check_proposal(FACT, "decision", replaces=note_id)


def test_before_commit_failure_rolls_the_note_back(project) -> None:
    def refuse(session, row, duplicate) -> None:  # noqa: ANN001
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        _propose(FACT, before_commit=refuse)
    with get_session() as session:
        assert session.exec(select(ProjectNote)).all() == []


def test_list_notes_ids_stay_under_the_other_filters(project) -> None:
    good = _confirmed(PROJECT, "Kept.")
    pending = _propose("Pending.")["id"]
    found = notes.list_notes(status="confirmed", ids=[good, pending, 999])
    assert [n["id"] for n in found] == [good]
    assert notes.list_notes(ids=[]) == []


# ---------------------------------------------------------------------------
# The two tools
# ---------------------------------------------------------------------------


@pytest.fixture
def turn(project) -> Any:
    """A factory of one turn's registry for ``u1``'s chat, drafts wired."""
    session_id = _session()
    with use_actor("u1"):
        yield SimpleNamespace(
            session_id=session_id,
            registry=lambda: ToolRegistry(
                max_rationale_generations=0,
                save_draft=partial(chat_memory.save_draft, session_id, "u1"),
            ),
        )


def _call(registry: ToolRegistry, name: str, **arguments: Any) -> dict:
    return json.loads(registry.dispatch(name, arguments))


def _note(registry: ToolRegistry, body: str = FACT, **kw: Any) -> dict:
    return _call(
        registry,
        "propose_note",
        **{"body": body, "kind": "decision", "anchor": PROJECT, **kw},
    )


def test_propose_note_makes_a_private_draft_and_no_note(turn) -> None:
    text = turn.registry().dispatch(
        "propose_note", {"body": FACT, "kind": "decision", "anchor": PROJECT}
    )
    result = json.loads(text)
    assert list(result)[0] == "draft_uid" and len(result["draft_uid"]) == 36
    assert result["draft_uid"] in text[:100]
    assert (result["kind"], result["status"]) == ("note", "open")
    (draft,) = _drafts()
    assert (draft.owner_uid, draft.session_id) == ("u1", turn.session_id)
    with get_session() as session:
        assert session.exec(select(ProjectNote)).all() == []


def test_asking_again_reuses_the_open_draft(turn) -> None:
    first = _note(turn.registry())["draft_uid"]
    assert _note(turn.registry())["draft_uid"] == first
    assert _note(turn.registry(), "Something else.")["draft_uid"] != first
    assert len(_drafts()) == 2


def test_the_two_tools_share_a_budget_of_two(turn) -> None:
    registry = turn.registry()
    _note(registry)
    _call(registry, "suggest_preference", body="Answer in Bulgarian.")
    text, outcome = registry.dispatch_outcome(
        "suggest_preference", {"body": "Be short."}
    )
    assert json.loads(text)["status"] == "not_proposed" and outcome == "ok"
    assert _note(registry, "A third.")["status"] == "not_proposed"
    assert len(_drafts()) == 2


def test_without_a_draft_store_both_tools_refuse_and_write_nothing(
    turn, monkeypatch
) -> None:
    monkeypatch.setattr(notes, "propose", lambda *a, **k: pytest.fail("proposed"))
    registry = ToolRegistry(max_rationale_generations=0)
    assert "error" in _note(registry)
    assert "error" in _call(registry, "suggest_preference", body="Be short.")
    assert _drafts() == []


def test_basis_is_supported_only_after_a_tool_that_reads(turn) -> None:
    registry = turn.registry()
    registry.dispatch("get_repo_overview", {})  # the prompt runs this every turn
    registry.dispatch("find_notes", {})
    assert _note(registry, basis="supported")["basis"] == "not_checked"
    registry = turn.registry()
    registry.dispatch("read_file", {"path": "no/such/file.py"})  # a failed read
    assert _note(registry, "B.", basis="supported")["basis"] == "not_checked"
    registry = turn.registry()
    registry.dispatch("read_file", {"path": "README.md"})
    assert _note(registry, "C.", basis="supported")["basis"] == "supported"
    assert _note(registry, "D.")["basis"] == "not_checked"
    assert "error" in _note(turn.registry(), "E.", basis="certain")


def test_a_confirmed_duplicate_is_reported_and_a_pending_one_is_not(turn) -> None:
    known = _confirmed(PROJECT, FACT)
    result = _note(turn.registry())
    assert list(result)[0] == "note_id" and result["note_id"] == known
    assert result["duplicate"] is True and result["status"] == "confirmed"
    pending = _propose("Theirs.", actor="u2")["id"]
    result = _note(turn.registry(), "Theirs.")
    assert "draft_uid" in result and str(pending) not in json.dumps(
        {k: v for k, v in result.items() if k != "draft_uid"}
    )


@pytest.mark.parametrize(
    "body", ["", "   ", "two\nlines", "x" * 201, f"use {TOKEN}", 7]
)
def test_a_bad_preference_is_refused_without_quoting_it(turn, body) -> None:
    registry = turn.registry()
    result = _call(registry, "suggest_preference", body=body)
    assert "a preference must" in result["error"] and TOKEN not in result["error"]
    assert registry.proposals_used == 0 and _drafts() == []


def test_a_database_error_logs_its_class_only(turn, monkeypatch, caplog) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise OperationalError("INSERT", {"payload": FACT}, Exception(FACT))

    monkeypatch.setattr(chat_memory, "get_session", boom)
    with caplog.at_level(logging.DEBUG):
        result = _note(turn.registry())
    assert "busy" in result["error"]
    assert "OperationalError" in caplog.text and FACT not in caplog.text


def test_find_notes_ids_returns_confirmed_notes_only(turn) -> None:
    good = _confirmed(PROJECT, "Kept.")
    others = [
        _propose("Pending.")["id"],
        _insert(kind="instruction", status="confirmed", confirmed_by="u2"),
        _insert(status="retired"),
        999,
    ]
    result = _call(turn.registry(), "find_notes", ids=[*others, good])
    assert [n["id"] for n in result["notes"]] == [good]
    assert _call(turn.registry(), "find_notes", ids=others) == {"notes": []}
    assert "error" in _call(turn.registry(), "find_notes", ids=list(range(11)))


# ---------------------------------------------------------------------------
# The routes, through a production portal
# ---------------------------------------------------------------------------

C = N.removesuffix("/notes") + "/chat"
NARROW = {"kind": "path", "path": "sample.py"}


@pytest.fixture
def chat(api) -> SimpleNamespace:
    """``api`` plus a chat session of Dee's and a way to draft in it."""
    t = api
    t.ctx = manual_ctx(t.root, "api", "acme")
    with use_project(t.ctx):
        t.session_id = _session(t.uids["dee"])
    t.draft = partial(_draft, t)
    return t


def _draft(
    t: SimpleNamespace, body: str = FACT, anchor: dict = NARROW, **kw: Any
) -> str:
    """Draft a note as Dee's turn would; return its uid."""
    with use_project(t.ctx), use_actor(t.uids["dee"]):
        registry = ToolRegistry(
            max_rationale_generations=0,
            save_draft=partial(chat_memory.save_draft, t.session_id, t.uids["dee"]),
        )
        result = _note(registry, body, anchor=anchor, **kw)
    assert "draft_uid" in result, result
    return result["draft_uid"]


def _save(t: SimpleNamespace, uid: str, who: str = "dee", **body: Any) -> Any:
    return call(t, who, "POST", f"{C}/drafts/{uid}/save", json=body)


def _age(t: SimpleNamespace, uid: str, days: int) -> None:
    then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(
        timespec="seconds"
    )
    with use_project(t.ctx), get_session() as session:
        session.exec(
            update(ChatDraft).where(col(ChatDraft.uid) == uid).values(created_at=then)
        )


def test_no_other_member_can_reach_a_draft_before_it_is_saved(chat) -> None:
    """Target 4 of the plan: not by a route, a list, a count or a tool."""
    t = chat
    before = {
        who: call(t, who, "GET", N.removesuffix("/notes") + "/overview").json()
        for who in ("ben", "cy", "finn")
    }
    uid = t.draft("Only Dee may read this sentence.")
    for who in ("ben", "cy", "finn"):  # the owner and an admin too
        for method, path in (("GET", ""), ("POST", "/save"), ("POST", "/dismiss")):
            kw = {"json": {}} if method == "POST" else {}
            answer = call(t, who, method, f"{C}/drafts/{uid}{path}", **kw)
            assert answer.status_code == 404, (who, path, answer.text)
            assert answer.json()["code"] == "not_found"
            assert "Dee" not in answer.text
        assert call(t, who, "GET", N).json() == []
        assert call(t, who, "GET", f"{N}/summary").json()["proposed"] == 0
        target = call(
            t,
            who,
            "GET",
            f"{N}/for-target",
            params={"path": "sample.py", "line_start": 1, "line_end": 2},
        )
        assert target.json() == []
        after = call(t, who, "GET", N.removesuffix("/notes") + "/overview").json()
        assert after.get("notes") == before[who].get("notes")
        assert "Only Dee may read" not in json.dumps(after)
        with use_project(t.ctx), use_actor(t.uids[who]):
            assert _call(ToolRegistry(), "find_notes") == {"notes": []}
    mine = call(t, "dee", "GET", f"{C}/drafts/{uid}").json()
    assert mine["status"] == "open"
    assert mine["note"]["body"] == "Only Dee may read this sentence."
    assert mine["note"]["anchor"] == NARROW and mine["note"]["replaces"] is None


def test_save_then_confirm_makes_a_confirmed_note(chat) -> None:
    t = chat
    uid = t.draft()
    saved = _save(t, uid)
    assert saved.status_code == 200, saved.text
    view = saved.json()
    assert (view["status"], view["outcome"]) == ("saved", "created")
    assert view["note_status"] == "proposed" and FACT not in saved.text
    note = call(t, "dee", "GET", f"{N}/{view['note_id']}").json()
    assert note["source"] == "chat" and note["origin"] == f"chat:{t.session_id}"
    assert note["proposed_by"] == t.uids["dee"] and note["body"] == FACT
    done = call(t, "dee", "POST", f"{N}/{view['note_id']}/confirm", json={})
    assert done.status_code == 200 and done.json()["status"] == "confirmed"
    # A retry answers with the first result and ignores its new text.
    again = _save(t, uid, body="Another text.").json()
    assert (again["outcome"], again["note_id"]) == ("created", view["note_id"])
    assert again["note_status"] == "confirmed"
    assert [n["body"] for n in call(t, "ben", "GET", N).json()] == [FACT]
    with use_project(t.ctx):
        (row,) = _drafts()
        assert json.loads(row.payload) == {"outcome": "created"}


def test_save_takes_the_edited_text_and_refuses_a_token_in_it(chat) -> None:
    t = chat
    uid = t.draft()
    bad = _save(t, uid, body=f"use {TOKEN}")
    assert bad.status_code == 400 and bad.json()["code"] == "note_invalid"
    assert TOKEN not in bad.text
    assert _save(t, uid, body="").json()["code"] == "note_invalid"
    assert call(t, "dee", "GET", f"{C}/drafts/{uid}").json()["status"] == "open"
    good = _save(t, uid, body="Retries are capped at five.").json()
    note = call(t, "dee", "GET", f"{N}/{good['note_id']}").json()
    assert note["body"] == "Retries are capped at five."


def test_every_duplicate_outcome(chat) -> None:
    t = chat
    # Another member's pending note: found on save, never confirmed by the page.
    theirs, mine = t.draft("A."), t.draft("B.")
    own_other = t.draft("C.")
    known = t.draft("D.")
    propose(t, "finn", NARROW, "A.")
    a = _save(t, theirs).json()
    assert (a["outcome"], a["note_status"]) == ("other_pending", "proposed")
    # Dee's own: the same kind, then another kind.
    body = {"body": "B.", "kind": "decision", "anchor": NARROW}
    assert call(t, "dee", "POST", N, json=body).status_code == 201
    assert _save(t, mine).json()["outcome"] == "own_pending"
    propose(t, "dee", NARROW, "C.")  # a constraint
    assert _save(t, own_other).json()["outcome"] == "own_other"
    # Confirmed between the draft and the click.
    nid = propose(t, "finn", NARROW, "D.")["id"]
    assert call(t, "ben", "POST", f"{N}/{nid}/confirm", json={}).status_code == 200
    d = _save(t, known).json()
    assert (d["outcome"], d["note_id"]) == ("confirmed", nid)
    assert "own_other" not in chat_memory.AUTO_CONFIRM_OUTCOMES
    assert "other_pending" not in chat_memory.AUTO_CONFIRM_OUTCOMES


def test_dismiss_clears_the_text_and_closes_the_draft(chat) -> None:
    t = chat
    uid = t.draft()
    path = f"{C}/drafts/{uid}/dismiss"
    for _ in range(2):
        gone = call(t, "dee", "POST", path)
        assert gone.status_code == 200 and gone.json()["status"] == "dismissed"
        assert FACT not in gone.text
    with use_project(t.ctx):
        assert [row.payload for row in _drafts()] == ["{}"]
    refused = _save(t, uid)
    assert (refused.status_code, refused.json()["code"]) == (409, "draft_closed")
    saved = t.draft("Another.")
    assert _save(t, saved).status_code == 200
    late = call(t, "dee", "POST", f"{C}/drafts/{saved}/dismiss")
    assert (late.status_code, late.json()["code"]) == (409, "draft_closed")
    assert call(t, "dee", "GET", N).json()[0]["body"] == "Another."


@pytest.mark.parametrize("winner", ["dismiss", "delete"])
def test_a_save_that_loses_the_race_leaves_no_note(chat, monkeypatch, winner) -> None:
    t = chat
    uid = t.draft()
    real = notes.propose

    def slow(*args: Any, **kwargs: Any) -> Any:
        """Another tab closes the draft after this one read it."""
        monkeypatch.setattr(notes, "propose", real)
        if winner == "dismiss":
            row = chat_memory._load(uid, t.uids["dee"])
            with get_session() as session:
                chat_memory.close_draft(session, row, "dismissed", {})
        else:
            from whygraph.serve.chat import delete_session_rows

            with get_session() as session:
                delete_session_rows(session, [t.session_id])
        return real(*args, **kwargs)

    monkeypatch.setattr(notes, "propose", slow)
    answer = _save(t, uid)
    expected = (409, "draft_closed") if winner == "dismiss" else (404, "not_found")
    assert (answer.status_code, answer.json()["code"]) == expected
    assert call(t, "dee", "GET", N).json() == []


def test_a_range_draft_whose_lines_changed_is_stale(chat) -> None:
    t = chat
    anchor = {"kind": "range", "path": "sample.py", "line_start": 1, "line_end": 1}
    uid = t.draft(anchor=anchor)
    sample = t.root / "sample.py"
    original = sample.read_text()
    sample.write_text("# something else\n" + original)
    stale = _save(t, uid)
    assert (stale.status_code, stale.json()["code"]) == (409, "draft_stale")
    assert call(t, "dee", "GET", N).json() == []
    sample.write_text(original)
    assert _save(t, uid).json()["outcome"] == "created"


def test_an_old_open_draft_is_gone_and_the_next_one_sweeps_it(chat) -> None:
    t = chat
    old, saved = t.draft("Old."), t.draft("Saved.")
    assert _save(t, saved).status_code == 200
    for uid in (old, saved):
        _age(t, uid, 31)
    assert call(t, "dee", "GET", f"{C}/drafts/{old}").status_code == 404
    assert _save(t, old).status_code == 404
    with use_project(t.ctx):
        assert len(_drafts()) == 2  # a read deletes nothing
    fresh = t.draft("Fresh.")
    with use_project(t.ctx):
        assert {row.uid for row in _drafts()} == {saved, fresh}
    assert call(t, "dee", "GET", f"{C}/drafts/{saved}").json()["status"] == "saved"


def test_a_wide_draft_still_needs_a_second_person(chat) -> None:
    t = chat
    view = _save(t, t.draft(anchor={"kind": "project"})).json()
    path = f"{N}/{view['note_id']}/confirm"
    refused = call(t, "dee", "POST", path, json={})
    assert refused.json()["code"] == "note_needs_second_confirmer"
    assert call(t, "finn", "POST", path, json={}).status_code == 200


def test_a_replacement_supersedes_the_old_note_on_confirm(chat) -> None:
    t = chat
    old = propose(t, "dee", NARROW, "Retries are capped at two.")["id"]
    call(t, "dee", "POST", f"{N}/{old}/confirm", json={})
    uid = t.draft(replaces=old)
    shown = call(t, "dee", "GET", f"{C}/drafts/{uid}").json()["note"]["replaces"]
    assert (shown["id"], shown["body"]) == (old, "Retries are capped at two.")
    view = _save(t, uid).json()
    done = call(t, "dee", "POST", f"{N}/{view['note_id']}/confirm", json={})
    assert done.status_code == 200, done.text
    assert call(t, "dee", "GET", f"{N}/{old}").json()["retire_reason"] == "superseded"


def test_a_spent_note_limit_leaves_the_draft_open(chat, monkeypatch) -> None:
    t = chat
    uid = t.draft()
    monkeypatch.setattr(notes, "MAX_AGENT_PROPOSALS_PER_USER_PER_DAY", 0)
    full = _save(t, uid)
    assert (full.status_code, full.json()["code"]) == (429, "note_limit")
    assert call(t, "dee", "GET", f"{C}/drafts/{uid}").json()["status"] == "open"


def test_a_removed_note_leaves_a_saved_draft_readable(chat) -> None:
    t = chat
    uid = t.draft()
    view = _save(t, uid).json()
    with use_project(t.ctx), get_session() as session:
        session.delete(session.get(ProjectNote, view["note_id"]))
    assert call(t, "dee", "GET", f"{C}/drafts/{uid}").json()["note_status"] is None


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------

P = f"{C}/preferences"
SHORT = "Be short."


def _add(t: SimpleNamespace, body: str = SHORT, who: str = "dee") -> Any:
    return call(t, who, "POST", P, json={"body": body})


def _listed(t: SimpleNamespace, who: str = "dee") -> list[tuple[str, bool]]:
    found = call(t, who, "GET", P).json()["preferences"]
    return [(row["body"], row["enabled"]) for row in found]


def _preference_draft(t: SimpleNamespace, body: str = SHORT) -> str:
    """Draft a preference as Dee's turn would; return its uid."""
    with use_project(t.ctx), use_actor(t.uids["dee"]):
        registry = ToolRegistry(
            max_rationale_generations=0,
            save_draft=partial(chat_memory.save_draft, t.session_id, t.uids["dee"]),
        )
        return _call(registry, "suggest_preference", body=body)["draft_uid"]


def test_preferences_are_listed_added_changed_and_deleted(chat) -> None:
    t = chat
    assert call(t, "dee", "GET", P).json() == {"preferences": [], "limit": 20}
    first = _add(t, f"  {SHORT} ")
    assert first.status_code == 201, first.text
    row = first.json()
    assert set(row) == {"id", "body", "enabled", "created_at", "updated_at"}
    assert (row["body"], row["enabled"]) == (SHORT, True)
    assert _add(t, "Answer in Bulgarian.").status_code == 201
    path = f"{P}/{row['id']}"
    off = call(t, "dee", "PATCH", path, json={"enabled": False})
    assert off.status_code == 200 and off.json()["enabled"] is False
    assert call(t, "dee", "PATCH", path, json={}).json() == off.json()
    again = _add(t)  # an identical one is switched on, not doubled
    assert (again.status_code, again.json()["id"]) == (200, row["id"])
    assert again.json()["enabled"] is True
    both = call(t, "dee", "PATCH", path, json={"body": "Terse.", "enabled": False})
    assert (both.json()["body"], both.json()["enabled"]) == ("Terse.", False)
    assert _listed(t) == [("Terse.", False), ("Answer in Bulgarian.", True)]
    gone = call(t, "dee", "DELETE", path)
    assert gone.status_code == 204 and gone.content == b""
    assert _listed(t) == [("Answer in Bulgarian.", True)]


def test_preference_refusals(chat) -> None:
    t = chat
    one, two = _add(t, "One.").json(), _add(t, "Two.").json()
    path = f"{P}/{two['id']}"
    for body in ("", "two\nlines", "x" * 201, f"use {TOKEN}"):
        for answer in (
            _add(t, body),
            call(t, "dee", "PATCH", path, json={"body": body}),
        ):
            assert (answer.status_code, answer.json()["code"]) == (
                400,
                "preference_invalid",
            ), body
            assert TOKEN not in answer.text
    taken = call(t, "dee", "PATCH", path, json={"body": one["body"]})
    assert (taken.status_code, taken.json()["code"]) == (409, "preference_exists")
    assert call(t, "dee", "PATCH", path, json={"owner_uid": "x"}).status_code == 422
    assert call(t, "dee", "POST", P, json={}).status_code == 422
    for method, kw in (("PATCH", {"json": {"enabled": False}}), ("DELETE", {})):
        missing = call(t, "dee", method, f"{P}/999", **kw)
        assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert _listed(t) == [("One.", True), ("Two.", True)]


def test_members_never_see_change_or_delete_each_others_preferences(chat) -> None:
    t = chat
    row = _add(t, "Only Dee prefers this.").json()
    for who in ("ben", "cy", "finn"):  # the owner and an admin too
        assert _listed(t, who) == []
        for method, kw in (("PATCH", {"json": {"enabled": False}}), ("DELETE", {})):
            answer = call(t, who, method, f"{P}/{row['id']}", **kw)
            assert (answer.status_code, answer.json()["code"]) == (404, "not_found")
    assert _add(t, "Only Dee prefers this.", "finn").status_code == 201
    assert _listed(t) == [("Only Dee prefers this.", True)]


def test_a_caller_without_a_uid_owns_nothing() -> None:
    request = SimpleNamespace(scope={})
    with pytest.raises(ServeError) as caught:
        chat_memory.list_preferences(request)  # type: ignore[arg-type]
    assert caught.value.status == 404
    assert chat_memory.enabled_preferences(None) == []


def test_the_limit_holds_for_a_post_and_a_saved_draft(chat) -> None:
    t = chat
    uid = _preference_draft(t, "The twenty-first.")
    first = _add(t, "Number 0.").json()
    for number in range(1, 20):
        assert _add(t, f"Number {number}.").status_code == 201
    off = {"enabled": False}  # a disabled one still counts
    assert call(t, "dee", "PATCH", f"{P}/{first['id']}", json=off).status_code == 200
    for answer in (_add(t, "One too many."), _save(t, uid)):
        assert (answer.status_code, answer.json()["code"]) == (409, "preference_limit")
    assert call(t, "dee", "GET", f"{C}/drafts/{uid}").json()["status"] == "open"
    assert _add(t, "Number 0.").status_code == 200  # an identical one still fits
    assert len(_listed(t)) == 20
    assert call(t, "dee", "DELETE", f"{P}/{first['id']}").status_code == 204
    assert _save(t, uid).json()["outcome"] == "created"


def test_saving_a_preference_draft(chat) -> None:
    t = chat
    uid = _preference_draft(t)
    bad = _save(t, uid, body=f"use {TOKEN}")
    assert (bad.status_code, bad.json()["code"]) == (400, "preference_invalid")
    assert TOKEN not in bad.text and _listed(t) == []
    view = _save(t, uid, body="Be very short.").json()
    assert (view["status"], view["outcome"]) == ("saved", "created")
    assert view["note_id"] is None and view["preference_id"]
    again = _save(t, uid, body="Another.").json()
    assert (again["outcome"], again["preference_id"]) == (
        "created",
        view["preference_id"],
    )
    assert _listed(t) == [("Be very short.", True)]
    with use_project(t.ctx):
        (draft,) = _drafts()
        assert json.loads(draft.payload) == {"outcome": "created"}


def test_saving_a_draft_equal_to_a_disabled_preference_switches_it_on(chat) -> None:
    t = chat
    row = _add(t).json()
    call(t, "dee", "PATCH", f"{P}/{row['id']}", json={"enabled": False})
    view = _save(t, _preference_draft(t)).json()
    assert (view["outcome"], view["preference_id"]) == ("existing", row["id"])
    assert _listed(t) == [(SHORT, True)]


def test_a_preference_save_that_loses_the_race_adds_nothing(chat, monkeypatch) -> None:
    t = chat
    uid = _preference_draft(t)
    real = chat_memory._save_preference

    def slow(row: ChatDraft, edited: str | None) -> None:
        with get_session() as session:
            chat_memory.close_draft(session, row, "dismissed", {})
        real(row, edited)

    monkeypatch.setattr(chat_memory, "_save_preference", slow)
    refused = _save(t, uid)
    assert (refused.status_code, refused.json()["code"]) == (409, "draft_closed")
    with use_project(t.ctx), get_session() as session:
        assert session.exec(select(ChatPreference)).all() == []


def test_preferences_end_the_second_system_message_only(turn) -> None:
    registry = turn.registry()
    plain = build_system_prompt(registry)
    listed = ["Answer in Bulgarian.", 'Say "why" - кратко.']
    first, second = build_system_prompt(registry, preferences=listed)
    assert first.content == plain[0].content
    head, block = second.content.split("\n\n## This user's preferences\n")
    assert head == plain[1].content
    rule, data = block.split("\n")
    assert "language, format, length and focus only" in rule
    assert json.loads(data) == listed and "кратко" in data
    assert build_system_prompt(registry, preferences=[])[1] == plain[1]


def test_a_turn_uses_its_owners_enabled_preferences(chat, monkeypatch, caplog) -> None:
    t = chat
    off = _add(t, "Disabled one.").json()
    call(t, "dee", "PATCH", f"{P}/{off['id']}", json={"enabled": False})
    _add(t, "Dee one.")
    _add(t, "Finn one.", "finn")
    seen: list[Any] = []

    def fake_run_turn(*, client, history, registry=None, preferences=(), **kwargs):
        seen.append(list(preferences))
        yield TextDelta(text="ok")
        yield TurnDone("stop", 1, 1)

    monkeypatch.setattr(serve_chat, "run_turn", fake_run_turn)
    monkeypatch.setattr(serve_chat, "make_chat_client", lambda *a, **k: object())
    monkeypatch.setattr(serve_chat, "_require_key", lambda provider: None)
    path = f"{C}/sessions/{t.session_id}/messages"
    assert call(t, "dee", "POST", path, json={"content": "hi"}).status_code == 200
    assert seen == [["Dee one."]]

    def boom() -> None:
        raise OperationalError("SELECT", {}, Exception("Dee one."))

    monkeypatch.setattr(chat_memory, "get_session", boom)
    with caplog.at_level(logging.DEBUG):
        answer = call(t, "dee", "POST", path, json={"content": "again"})
    assert answer.status_code == 200 and '"ok"' in answer.text
    assert seen[-1] == []
    assert "OperationalError" in caplog.text and "Dee one." not in caplog.text
