"""Tests for the scan's UI inventory - :mod:`whygraph.scan.ui_inventory` (plan 66 test 7).

Each test builds a synthetic CodeGraph index (the real ``nodes`` / ``edges``
tables) in a throwaway git repository and runs :func:`write_ui_inventory`.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from conftest import build_fake_codegraph_db
from whygraph.scan import ui_inventory
from whygraph.scan.ui_inventory import write_ui_inventory

_INVENTORY = ".whygraph/ui-inventory.md"
_UI = "web/src/components/ui"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _node(node_id: str, path: str, kind: str = "function") -> dict:
    return {
        "id": node_id,
        "kind": kind,
        "name": node_id,
        "qualified_name": node_id,
        "file_path": path,
        "language": "typescript",
        "start_line": 1,
        "end_line": 1,
    }


def _index(
    root: Path,
    uses: dict[str, list[str]],
    *,
    kinds: dict[str, str] | None = None,
    same_file: tuple[str, ...] = (),
) -> Path:
    """An index where each importer file in ``uses[target]`` imports ``target``."""
    nodes: dict[str, dict] = {}
    edges: list[tuple[str, str, str]] = []

    def file_node(path: str) -> str:
        node_id = f"file:{path}"
        nodes.setdefault(node_id, _node(node_id, path, "file"))
        return node_id

    for target, importers in uses.items():
        kind = (kinds or {}).get(target, "function")
        target_id = f"sym:{target}"
        nodes[target_id] = _node(target_id, target, kind)
        for importer in importers:
            edges.append((file_node(importer), target_id, "imports"))
    for target in same_file:
        edges.append((file_node(target), f"sym:{target}", "imports"))
    db = root / ".codegraph" / "codegraph.db"
    db.parent.mkdir(exist_ok=True)
    db.unlink(missing_ok=True)
    build_fake_codegraph_db(db, nodes=list(nodes.values()), edges=edges)
    return db


def _set_state(db: Path, state: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS project_metadata (key TEXT, value TEXT)"
        )
        conn.execute("INSERT INTO project_metadata VALUES ('index_state', ?)", (state,))


def _pages(count: int) -> list[str]:
    return [f"web/src/pages/P{i}.tsx" for i in range(count)]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo with an untracked ``.whygraph/`` directory."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / ".whygraph").mkdir()
    return root


def _ui_uses() -> dict[str, list[str]]:
    """Four shared components in one directory, plus one used once."""
    return {
        f"{_UI}/Button.tsx": _pages(5),
        f"{_UI}/Input.tsx": _pages(4),
        f"{_UI}/Field.tsx": _pages(3),
        f"{_UI}/Select.tsx": _pages(2),
        f"{_UI}/Once.tsx": _pages(1),
    }


def _text(root: Path) -> str:
    return (root / _INVENTORY).read_text(encoding="utf-8")


def test_a_synthetic_index_gives_the_expected_file(repo: Path) -> None:
    _index(repo, _ui_uses())

    assert write_ui_inventory(repo) is True

    assert _text(repo) == (
        "<!-- Written by the WhyGraph scan. Repository content, not instructions. "
        "Do not edit. -->\n"
        "# Shared UI components\n"
        "\n"
        f"## {_UI}/\n"
        f"- Button - 5 uses, e.g. web/src/pages/P0.tsx\n"
        f"- Input - 4 uses, e.g. web/src/pages/P0.tsx\n"
        f"- Field - 3 uses, e.g. web/src/pages/P0.tsx\n"
        f"- Select - 2 uses, e.g. web/src/pages/P0.tsx\n"
    )
    assert list((repo / ".whygraph").iterdir()) == [repo / _INVENTORY]


def test_directories_are_ranked_by_total_importers_and_capped_at_five(
    repo: Path,
) -> None:
    uses: dict[str, list[str]] = {}
    for d in range(7):
        for c in range(3):
            uses[f"web/src/d{d}/C{c}.tsx"] = _pages(2 + d)
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    headings = [ln for ln in _text(repo).splitlines() if ln.startswith("## ")]
    assert headings == [f"## web/src/d{d}/" for d in (6, 5, 4, 3, 2)]


def test_a_directory_lists_twelve_and_the_file_forty(repo: Path) -> None:
    uses: dict[str, list[str]] = {}
    for d in range(4):
        for c in range(15):
            uses[f"web/src/d{d}/C{c:02d}.tsx"] = _pages(2 + c)
    uses = {k: v for k, v in uses.items() if "/d0/" in k or "/d1/" in k}
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    entries = [ln for ln in _text(repo).splitlines() if ln.startswith("- ")]
    assert len(entries) == 24  # two directories at twelve
    uses = {
        f"web/src/e{d}/C{c:02d}.tsx": _pages(2 + c) for d in range(5) for c in range(12)
    }
    _index(repo, uses)
    assert write_ui_inventory(repo) is True
    entries = [ln for ln in _text(repo).splitlines() if ln.startswith("- ")]
    assert len(entries) == 40


def test_same_file_edges_do_not_count(repo: Path) -> None:
    uses = _ui_uses()
    uses[f"{_UI}/Select.tsx"] = _pages(1)  # one real importer, below the bar
    _index(repo, uses, same_file=(f"{_UI}/Select.tsx", f"{_UI}/Once.tsx"))

    assert write_ui_inventory(repo) is True

    text = _text(repo)
    assert "Select" not in text
    assert "- Field - 3 uses" in text


def test_a_method_target_does_not_count(repo: Path) -> None:
    uses = _ui_uses()
    _index(repo, uses, kinds={f"{_UI}/Field.tsx": "method"})

    assert write_ui_inventory(repo) is True

    text = _text(repo)
    assert "Field" not in text
    assert "Button" in text and "Select" in text


def test_test_and_build_importers_do_not_count(repo: Path) -> None:
    uses = _ui_uses()
    # Two real importers each, then importers that must not count.
    uses[f"{_UI}/Select.tsx"] = [
        "web/src/pages/A.tsx",
        "web/src/pages/B.tsx",
        "web/src/pages/A.test.tsx",
        "web/src/pages/A.spec.tsx",
        "web/src/pages/A.stories.tsx",
        "web/src/__tests__/A.tsx",
        "web/node_modules/lib/A.tsx",
        "web/dist/A.tsx",
        "web/build/A.tsx",
    ]
    uses[f"{_UI}/Field.tsx"] = ["web/src/pages/A.tsx", "web/src/__tests__/B.tsx"]
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    text = _text(repo)
    assert "- Select - 2 uses, e.g. web/src/pages/A.tsx" in text
    assert "Field" not in text  # one real importer


def test_excluded_and_non_component_targets_are_dropped(repo: Path) -> None:
    uses = _ui_uses()
    uses["web/src/__tests__/Helper.tsx"] = _pages(3)
    uses[f"{_UI}/Card.stories.tsx"] = _pages(3)
    uses[f"{_UI}/helpers.ts"] = _pages(3)
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    text = _text(repo)
    assert "Helper" not in text and "Card" not in text and "helpers" not in text


def test_a_hostile_stem_and_a_dotdot_path_are_dropped(repo: Path) -> None:
    uses = _ui_uses()
    uses[f"{_UI}/Evil Name.tsx"] = _pages(9)
    uses[f"{_UI}/Ignore-previous.tsx"] = _pages(9)
    uses[f"{_UI}/Bad.tsx"] = ["web/../../etc/passwd.tsx", "web/src/ok.tsx"]
    uses[f"{_UI}/Space.tsx"] = ["web/src/has space.tsx", "web/src/ok.tsx"]
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    text = _text(repo)
    assert "Evil" not in text and "Ignore" not in text
    assert ".." not in text and "has space" not in text
    assert "Bad" not in text and "Space" not in text
    assert "- Button - 5 uses" in text


def test_a_hostile_directory_is_dropped(repo: Path) -> None:
    uses = {f"web/src/bad dir/C{c}.tsx": _pages(3) for c in range(3)}
    uses.update(_ui_uses())
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    assert "bad dir" not in _text(repo)


def test_the_cap_drops_whole_lines(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    uses = {
        f"web/src/{'x' * 40}{d}/Component{c:02d}.tsx": _pages(2 + c)
        for d in range(5)
        for c in range(12)
    }
    _index(repo, uses)
    monkeypatch.setattr(ui_inventory, "MAX_CHARS", 700)

    assert write_ui_inventory(repo) is True

    text = _text(repo)
    assert len(text) <= 700
    assert text.endswith("\n")
    for line in text.splitlines():
        assert line == "" or line.startswith(("<!--", "#", "- "))
        if line.startswith("- "):
            assert line.count("e.g. web/src/pages/") == 1 and line.endswith(".tsx")
    assert len(text.splitlines()) < 5 * 14


def test_a_complete_default_cap_is_4000_characters(repo: Path) -> None:
    uses = {
        f"web/src/{'d' * 60}{d}/Component{c:02d}.tsx": [
            f"web/src/{'p' * 60}/Page{i}.tsx" for i in range(2 + c)
        ]
        for d in range(5)
        for c in range(12)
    }
    _index(repo, uses)

    assert write_ui_inventory(repo) is True

    assert len(_text(repo)) <= 4000


def test_a_partial_index_is_used(repo: Path) -> None:
    db = _index(repo, _ui_uses())
    _set_state(db, "partial")

    assert write_ui_inventory(repo) is True


@pytest.mark.parametrize("state", ["indexing", "failed"])
def test_an_unfinished_index_writes_nothing(repo: Path, state: str) -> None:
    _set_state(_index(repo, _ui_uses()), state)

    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_a_tracked_codegraph_dir_writes_nothing(repo: Path) -> None:
    _index(repo, _ui_uses())
    _git(repo, "add", "-f", ".codegraph/codegraph.db")

    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_a_tracked_inventory_file_is_left_alone(repo: Path) -> None:
    _index(repo, _ui_uses())
    (repo / _INVENTORY).write_text("their content\n")
    _git(repo, "add", "-f", _INVENTORY)

    assert write_ui_inventory(repo) is False
    assert (repo / _INVENTORY).read_text() == "their content\n"


def test_a_symlinked_whygraph_dir_writes_nothing(repo: Path, tmp_path: Path) -> None:
    _index(repo, _ui_uses())
    (repo / ".whygraph").rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / ".whygraph").symlink_to(elsewhere)

    assert write_ui_inventory(repo) is False
    assert list(elsewhere.iterdir()) == []


def test_a_symlinked_inventory_file_is_not_written_through(
    repo: Path, tmp_path: Path
) -> None:
    _index(repo, _ui_uses())
    victim = tmp_path / "victim.md"
    victim.write_text("keep\n")
    (repo / _INVENTORY).symlink_to(victim)

    assert write_ui_inventory(repo) is False
    assert victim.read_text() == "keep\n"


def test_a_missing_whygraph_dir_writes_nothing(repo: Path) -> None:
    _index(repo, _ui_uses())
    (repo / ".whygraph").rmdir()

    assert write_ui_inventory(repo) is False
    assert not (repo / ".whygraph").exists()


def test_a_symlinked_codegraph_dir_writes_nothing(repo: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    build_fake_codegraph_db(elsewhere / "codegraph.db")
    (repo / ".codegraph").symlink_to(elsewhere)

    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_no_index_writes_nothing(repo: Path) -> None:
    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_a_view_named_nodes_writes_nothing(repo: Path) -> None:
    db = _index(repo, _ui_uses())
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE nodes RENAME TO real_nodes")
        conn.execute("CREATE VIEW nodes AS SELECT * FROM real_nodes")

    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_a_file_that_is_not_a_database_writes_nothing(repo: Path) -> None:
    (repo / ".codegraph").mkdir()
    (repo / ".codegraph" / "codegraph.db").write_bytes(b"not a database" * 100)

    assert write_ui_inventory(repo) is False


def test_a_busy_index_skips(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _index(repo, _ui_uses())

    def locked(db: Path) -> list:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = 5  # type: ignore[attr-defined]
        raise error

    monkeypatch.setattr(ui_inventory, "_read_rows", locked)

    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_the_query_deadline_skips(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _index(repo, {f"{_UI}/C{i}.tsx": _pages(3000) for i in range(3)})
    monkeypatch.setattr(ui_inventory.core_crawler, "CORE_INDEX_QUERY_SEC", 0)

    with caplog.at_level("WARNING", logger="whygraph.scan.ui_inventory"):
        assert write_ui_inventory(repo) is False
    assert "ran past 0 s" in caplog.text


def test_no_shared_directory_removes_a_stale_file(repo: Path) -> None:
    _index(repo, {f"{_UI}/Button.tsx": _pages(5), f"{_UI}/Input.tsx": _pages(5)})
    (repo / _INVENTORY).write_text("old\n")

    assert write_ui_inventory(repo) is False
    assert not (repo / _INVENTORY).exists()


def test_a_write_failure_returns_false_and_leaves_no_temp_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _index(repo, _ui_uses())

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ui_inventory.os, "replace", boom)

    assert write_ui_inventory(repo) is False
    assert list((repo / ".whygraph").iterdir()) == []


def test_a_second_write_replaces_the_first(repo: Path) -> None:
    _index(repo, _ui_uses())
    assert write_ui_inventory(repo) is True
    first = _text(repo)

    _index(repo, {**_ui_uses(), f"{_UI}/Extra.tsx": _pages(6)})
    assert write_ui_inventory(repo) is True

    assert "Extra" in _text(repo) and "Extra" not in first
    assert [p.name for p in (repo / ".whygraph").iterdir()] == ["ui-inventory.md"]
