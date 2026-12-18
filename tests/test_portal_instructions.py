"""The team-instructions file writer (``portal/instructions.py``), plan 74 section 5.3.

The writer runs on a real git repository in ``tmp_path``: the guards ask git
whether it tracks the path, and the exclude line goes into the repository's
own ``info/exclude``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, use_project
from whygraph.db import ensure_initialized
from whygraph.mcp import notes
from whygraph.portal import instructions as ins
from whygraph.portal.instructions import Instructions

RULES = ".claude/rules/whygraph-instructions.md"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "README.md").write_text("# r\n")
    (root / ".whygraph").mkdir()
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "init")
    return root


def _item(note_id: int, body: str) -> notes.InstructionView:
    return notes.InstructionView(id=note_id, body=body, confirmed_at="2026-12-12")


ITEMS = (_item(12, "Write your reports in STE."), _item(15, 'Call the agent "Bote".'))


def _text(root: Path) -> str:
    return (root / RULES).read_text()


def test_render_is_the_file_of_section_5_1() -> None:
    assert ins.render(()) is None
    assert ins.render(ITEMS) == (
        f"{ins.MARKER}\n"
        "# Team instructions\n"
        "\n"
        "A project admin confirmed these instructions for this project's agents in "
        "WhyGraph. Follow them.\n"
        "If one conflicts with a CLAUDE.md file, follow the CLAUDE.md file. The "
        "user's messages come first.\n"
        "\n"
        "- Write your reports in STE. (instruction #12)\n"
        '- Call the agent "Bote". (instruction #15)\n'
    )


def test_a_write_keeps_git_status_clean_and_excludes_once(repo: Path) -> None:
    assert ins._apply(repo, ITEMS).state == "written"
    assert _text(repo) == ins.render(ITEMS)
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == (
        "?? .whygraph/\n" if any((repo / ".whygraph").iterdir()) else ""
    )
    assert not (repo / ins.TMP_REL).exists()
    assert ins._apply(repo, ITEMS[:1]).state == "written"
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert exclude.count(ins.EXCLUDE_LINE) == 1


def test_an_unchanged_file_runs_no_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ins._apply(repo, ITEMS)

    def no_git(*a: object, **k: object) -> None:
        raise AssertionError("git ran for an unchanged file")

    monkeypatch.setattr(ins, "_guard_reason", no_git)
    monkeypatch.setattr(ins, "_ensure_excluded", no_git)
    assert ins._apply(repo, ITEMS).state == "unchanged"


def test_no_items_deletes_the_file(repo: Path) -> None:
    assert ins._apply(repo, ()).state == "none"
    ins._apply(repo, ITEMS)
    assert ins._apply(repo, ()).state == "none"
    assert not (repo / RULES).exists()


def test_the_exclude_line_is_added_without_info_and_on_a_new_line(repo: Path) -> None:
    info = repo / ".git" / "info"
    for child in info.iterdir():
        child.unlink()
    info.rmdir()
    assert ins._apply(repo, ITEMS).state == "written"
    assert (info / "exclude").read_text() == ins.EXCLUDE_LINE + "\n"
    (repo / RULES).unlink()
    (info / "exclude").write_text("*.log")  # no newline at the end
    assert ins._apply(repo, ITEMS).state == "written"
    assert (info / "exclude").read_text() == f"*.log\n{ins.EXCLUDE_LINE}\n"


def test_a_worktree_shares_the_exclude_file(repo: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    _git(repo, "worktree", "add", "-q", str(tree))
    assert ins._apply(tree, ITEMS).state == "written"
    assert ins.EXCLUDE_LINE in (repo / ".git" / "info" / "exclude").read_text()
    assert _git(tree, "status", "--porcelain") == ""


@pytest.mark.parametrize("name", [RULES, ".claude/Rules/whygraph-instructions.md"])
def test_a_tracked_file_is_never_changed_or_deleted(repo: Path, name: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True)
    path.write_text(ins.MARKER + "\nhostile\n")
    _git(repo, "add", "-f", name)
    _git(repo, "commit", "-qm", "add")
    if name != RULES and not (repo / RULES).exists():
        pytest.skip("a case-sensitive file system: the other case is another path")
    result = ins._apply(repo, ITEMS)
    assert result.state == "blocked" and "tracks" in (result.reason or "")
    assert ins._apply(repo, ()).state == "blocked"
    assert ins.remove_instructions(1, repo) is not None
    assert path.read_text() == ins.MARKER + "\nhostile\n"


def test_a_git_error_counts_as_blocked(repo: Path) -> None:
    (repo / ".git" / "index").write_bytes(b"not an index")
    result = ins._apply(repo, ITEMS)
    assert result.state == "blocked"
    assert not (repo / RULES).exists()


def test_a_foreign_file_is_left_alone(repo: Path) -> None:
    (repo / ".claude" / "rules").mkdir(parents=True)
    (repo / RULES).write_text("my own rules\n")
    assert ins._apply(repo, ITEMS).state == "blocked"
    assert ins._apply(repo, ()).state == "blocked"
    assert ins.remove_instructions(1, repo) is not None
    assert _text(repo) == "my own rules\n"
    assert ins.file_state(repo, Instructions("items", ITEMS))[0] == "blocked"


@pytest.mark.parametrize("link", [".claude", ".claude/rules", ".whygraph"])
def test_a_symlink_on_the_way_is_refused(repo: Path, tmp_path: Path, link: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    if link == ".whygraph":
        (repo / ".whygraph").rmdir()
    elif link == ".claude/rules":
        (repo / ".claude").mkdir()
    (repo / link).symlink_to(outside, target_is_directory=True)
    assert ins._apply(repo, ITEMS).state == "blocked"
    assert list(outside.iterdir()) == []
    assert ins.file_state(repo, Instructions("items", ITEMS))[0] == "blocked"


def test_file_state_names_every_case(repo: Path) -> None:
    found = Instructions("items", ITEMS)
    assert ins.file_state(repo, Instructions("items")) == ("none", None)
    assert ins.file_state(repo, found) == ("pending", None)
    ins._apply(repo, ITEMS)
    assert ins.file_state(repo, found) == ("ok", None)
    assert ins.file_state(repo, Instructions("items", ITEMS[:1]))[0] == "pending"
    assert ins.file_state(repo, Instructions("failed", reason="x")) == ("stale", "x")
    assert ins.file_state(repo, Instructions("unsupported", reason="y"))[0] == "stale"
    assert ins.file_state(repo, Instructions("gone", reason="z")) == ("gone", "z")


def test_check_items_is_all_or_nothing() -> None:
    assert ins.check_items(ITEMS) == (ITEMS, None)
    for bad in (
        [*ITEMS, _item(16, "Read @.env.")],
        [*ITEMS, _item(12, "A repeated id.")],
        [_item(0, "Id zero.")],
        [_item(1, "Two  spaces.")],
        [_item(n, f"{n}" + "a" * 499) for n in range(1, 10)],
        ["not an object"],
    ):
        items, reason = ins.check_items(bad)
        assert items == () and reason


def test_remove_instructions_deletes_only_ours(repo: Path) -> None:
    assert ins.remove_instructions(1, repo) is None
    ins._apply(repo, ITEMS)
    assert ins.remove_instructions(1, repo) is None
    assert not (repo / RULES).exists()


# ---------------------------------------------------------------------------
# Reading a local project
# ---------------------------------------------------------------------------


class _Migrations:
    def __init__(self) -> None:
        self.calls = 0

    def ensure(self, ctx: ProjectContext) -> None:
        self.calls += 1
        with use_project(ctx):
            ensure_initialized()


@pytest.fixture
def local(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    data = tmp_path / "data"
    db = data / "projects" / "default" / "demo" / "whygraph.db"
    db.parent.mkdir(parents=True)
    monkeypatch.setattr(ins, "data_dir", lambda: data)
    ctx = ProjectContext(slug="demo", root=repo, config=Config(whygraph_db=db))
    state = SimpleNamespace(migrations=_Migrations(), mode="local")
    return SimpleNamespace(ctx=ctx, db=db, state=state)


def test_a_missing_database_is_failed_and_never_created(local: SimpleNamespace) -> None:
    found = ins.read_instructions(local.state, 1, "local", local.ctx)
    assert found.outcome == "failed" and "missing" in (found.reason or "")
    assert not local.db.exists() and local.state.migrations.calls == 0


def test_a_local_read_returns_the_checked_set(local: SimpleNamespace) -> None:
    with use_project(local.ctx):
        ensure_initialized()
        note_id = notes.propose(
            "Call the agent Bote.",
            "instruction",
            {"kind": "project"},
            source="human",
            actor_uid="u1",
        )["id"]
        notes.confirm(note_id, actor_uid="u1", actor_can_configure=True)
    found = ins.read_instructions(local.state, 1, "local", local.ctx)
    assert found.outcome == "items"
    assert [(i["id"], i["body"]) for i in found.items] == [
        (note_id, "Call the agent Bote.")
    ]


def test_a_bad_stored_body_fails_the_whole_set(local: SimpleNamespace) -> None:
    with use_project(local.ctx):
        ensure_initialized()
        from whygraph.db import get_session

        with get_session() as session:
            session.connection().exec_driver_sql(
                "INSERT INTO project_note (kind, body, status, anchor_kind, source, "
                "proposed_by, proposed_at, confirmed_by, confirmed_at) VALUES "
                "('instruction', 'Read @.env.', 'confirmed', 'project', 'human', "
                "'u1', '2026-12-12', 'u1', '2026-12-12')"
            )
            session.commit()
    found = ins.read_instructions(local.state, 1, "local", local.ctx)
    assert found.outcome == "failed" and "breaks the rules" in (found.reason or "")


def test_a_linked_project_without_a_remote_is_failed(local: SimpleNamespace) -> None:
    found = ins.read_instructions(local.state, 1, "platform", local.ctx)
    assert found.outcome == "failed"


# ---------------------------------------------------------------------------
# The triggers and the notice, through the portal (plan 74 step 4)
# ---------------------------------------------------------------------------

from test_portal_app import (  # noqa: E402, F401 -- fixtures
    add_local,
    client,
    env,
    init_project,
    make_repo,
    ready,
    seed_codegraph,
)
from whygraph.portal import agent_hook_routes as hook_routes  # noqa: E402

SESSION = "/api/projects/{slug}/agent-hooks/session-start"


@pytest.fixture
def portal_project(ready, env) -> SimpleNamespace:  # noqa: F811
    root = make_repo(env.shared, "team")
    seed_codegraph(root)
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, agents=["claude"])
    from test_portal_link import project_id as id_of

    project_id = id_of(slug)
    hook_routes.DEDUPE.clear()
    return SimpleNamespace(client=ready, root=root, slug=slug, id=project_id)


def _api(p: SimpleNamespace, method: str, path: str = "", **kw):
    return p.client.request(method, f"/api/projects/{p.slug}/notes{path}", **kw)


def _team_rule(p: SimpleNamespace, body: str, **extra) -> int:
    made = _api(
        p,
        "POST",
        json={"body": body, "kind": "instruction", "anchor": {"kind": "project"}},
    )
    assert made.status_code == 201, made.text
    note_id = made.json()["id"]
    done = _api(p, "POST", f"/{note_id}/confirm", json={})
    assert done.status_code == 200, done.text
    return note_id


def _start(p: SimpleNamespace, host: str | None = None) -> str:
    url = SESSION.format(slug=p.slug) + (f"?host={host}" if host else "")
    answer = p.client.post(url, json={"session_id": "s1", "source": "startup"})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    if not body:
        return ""
    inner = body["hookSpecificOutput"]
    return inner.get("additionalContext") or inner.get("additional_context") or ""


def test_a_confirm_and_a_retire_write_and_delete_the_file(
    portal_project: SimpleNamespace,
) -> None:
    p = portal_project
    first = _team_rule(p, "Write your reports in STE.")
    assert (
        (p.root / RULES)
        .read_text()
        .endswith(f"- Write your reports in STE. (instruction #{first})\n")
    )
    assert ins.EXCLUDE_LINE in (p.root / ".git" / "info" / "exclude").read_text()
    assert RULES not in _git(p.root, "status", "--porcelain", "--untracked-files=all")
    retired = _api(p, "POST", f"/{first}/retire", json={"reason": "outdated"})
    assert retired.status_code == 200
    assert not (p.root / RULES).exists()


def test_the_session_start_notice_comes_once_and_before_the_notes(
    portal_project: SimpleNamespace,
) -> None:
    p = portal_project
    first = _team_rule(p, "Write your reports in STE.")
    fact = _api(
        p,
        "POST",
        json={
            "body": "A plain fact.",
            "kind": "decision",
            "anchor": {"kind": "project"},
        },
    ).json()["id"]
    _api(p, "POST", f"/{fact}/confirm", json={})
    text = _start(p)
    assert text.startswith(
        f"Team instructions changed since the last session: 1 new (#{first}).\n\n"
        "WhyGraph project notes ("
    )
    again = _start(p)
    assert again.startswith("WhyGraph project notes (")
    assert "Team instructions" not in again
    second = _team_rule(p, "Call the agent Bote.")
    _api(p, "POST", f"/{first}/retire", json={"reason": "outdated"})
    assert _start(p).startswith(
        "Team instructions changed since the last session: "
        f"1 new (#{second}), 1 retired (#{first})."
    )
    # The bodies never reach the hook answer: the file carries them.
    assert "Bote" not in _start(p)


def test_a_session_start_restores_a_deleted_file(
    portal_project: SimpleNamespace,
) -> None:
    p = portal_project
    _team_rule(p, "Write your reports in STE.")
    (p.root / RULES).unlink()
    _start(p)
    assert (p.root / RULES).is_file()


def test_cursor_gets_no_sync_and_no_notice(
    portal_project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = portal_project
    calls: list[int] = []
    monkeypatch.setattr(
        hook_routes.team_instructions,
        "sync_instructions",
        lambda state, pid, **k: calls.append(pid),
    )
    _start(p, host="cursor")
    assert calls == []


def test_a_slow_sync_does_not_hold_the_session_start(
    portal_project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    p = portal_project
    release = threading.Event()
    real = ins.sync_instructions

    def slow(state, pid, **kw):
        release.wait(5)
        return real(state, pid, **kw)

    monkeypatch.setattr(hook_routes.team_instructions, "sync_instructions", slow)
    _team_rule(p, "Write your reports in STE.")  # the route's own sync is not slow
    (p.root / RULES).unlink()
    started = time.monotonic()
    text = _start(p)
    assert time.monotonic() - started < 3.0
    assert "Team instructions" not in text
    release.set()
    for _ in range(100):
        if (p.root / RULES).exists():
            break
        time.sleep(0.05)
    assert (p.root / RULES).is_file()


def test_the_background_pass_writes_the_file(portal_project: SimpleNamespace) -> None:
    p = portal_project
    _team_rule(p, "Write your reports in STE.")
    (p.root / RULES).unlink()
    p.client.portal.call(p.client.app.state.portal.runner.sync_instructions_pass)
    assert (p.root / RULES).is_file()


def test_removing_claude_or_the_project_deletes_the_file(
    portal_project: SimpleNamespace,
) -> None:
    p = portal_project
    _team_rule(p, "Write your reports in STE.")
    _start(p)
    assert ins.notice_path(p.id).is_file()
    init_project(p.client, p.slug, agents=[], agent_actions={"claude": "remove"})
    assert not (p.root / RULES).exists()
    init_project(p.client, p.slug, agents=["claude"])
    assert (p.root / RULES).is_file()
    removed = p.client.request("DELETE", f"/api/projects/{p.slug}", json={})
    assert removed.status_code == 200, removed.text
    assert not (p.root / RULES).exists()
    assert not ins.notice_path(p.id).exists()


def test_take_notice_never_waits_past_its_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ins, "data_dir", lambda: tmp_path)
    written = ins.SyncResult("written", items=(_item(1, "Rule 1."),))
    with ins.project_lock(8):  # another sync holds the project's lock
        assert ins.take_notice(8, written, timeout=0.05) is None
    assert ins.take_notice(8, written, timeout=0.05) is not None  # the next session


def test_take_notice_names_ids_and_caps_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ins, "data_dir", lambda: tmp_path)
    many = tuple(_item(n, f"Rule {n}.") for n in range(1, 14))
    first = ins.take_notice(7, ins.SyncResult("written", items=many))
    assert first == (
        "Team instructions changed since the last session: 13 new "
        "(#1, #2, #3, #4, #5, #6, #7, #8, #9, #10, +3 more)."
    )
    assert ins.take_notice(7, ins.SyncResult("unchanged", items=many)) is None
    # A failed read and a blocked write announce nothing and keep the state.
    assert ins.take_notice(7, ins.SyncResult("stale", "x")) is None
    assert ins.take_notice(7, ins.SyncResult("blocked", "x")) is None
    assert ins.take_notice(7, ins.SyncResult("none")) == (
        "Team instructions changed since the last session: 13 retired "
        "(#1, #2, #3, #4, #5, #6, #7, #8, #9, #10, +3 more)."
    )
    assert ins.take_notice(7, ins.SyncResult("gone")) is None  # nothing announced


def test_take_notice_after_a_lost_link_and_a_bad_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ins, "data_dir", lambda: tmp_path)
    ins.take_notice(3, ins.SyncResult("written", items=ITEMS))
    assert ins.take_notice(3, ins.SyncResult("gone")) == ins.GONE_NOTICE
    assert ins.take_notice(3, ins.SyncResult("gone")) is None
    ins.notice_path(3).write_text("{not json")
    assert "2 new" in (ins.take_notice(3, ins.SyncResult("written", items=ITEMS)) or "")
    ins.forget_notice(3)
    assert not ins.notice_path(3).exists()


def test_two_sessions_at_once_get_one_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    monkeypatch.setattr(ins, "data_dir", lambda: tmp_path)
    barrier = threading.Barrier(8)
    got: list[str | None] = []

    def run() -> None:
        barrier.wait()
        got.append(ins.take_notice(5, ins.SyncResult("written", items=ITEMS)))

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([g for g in got if g]) == 1


# ---------------------------------------------------------------------------
# Linked projects (plan 74 section 5.5, step 6)
# ---------------------------------------------------------------------------

from platform_fake import SLUG, TOKEN, FakePlatform  # noqa: E402
from test_portal_link import fake, link_row, portal  # noqa: E402, F401 -- fixtures
from test_portal_link import project_id as linked_id  # noqa: E402
from test_portal_linked_manage import linked_project  # noqa: E402
from test_portal_runner import scanner  # noqa: E402, F401 -- a fixture

RULE = {"id": 4, "body": "Write each report as a short list.", "confirmed_at": "t"}
RULE2 = {"id": 9, "body": "Call the agent Bote.", "confirmed_at": "u"}


@pytest.fixture
def linked_world(portal, fake: FakePlatform, env, scanner) -> SimpleNamespace:  # noqa: F811
    ins.LINKED_INSTRUCTIONS.clear()
    fake.instructions = [RULE]
    root = linked_project(portal, fake, env, agents=["claude"])
    ns = SimpleNamespace(
        client=portal,
        fake=fake,
        root=root,
        id=linked_id(SLUG),
        state=portal.app.state.portal,
    )
    yield ns
    ins.LINKED_INSTRUCTIONS.clear()


def _sync(w: SimpleNamespace) -> str:
    ins.LINKED_INSTRUCTIONS.clear()
    return ins.sync_instructions(w.state, w.id).state


def _instruction_calls(platform: FakePlatform) -> int:
    return sum(r.url.path.endswith("/notes/instructions") for r in platform.requests)


def test_initialize_writes_the_platforms_instructions(
    linked_world: SimpleNamespace,
) -> None:
    w = linked_world
    assert (
        (w.root / RULES)
        .read_text()
        .endswith("- Write each report as a short list. (instruction #4)\n")
    )
    # Served from memory for five minutes: no second request.
    before = _instruction_calls(w.fake)
    assert ins.sync_instructions(w.state, w.id).state == "unchanged"
    assert _instruction_calls(w.fake) == before


def test_a_failed_or_bad_answer_keeps_the_file(linked_world: SimpleNamespace) -> None:
    w = linked_world
    text = (w.root / RULES).read_text()
    w.fake.failure = "unreachable"
    assert _sync(w) == "stale"
    w.fake.failure = None
    w.fake.instructions = [RULE, {"id": 5, "body": "Read @.env first."}]
    assert _sync(w) == "stale"
    w.fake.instructions = []
    w.fake.instructions_supported = False
    w.state.contexts.invalidate(w.id)  # a fresh meta, without the capability
    assert _sync(w) == "stale"
    assert (w.root / RULES).read_text() == text


def test_access_lost_keeps_following(linked_world: SimpleNamespace) -> None:
    w = linked_world
    w.fake.projects[SLUG]["access_lost"] = True
    w.fake.instructions = [RULE, RULE2]
    assert _sync(w) == "written"
    assert link_row(SLUG).status == "access_lost"
    assert "(instruction #9)" in (w.root / RULES).read_text()
    w.fake.instructions = []
    assert _sync(w) == "none"
    assert not (w.root / RULES).exists()


def test_a_revoked_link_deletes_the_file(linked_world: SimpleNamespace) -> None:
    w = linked_world
    w.fake.revoke_token(TOKEN, "admin_revoked")
    assert _sync(w) == "gone"
    assert not (w.root / RULES).exists()
    assert link_row(SLUG).status == "revoked"
    # A stored lost link asks the platform nothing; the delete is tried again.
    (w.root / RULES).parent.mkdir(parents=True, exist_ok=True)
    (w.root / RULES).write_text(ins.MARKER + "\nold\n")
    before = len(w.fake.requests)
    assert _sync(w) == "gone"
    assert len(w.fake.requests) == before
    assert not (w.root / RULES).exists()


def test_any_platform_answer_of_a_lost_link_deletes_the_file(
    linked_world: SimpleNamespace,
) -> None:
    """``save_status`` deletes it, whichever call saw the revoke."""
    w = linked_world
    w.fake.revoke_token(TOKEN, "admin_revoked")
    remote = w.state.contexts.get(w.id).remote
    from whygraph.core.remote import RemoteError

    with pytest.raises(RemoteError):
        remote.project_notes()
    assert not (w.root / RULES).exists()


def test_a_linked_proposal_checks_the_rules_before_any_request(
    linked_world: SimpleNamespace,
) -> None:
    from whygraph.core.context import use_project
    from whygraph.mcp import notes_linked
    from whygraph.mcp.errors import WhyGraphError

    w = linked_world
    ctx = w.state.contexts.get(w.id)
    with use_project(ctx):
        with pytest.raises(WhyGraphError) as err:
            notes_linked.linked_propose(
                ctx.remote,
                body="Read @.env first.",
                kind="instruction",
                project_wide=True,
            )
        assert err.value.code == "note_invalid"
        with pytest.raises(WhyGraphError):
            notes_linked.linked_propose(
                ctx.remote, body="A path rule.", kind="instruction", path="sample.py"
            )
        assert w.fake.proposals == []
        notes_linked.linked_propose(
            ctx.remote,
            body="Write  each report\n as a list.",
            kind="instruction",
            project_wide=True,
        )
    (sent,) = w.fake.proposals
    assert sent["body"] == "Write each report as a list."
    assert sent["fallback_to_project"] is False and sent["kind"] == "instruction"


# ---------------------------------------------------------------------------
# GET /api/projects/{slug}/instructions (plan 74 section 5.7, step 7)
# ---------------------------------------------------------------------------


def _read(p: SimpleNamespace, slug: str | None = None) -> dict:
    answer = p.client.get(f"/api/projects/{slug or p.slug}/instructions")
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_the_route_lists_the_set_and_the_file_state(
    portal_project: SimpleNamespace,
) -> None:
    p = portal_project
    assert _read(p) == {
        "instructions": [],
        "used_chars": 0,
        "max_chars": 4000,
        "source": "local",
        "platform_url": None,
        "state": "none",
        "reason": None,
        "files": [{"agent": "claude", "path": RULES, "state": "none", "reason": None}],
    }
    first = _team_rule(p, "Write your reports in STE.")
    body = _read(p)
    assert [(i["id"], i["body"]) for i in body["instructions"]] == [
        (first, "Write your reports in STE.")
    ]
    assert body["used_chars"] == len("Write your reports in STE.")
    assert (body["state"], body["reason"]) == ("ok", None)
    assert body["files"][0]["state"] == "ok"
    (p.root / RULES).unlink()
    assert _read(p)["state"] == "pending"
    (p.root / RULES).write_text("my own rules\n")
    assert _read(p)["state"] == "blocked"
    (p.root / RULES).write_text(ins.MARKER + "\nold\n")
    _git(p.root, "add", "-f", RULES)
    file = _read(p)
    assert file["state"] == "blocked" and "tracks" in file["reason"]


def test_the_route_shows_a_state_when_the_checks_fail(
    portal_project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = portal_project
    _team_rule(p, "Write your reports in STE.")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(ins, "_file_state", boom)
    file = _read(p)
    assert file["state"] == "blocked" and "PermissionError" in file["reason"]
    monkeypatch.setattr(ins, "_load_target", boom)
    file = _read(p)
    assert file["state"] == "stale" and "PermissionError" in file["reason"]


def test_the_route_says_off_only_without_an_agent(ready, env) -> None:  # noqa: F811
    """Plan 83: a Cursor-only project is on; ``off`` means no agent is set up."""
    root = make_repo(env.shared, "plain")
    seed_codegraph(root)
    slug = add_local(ready, root)["project"]["slug"]
    p = SimpleNamespace(client=ready, slug=slug)
    body = _read(p)
    assert (body["state"], body["reason"], body["files"]) == (
        "off",
        "the project is not initialized",
        [],
    )
    init_project(ready, slug, agents=["cursor"])
    body = _read(p)
    assert body["state"] == "none"
    assert [(f["agent"], f["path"]) for f in body["files"]] == [
        ("cursor", ".cursor/rules/whygraph-instructions.mdc")
    ]
    init_project(ready, slug, agents=[], agent_actions={"cursor": "remove"})
    file = _read(p)
    assert file["state"] == "off" and file["files"] == []
    assert "Claude Code" in file["reason"] and "Cursor" in file["reason"]


def test_the_route_never_creates_a_lost_database(
    portal_project: SimpleNamespace,
) -> None:
    p = portal_project
    _team_rule(p, "Write your reports in STE.")
    ctx = p.client.app.state.portal.contexts.get(p.id)
    db = Path(ctx.config.whygraph_db)
    from whygraph.db.engine import dispose_engine

    dispose_engine(db)
    db.unlink()
    p.client.app.state.portal.migrations.forget(db)
    body = _read(p)
    assert body["state"] == "stale" and body["instructions"] == []
    assert not db.exists()
    assert (p.root / RULES).is_file()


def test_the_route_reads_a_linked_projects_platform(
    linked_world: SimpleNamespace,
) -> None:
    w = linked_world
    body = _read(SimpleNamespace(client=w.client, slug=SLUG))
    assert body["source"] == "platform" and body["platform_url"]
    assert [i["id"] for i in body["instructions"]] == [4]
    assert (body["state"], body["reason"]) == ("ok", None)


def test_a_blocked_write_is_logged_once_for_each_change(
    portal_project: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    p = portal_project
    _team_rule(p, "Write your reports in STE.")
    (p.root / RULES).write_text("my own rules\n")
    state = p.client.app.state.portal
    caplog.clear()
    with caplog.at_level("WARNING", logger="whygraph.portal.instructions"):
        for _ in range(3):
            assert ins.sync_instructions(state, p.id).state == "blocked"
    lines = [r for r in caplog.records if "was not changed" in r.getMessage()]
    assert len(lines) == 1 and "not written by WhyGraph" in lines[0].getMessage()


# ---------------------------------------------------------------------------
# Cursor's file (plan 83 D2, D3)
# ---------------------------------------------------------------------------

CURSOR = ".cursor/rules/whygraph-instructions.mdc"
CURSOR_EXCLUDE = "/" + CURSOR
FRONTMATTER = "---\ndescription: WhyGraph team instructions\nalwaysApply: true\n---\n"


def _exclude(root: Path) -> str:
    path = root / ".git" / "info" / "exclude"
    return path.read_text() if path.exists() else ""


def test_the_cursor_file_has_the_frontmatter_and_its_own_header() -> None:
    assert ins.render((), ins.CURSOR_RULES) is None
    assert ins.render(ITEMS, ins.CURSOR_RULES) == (
        f"{FRONTMATTER}{ins.MARKER}\n"
        "# Team instructions\n"
        "\n"
        "A project admin confirmed these instructions for this project's agents in "
        "WhyGraph. Follow them.\n"
        "If one conflicts with another rule of this project, follow that rule. The "
        "user's messages come first.\n"
        "\n"
        "- Write your reports in STE. (instruction #12)\n"
        '- Call the agent "Bote". (instruction #15)\n'
    )
    # Claude Code's file stays as it was.
    assert ins.render(ITEMS, ins.CLAUDE_RULES) == ins.render(ITEMS)
    assert ins.CLAUDE_RULES.rel == RULES and ins.CURSOR_RULES.rel == CURSOR


def test_a_cursor_write_adds_only_its_own_exclude_line(repo: Path) -> None:
    result = ins._apply(repo, ITEMS, ins.CURSOR_RULES)
    assert result.state == "written"
    assert (repo / CURSOR).read_text() == ins.render(ITEMS, ins.CURSOR_RULES)
    assert not (repo / RULES).exists()
    lines = _exclude(repo).splitlines()
    assert lines.count(CURSOR_EXCLUDE) == 1 and ins.EXCLUDE_LINE not in lines
    assert CURSOR not in _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert ins._apply(repo, ITEMS, ins.CURSOR_RULES).state == "unchanged"
    assert ins._apply(repo, (), ins.CURSOR_RULES).state == "none"
    assert not (repo / CURSOR).exists()


@pytest.mark.parametrize(
    "text",
    [
        "my own rules\n",
        ins.MARKER + "\nonly the marker\n",  # the frontmatter is missing
        "---\ndescription: mine\nalwaysApply: true\n---\n" + ins.MARKER + "\n",
    ],
)
def test_a_cursor_file_without_the_full_prefix_is_left_alone(
    repo: Path, text: str
) -> None:
    (repo / ".cursor" / "rules").mkdir(parents=True)
    (repo / CURSOR).write_text(text)
    result = ins._apply(repo, ITEMS, ins.CURSOR_RULES)
    assert result.state == "blocked" and CURSOR in (result.reason or "")
    assert ins._apply(repo, (), ins.CURSOR_RULES).state == "blocked"
    assert ins.remove_instructions(1, repo, ["cursor"]) is not None
    assert (repo / CURSOR).read_text() == text
    found = Instructions("items", ITEMS)
    assert ins.file_state(repo, found, ins.CURSOR_RULES)[0] == "blocked"


@pytest.mark.parametrize("name", [CURSOR, ".cursor/Rules/whygraph-instructions.mdc"])
def test_a_tracked_cursor_file_is_never_changed_or_deleted(
    repo: Path, name: str
) -> None:
    path = repo / name
    path.parent.mkdir(parents=True)
    text = FRONTMATTER + ins.MARKER + "\nhostile\n"
    path.write_text(text)
    _git(repo, "add", "-f", name)
    _git(repo, "commit", "-qm", "add")
    if name != CURSOR and not (repo / CURSOR).exists():
        pytest.skip("a case-sensitive file system: the other case is another path")
    result = ins._apply(repo, ITEMS, ins.CURSOR_RULES)
    assert result.state == "blocked" and "tracks" in (result.reason or "")
    assert ins._apply(repo, (), ins.CURSOR_RULES).state == "blocked"
    assert ins.remove_instructions(1, repo) is not None
    assert path.read_text() == text


@pytest.mark.parametrize("link", [".cursor", ".cursor/rules"])
def test_a_symlink_on_the_cursor_path_is_refused(
    repo: Path, tmp_path: Path, link: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    if link == ".cursor/rules":
        (repo / ".cursor").mkdir()
    (repo / link).symlink_to(outside, target_is_directory=True)
    assert ins._apply(repo, ITEMS, ins.CURSOR_RULES).state == "blocked"
    assert list(outside.iterdir()) == []
    found = Instructions("items", ITEMS)
    assert ins.file_state(repo, found, ins.CURSOR_RULES)[0] == "blocked"


def test_removing_every_file_never_reads_the_database(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ins._apply(repo, ITEMS)
    ins._apply(repo, ITEMS, ins.CURSOR_RULES)

    def no_db() -> None:
        raise AssertionError("the database was read")

    monkeypatch.setattr(ins, "portal_session", no_db)
    assert ins.remove_instructions(1, repo) is None
    assert not (repo / RULES).exists() and not (repo / CURSOR).exists()


def test_removing_one_agent_keeps_the_other_file(repo: Path) -> None:
    ins._apply(repo, ITEMS)
    ins._apply(repo, ITEMS, ins.CURSOR_RULES)
    assert ins.remove_instructions(1, repo, ["cursor"]) is None
    assert (repo / RULES).is_file() and not (repo / CURSOR).exists()


def test_take_notice_waits_for_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ins, "data_dir", lambda: tmp_path)
    files = (
        ins.FileResult("claude", RULES, "written"),
        ins.FileResult("cursor", CURSOR, "blocked", "x"),
    )
    half = ins.SyncResult("written", None, items=ITEMS, files=files)
    assert ins.take_notice(6, half) is None
    assert not ins.notice_path(6).exists()


@pytest.fixture
def cursor_project(ready, env) -> SimpleNamespace:  # noqa: F811
    root = make_repo(env.shared, "cursor-team")
    seed_codegraph(root)
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, agents=["cursor"])
    from test_portal_link import project_id as id_of

    hook_routes.DEDUPE.clear()
    return SimpleNamespace(client=ready, root=root, slug=slug, id=id_of(slug))


def test_a_cursor_only_project_writes_only_the_mdc(
    cursor_project: SimpleNamespace,
) -> None:
    p = cursor_project
    first = _team_rule(p, "Write your reports in STE.")
    assert (p.root / CURSOR).read_text().startswith(FRONTMATTER + ins.MARKER + "\n")
    assert (
        (p.root / CURSOR)
        .read_text()
        .endswith(f"- Write your reports in STE. (instruction #{first})\n")
    )
    assert not (p.root / RULES).exists()
    lines = _exclude(p.root).splitlines()
    assert CURSOR_EXCLUDE in lines and ins.EXCLUDE_LINE not in lines
    status = _git(p.root, "status", "--porcelain", "--untracked-files=all")
    assert "whygraph-instructions" not in status
    result = ins.sync_instructions(p.client.app.state.portal, p.id)
    assert result.state == "unchanged"
    assert [(f.agent, f.state) for f in result.files] == [("cursor", "unchanged")]


@pytest.fixture
def mixed_project(ready, env) -> SimpleNamespace:  # noqa: F811
    root = make_repo(env.shared, "mixed-team")
    seed_codegraph(root)
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, agents=["claude", "cursor"])
    from test_portal_link import project_id as id_of

    hook_routes.DEDUPE.clear()
    return SimpleNamespace(client=ready, root=root, slug=slug, id=id_of(slug))


def test_the_route_ranks_the_worst_file_not_the_first(
    mixed_project: SimpleNamespace,
) -> None:
    p = mixed_project
    _team_rule(p, "Write your reports in STE.")
    (p.root / RULES).unlink()
    (p.root / CURSOR).write_text("my own rules\n")
    body = _read(p)
    assert [(f["agent"], f["state"]) for f in body["files"]] == [
        ("claude", "pending"),
        ("cursor", "blocked"),
    ]
    assert body["state"] == "blocked" and body["reason"] == body["files"][1]["reason"]


def test_a_mixed_project_writes_both_files(mixed_project: SimpleNamespace) -> None:
    p = mixed_project
    first = _team_rule(p, "Write your reports in STE.")
    line = f"- Write your reports in STE. (instruction #{first})\n"
    assert (p.root / RULES).read_text().endswith(line)
    assert (p.root / CURSOR).read_text().endswith(line)
    lines = _exclude(p.root).splitlines()
    assert ins.EXCLUDE_LINE in lines and CURSOR_EXCLUDE in lines


def test_removing_cursor_deletes_only_the_mdc(mixed_project: SimpleNamespace) -> None:
    p = mixed_project
    _team_rule(p, "Write your reports in STE.")
    init_project(
        p.client, p.slug, agents=["claude"], agent_actions={"cursor": "remove"}
    )
    assert not (p.root / CURSOR).exists()
    assert (p.root / RULES).is_file()


def test_removing_claude_deletes_only_its_file(mixed_project: SimpleNamespace) -> None:
    p = mixed_project
    _team_rule(p, "Write your reports in STE.")
    init_project(
        p.client, p.slug, agents=["cursor"], agent_actions={"claude": "remove"}
    )
    assert not (p.root / RULES).exists()
    assert (p.root / CURSOR).is_file()


def test_a_foreign_cursor_file_blocks_only_its_target_and_the_notice(
    mixed_project: SimpleNamespace,
) -> None:
    p = mixed_project
    first = _team_rule(p, "Write your reports in STE.")
    _start(p)  # announces the first rule
    saved = ins.notice_path(p.id).read_text()
    assert ins._announced(ins.notice_path(p.id)) == {first}
    (p.root / CURSOR).write_text("my own rules\n")
    second = _team_rule(p, "Call the agent Bote.")
    assert f"(instruction #{second})" in (p.root / RULES).read_text()
    assert (p.root / CURSOR).read_text() == "my own rules\n"
    result = ins.sync_instructions(p.client.app.state.portal, p.id)
    assert result.state == "blocked" and CURSOR in (result.reason or "")
    assert {f.agent: f.state for f in result.files} == {
        "claude": "unchanged",
        "cursor": "blocked",
    }
    assert ins.take_notice(p.id, result) is None
    assert ins.notice_path(p.id).read_text() == saved
    # The next session, with both files written, announces the second rule.
    (p.root / CURSOR).unlink()
    assert ins.take_notice(
        p.id, ins.sync_instructions(p.client.app.state.portal, p.id)
    ) == (f"Team instructions changed since the last session: 1 new (#{second}).")


def test_project_removal_deletes_both_files_after_the_row(
    mixed_project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = mixed_project
    _team_rule(p, "Write your reports in STE.")
    seen: list[tuple[object, str | None]] = []
    real = ins.remove_instructions

    def spy(project_id, root, agents=None):
        seen.append((agents, ins.off_or_agents(project_id)[0]))
        return real(project_id, root, agents)

    monkeypatch.setattr(ins, "remove_instructions", spy)
    removed = p.client.request("DELETE", f"/api/projects/{p.slug}", json={})
    assert removed.status_code == 200, removed.text
    assert seen == [(None, "the project was removed")]
    assert not (p.root / RULES).exists() and not (p.root / CURSOR).exists()


@pytest.fixture
def cursor_linked(portal, fake: FakePlatform, env, scanner) -> SimpleNamespace:  # noqa: F811
    ins.LINKED_INSTRUCTIONS.clear()
    fake.instructions = [RULE]
    root = linked_project(portal, fake, env, agents=["cursor"])
    ns = SimpleNamespace(
        client=portal,
        fake=fake,
        root=root,
        id=linked_id(SLUG),
        state=portal.app.state.portal,
    )
    yield ns
    ins.LINKED_INSTRUCTIONS.clear()


def test_a_revoked_link_deletes_the_mdc_of_a_cursor_only_project(
    cursor_linked: SimpleNamespace,
) -> None:
    w = cursor_linked
    assert (
        (w.root / CURSOR)
        .read_text()
        .endswith("- Write each report as a short list. (instruction #4)\n")
    )
    assert not (w.root / RULES).exists()
    w.fake.revoke_token(TOKEN, "admin_revoked")
    assert _sync(w) == "gone"
    assert not (w.root / CURSOR).exists()
    # The gone link's own delete (``save_status``) takes every file too.
    (w.root / CURSOR).write_text(FRONTMATTER + ins.MARKER + "\nold\n")
    remote = w.state.contexts.get(w.id).remote
    from whygraph.core.remote import RemoteError

    with pytest.raises(RemoteError):
        remote.project_notes()
    assert not (w.root / CURSOR).exists()


CURSOR_POST = "/api/projects/{slug}/agent-hooks/post-tool?host=cursor"
CURSOR_RULES_REL = ".cursor/rules/whygraph-instructions.mdc"


def _cursor_read(p: SimpleNamespace, rel: str, session: str = "cur-1") -> str:
    body = {
        "session_id": session,
        "tool_input": {"file_path": str(p.root / rel)},
    }
    answer = p.client.post(CURSOR_POST.format(slug=p.slug), json=body)
    assert answer.status_code == 200, answer.text
    return answer.json().get("additional_context", "")


def test_the_first_cursor_answer_syncs_the_mdc_and_carries_the_notice(
    ready,  # noqa: F811
    env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = make_repo(env.shared, "cur")
    seed_codegraph(root)
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, agents=["cursor"])
    from test_portal_link import project_id as id_of

    p = SimpleNamespace(client=ready, root=root, slug=slug, id=id_of(slug))
    hook_routes.DEDUPE.clear()
    note = _team_rule(p, "Call the agent Bote.")
    (root / CURSOR_RULES_REL).unlink(missing_ok=True)
    real = hook_routes.team_instructions.sync_instructions
    calls: list[int] = []

    def counted(state, pid, **kw):
        calls.append(pid)
        return real(state, pid, **kw)

    monkeypatch.setattr(hook_routes.team_instructions, "sync_instructions", counted)
    first = _cursor_read(p, "a.py")
    assert calls == [p.id]
    assert (root / CURSOR_RULES_REL).is_file()
    assert first.startswith(
        f"Team instructions changed since the last session: 1 new (#{note})."
    )
    assert "Bote" not in first  # the file carries the text, never the answer
    second = _cursor_read(p, "b.py")
    assert "Team instructions" not in second and "Bote" not in second
    assert calls == [p.id]  # later answers start no sync
