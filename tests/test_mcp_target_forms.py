"""A ``qualified_name`` target may come with ``path`` and a line range.

Agents often pass ``qualified_name`` together with ``path`` (and sometimes
``line_start`` / ``line_end``). The name names the target; ``path`` only
narrows the CodeGraph lookup to that file, and a line range beside a name is
ignored. A call with the name and its file is the same target as a call with
the name alone, so it reads and writes the same cached card.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import build_fake_codegraph_db
from whygraph.db import get_session
from whygraph.db.models import Commit
from whygraph.mcp import targets
from whygraph.mcp.errors import WhyGraphError
from whygraph.services.git import Repository


def _node(node_id: str, qn: str, path: str, start: int, end: int) -> dict:
    return {
        "id": node_id,
        "kind": "function",
        "name": qn.rsplit("::", 1)[-1],
        "qualified_name": qn,
        "file_path": path,
        "language": "python",
        "start_line": start,
        "end_line": end,
        "docstring": None,
        "signature": None,
    }


# ``dup`` is defined in two files; the first row (a.py) is what a lookup by
# name alone returns.
UNIT_NODES = [
    _node("n_dup_a", "dup", "src/pkg/a.py", 1, 5),
    _node("n_dup_b", "dup", "src/pkg/b.py", 10, 12),
    _node("n_only", "only_a", "src/pkg/a.py", 7, 9),
]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo root whose index has ``dup`` in two files and ``only_a`` in one."""
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "a.py").write_text("a\n" * 9)
    (root / "src" / "pkg" / "b.py").write_text("b\n" * 12)
    (root / ".codegraph").mkdir()
    build_fake_codegraph_db(
        root / ".codegraph" / "codegraph.db", nodes=UNIT_NODES, edges=[]
    )
    monkeypatch.setattr(targets, "repo_root", lambda: root)
    monkeypatch.setattr(
        targets, "get_config", lambda: SimpleNamespace(codegraph_db=None)
    )
    return root


def _resolve(**kwargs: object) -> targets.Target:
    args: dict = {
        "path": None,
        "line_start": None,
        "line_end": None,
        "qualified_name": None,
    }
    args.update(kwargs)
    return targets.resolve_target(**args)


def _where(target: targets.Target) -> tuple:
    return (target.path, target.line_start, target.line_end, target.qualified_name)


def test_name_with_its_own_file_is_the_name_alone(repo: Path) -> None:
    alone = _resolve(qualified_name="only_a")
    both = _resolve(qualified_name="only_a", path="src/pkg/a.py")
    assert both == alone
    assert _where(both) == ("src/pkg/a.py", 7, 9, "only_a")


def test_path_picks_the_files_definition_of_a_name_in_two_files(repo: Path) -> None:
    assert _where(_resolve(qualified_name="dup")) == ("src/pkg/a.py", 1, 5, "dup")
    assert _where(_resolve(qualified_name="dup", path="src/pkg/b.py")) == (
        "src/pkg/b.py",
        10,
        12,
        "dup",
    )


def test_name_in_another_file_names_where_it_is(repo: Path) -> None:
    with pytest.raises(WhyGraphError) as caught:
        _resolve(qualified_name="only_a", path="src/pkg/b.py")
    assert caught.value.code == "symbol_not_found"
    message = str(caught.value)
    assert "src/pkg/b.py" in message and "src/pkg/a.py" in message


def test_name_in_no_file_keeps_the_old_error(repo: Path) -> None:
    with pytest.raises(WhyGraphError) as caught:
        _resolve(qualified_name="missing", path="src/pkg/a.py")
    assert caught.value.code == "symbol_not_found"
    assert "not found in CodeGraph" in str(caught.value)


def test_name_wins_over_lines(repo: Path) -> None:
    target = _resolve(qualified_name="only_a", line_start=1, line_end=2)
    assert _where(target) == ("src/pkg/a.py", 7, 9, "only_a")


def test_name_path_and_lines_ignore_the_lines(repo: Path) -> None:
    target = _resolve(
        qualified_name="dup", path="src/pkg/b.py", line_start=1, line_end=99
    )
    assert _where(target) == ("src/pkg/b.py", 10, 12, "dup")


def test_bad_lines_beside_a_name_are_ignored_too(repo: Path) -> None:
    target = _resolve(qualified_name="only_a", line_start=0, line_end=-3)
    assert _where(target) == ("src/pkg/a.py", 7, 9, "only_a")


@pytest.mark.parametrize(
    "given", ["./src/pkg/b.py", "src/pkg/./b.py", "src//pkg/b.py", " src/pkg/b.py "]
)
def test_the_path_is_normalised(repo: Path, given: str) -> None:
    assert _resolve(qualified_name="dup", path=given).path == "src/pkg/b.py"


def test_an_absolute_path_inside_the_root_is_made_relative(repo: Path) -> None:
    given = str(repo / "src" / "pkg" / "b.py")
    assert _resolve(qualified_name="dup", path=given).path == "src/pkg/b.py"


@pytest.mark.parametrize("given", ["/etc/passwd", "../outside.py", "src/../../x.py"])
def test_a_path_outside_the_root_is_a_bad_target(repo: Path, given: str) -> None:
    with pytest.raises(WhyGraphError) as caught:
        _resolve(qualified_name="dup", path=given)
    assert caught.value.code == "bad_target"


def test_the_path_is_compared_in_its_own_letter_case(repo: Path) -> None:
    """Git and CodeGraph paths are case-sensitive; the error names the real file."""
    with pytest.raises(WhyGraphError) as caught:
        _resolve(qualified_name="only_a", path="SRC/pkg/A.py")
    assert caught.value.code == "symbol_not_found"
    assert "src/pkg/a.py" in str(caught.value)


