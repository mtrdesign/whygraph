"""Tests for ``assets/retired.json`` and the retire rules that read it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from whygraph import agents, assets

REPO = Path(__file__).resolve().parent.parent
GENERATOR = REPO / "scripts" / "gen_retired_assets.py"
RETIRED_JSON = REPO / "src" / "whygraph" / "assets" / "retired.json"

CURSOR_KEYS = {
    "commands/rationale.md": "ecb7e6b745fe46d65a8085e6014cf99ced2ac5ec2d7c8c233f522781f80adf3b",
    "commands/whygraph-implement.md": "b156c3c20379ae0a8eea39f7aef3496e0d1a62c8065e9e558f29b95ffe63e348",
    "commands/whygraph-plan.md": "1db74273fd9fb1a2c0dde52a5501a4ab5cb4903960323ffb909094841e3b8613",
}


def _tags() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO), "tag", "--list", "v*"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return out.split()


def _v2_0_0_block() -> str:
    """Body of the v2.0.0 ``claude-code/CLAUDE.md`` (needs the release tags)."""
    try:
        text = subprocess.run(
            [
                "git",
                "-C",
                str(REPO),
                "show",
                "v2.0.0:src/whygraph/assets/claude-code/CLAUDE.md",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("release tags are not fetched")
    return text.rstrip("\n")


# ---- retired.json ----------------------------------------------------------


def test_retired_json_loads_into_both_maps() -> None:
    cursor = assets.RETIRED_ASSETS["cursor"]
    for rel, sha in CURSOR_KEYS.items():
        assert sha in cursor[rel]
    assert all(isinstance(h, frozenset) for h in cursor.values())
    assert assets.RETIRED_BLOCKS["claude-code"]["CLAUDE.md"]
    assert all(
        isinstance(h, frozenset)
        for rels in assets.RETIRED_BLOCKS.values()
        for h in rels.values()
    )


def test_retired_files_never_list_a_shipped_path() -> None:
    for subdir, rels in assets.RETIRED_ASSETS.items():
        for rel in rels:
            assert not (RETIRED_JSON.parent / subdir / rel).exists(), (subdir, rel)


def test_generator_is_idempotent() -> None:
    if not _tags():
        pytest.skip("release tags are not fetched")
    before = RETIRED_JSON.read_bytes()
    subprocess.run([sys.executable, str(GENERATOR)], check=True, capture_output=True)
    assert RETIRED_JSON.read_bytes() == before


# ---- retire rules with no manifest -----------------------------------------


def _cursor() -> agents.AgentTarget:
    return agents.resolve_agent("cursor")


def _claude() -> agents.AgentTarget:
    return agents.resolve_agent("claude")


def _cursor_source(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    (src / "skills" / "a").mkdir(parents=True)
    (src / "skills" / "a" / "SKILL.md").write_text("SKILL", encoding="utf-8")
    return src


def test_no_manifest_known_retired_file_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "proj" / ".cursor" / "commands" / "rationale.md"
    old.parent.mkdir(parents=True)
    old.write_text("OLD RATIONALE", encoding="utf-8")
    sha = assets._sha("OLD RATIONALE")
    monkeypatch.setitem(
        assets.RETIRED_ASSETS["cursor"], "commands/rationale.md", frozenset({sha})
    )
    result = assets.install_assets(
        _cursor(), tmp_path / "proj", source=_cursor_source(tmp_path)
    )

    assert result.removed == [old] and result.needs_confirmation == []
    assert not old.exists()


def test_no_manifest_edited_retired_file_asks(tmp_path: Path) -> None:
    old = tmp_path / "proj" / ".cursor" / "commands" / "rationale.md"
    old.parent.mkdir(parents=True)
    old.write_text("MY OWN EDIT", encoding="utf-8")

    result = assets.install_assets(
        _cursor(), tmp_path / "proj", source=_cursor_source(tmp_path)
    )

    assert old in result.needs_confirmation and old.read_text() == "MY OWN EDIT"


def _claude_source(tmp_path: Path, body: str) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "CLAUDE.md").write_text(body, encoding="utf-8")
    return src


def _project_with_block(tmp_path: Path, body: str) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    claude_md = project / ".claude" / "CLAUDE.md"
    claude_md.parent.mkdir(parents=True)
    claude_md.write_text(
        f"before\n\n{assets.BEGIN_MARKER}\n{body}\n{assets.END_MARKER}\n\nafter\n",
        encoding="utf-8",
    )
    return project, claude_md


def test_no_manifest_old_block_is_replaced_without_force(tmp_path: Path) -> None:
    old = _v2_0_0_block()
    assert assets._sha(old) in assets.RETIRED_BLOCKS["claude-code"]["CLAUDE.md"]
    project, claude_md = _project_with_block(tmp_path, old)

    result = assets.install_assets(
        _claude(), project, source=_claude_source(tmp_path, "NEW BODY\n")
    )

    assert claude_md in result.overwritten and result.needs_confirmation == []
    text = claude_md.read_text(encoding="utf-8")
    assert "NEW BODY" in text and old not in text
    assert text.startswith("before\n") and text.endswith("after\n")
    assert assets.read_manifest(project)["files"]["claude/CLAUDE.md"] == assets._sha(
        "NEW BODY"
    )


def test_no_manifest_edited_old_block_asks(tmp_path: Path) -> None:
    project, claude_md = _project_with_block(
        tmp_path, _v2_0_0_block() + "\nMy own line."
    )

    result = assets.install_assets(
        _claude(), project, source=_claude_source(tmp_path, "NEW BODY\n")
    )

    assert claude_md in result.needs_confirmation
    assert "My own line." in claude_md.read_text(encoding="utf-8")


def test_old_block_with_a_manifest_entry_follows_the_normal_table(
    tmp_path: Path,
) -> None:
    # The retired-block rule is only for installs with no manifest entry:
    # with one, an edit (hash differs from the entry) still asks.
    old = _v2_0_0_block()
    project, claude_md = _project_with_block(tmp_path, old)
    src = _claude_source(tmp_path, "NEW BODY\n")
    assets.install_assets(_claude(), project, source=src, force=True)
    claude_md.write_text(
        f"{assets.BEGIN_MARKER}\n{old}\n{assets.END_MARKER}\n", encoding="utf-8"
    )
    (src / "CLAUDE.md").write_text("NEWER BODY\n", encoding="utf-8")

    result = assets.install_assets(_claude(), project, source=src)

    assert claude_md in result.needs_confirmation