def test_path_alone_without_lines_is_still_a_bad_target(repo: Path) -> None:
    with pytest.raises(WhyGraphError) as caught:
        _resolve(path="src/pkg/a.py")
    assert caught.value.code == "bad_target"


def test_path_and_lines_alone_are_unchanged(repo: Path) -> None:
    target = _resolve(path="src/pkg/a.py", line_start=2, line_end=4)
    assert _where(target) == ("src/pkg/a.py", 2, 4, None)


# ---------------------------------------------------------------------------
# The stale-index path, narrowed
# ---------------------------------------------------------------------------


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_a_stale_narrowed_symbol_is_resynced_in_its_own_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-sync looks the name up in the same file, not the first row."""
    db = repo / ".codegraph" / "codegraph.db"
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE files ADD COLUMN content_hash TEXT")
        for rel in ("src/pkg/a.py", "src/pkg/b.py"):
            text = (repo / rel).read_text()
            conn.execute(
                "INSERT INTO files (path, language, content_hash) "
                "VALUES (?, 'python', ?)",
                (rel, _sha(text)),
            )
    b = repo / "src" / "pkg" / "b.py"
    b.write_text("moved\n" * 3 + b.read_text())
    real = shutil.which
    monkeypatch.setattr(
        targets.shutil,
        "which",
        lambda cmd, *a, **k: "/usr/bin/codegraph" if cmd == "codegraph" else real(cmd),
    )
    calls: list[Path] = []

    def _sync(root: Path, **_kw: object) -> Path:
        calls.append(root)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE nodes SET start_line = 13, end_line = 15 WHERE id = 'n_dup_b'"
            )
            conn.execute(
                "UPDATE files SET content_hash = ? WHERE path = 'src/pkg/b.py'",
                (_sha(b.read_text()),),
            )
        return db

    monkeypatch.setattr(targets, "refresh_codegraph_index", _sync)

    target = _resolve(qualified_name="dup", path="src/pkg/b.py")

    assert _where(target) == ("src/pkg/b.py", 13, 15, "dup")
    assert target.index_stale is False
    assert calls == [repo]


# ---------------------------------------------------------------------------
# Through the tools, and the cache row
# ---------------------------------------------------------------------------


def _db_commit(sha: str, committed_at: str) -> Commit:
    return Commit(
        sha=sha,
        parent_shas="",
        author_name="Test User",
        author_email="tester@example.com",
        authored_at=committed_at,
        committed_at=committed_at,
        subject="a change",
        body="",
        files_changed=1,
        insertions=1,
        deletions=0,
        scanned_at="2026-05-01T00:00:00+00:00",
        llm_description="Mechanical diff summary.",
    )


@pytest.fixture
def tool_repo(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """``temp_git_repo`` with ``sample_fn`` indexed on ``sample.py`` lines 1-3."""
    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        session.add(_db_commit(oldest.sha, "2026-01-01T00:00:00+00:00"))
        session.add(_db_commit(newest.sha, "2026-02-01T00:00:00+00:00"))
    (temp_git_repo / ".codegraph").mkdir()
    build_fake_codegraph_db(
        temp_git_repo / ".codegraph" / "codegraph.db",
        nodes=[_node("n_fn", "sample_fn", "sample.py", 1, 3)],
        edges=[],
    )
    monkeypatch.chdir(temp_git_repo)
    return temp_git_repo


def test_evidence_for_accepts_name_and_path(tool_repo: Path) -> None:
    from whygraph.mcp.evidence import whygraph_evidence_for

    alone = whygraph_evidence_for(qualified_name="sample_fn")
    both = whygraph_evidence_for(
        qualified_name="sample_fn", path="sample.py", line_start=1, line_end=1
    )
    assert both["target"] == alone["target"]
    assert both["target"]["line_end"] == 3
    assert [i["sha"] for i in both["evidence"]] == [i["sha"] for i in alone["evidence"]]


def test_rationale_brief_with_name_and_path_reads_the_same_cached_card(
    tool_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same target, same cache row, same background-job key."""
    from test_mcp_rationale import _FakeGenerator, _NoGenerator

    from whygraph.core import get_config
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale import _rationale_brief_tool, whygraph_rationale_brief

    monkeypatch.setattr("whygraph.mcp.rationale.RationaleGenerator", _FakeGenerator)
    first = whygraph_rationale_brief(qualified_name="sample_fn")
    assert first["generated"] is True

    monkeypatch.setattr("whygraph.mcp.rationale.RationaleGenerator", _NoGenerator)
    again = _rationale_brief_tool(qualified_name="sample_fn", path="./sample.py")
    assert again["generated"] is False
    assert again["cached_at"] == first["cached_at"]
    assert again["target"] == first["target"]

    with_lines = _rationale_brief_tool(
        qualified_name="sample_fn", path="sample.py", line_start=2, line_end=2
    )
    assert with_lines["generated"] is False
    assert with_lines["target"] == first["target"]

    alone = _resolve(qualified_name="sample_fn")
    both = _resolve(qualified_name="sample_fn", path="sample.py")
    provider, model = get_config().cache_identity("rationale")
    assert rationale._generation_key(
        both, provider, model, "medium"
    ) == rationale._generation_key(alone, provider, model, "medium")


def test_the_target_inputs_say_one_form_is_enough() -> None:
    import asyncio

    from whygraph.mcp.server import mcp

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name in ("whygraph_rationale_brief", "whygraph_evidence_for"):
        props = tools[name].inputSchema["properties"]
        assert "Enough on its own" in props["qualified_name"]["description"]
        assert "Beside `qualified_name`" in props["path"]["description"]
        assert "one is enough" in tools[name].description
