"""Tests for ``assets.remove_agent_files`` and ``_strip_block`` (plan 66, test 9b).

Removing an agent deletes the files WhyGraph installed for it and strips
its block from an append-merged file, never the user's own text. VS Code
and Codex are retired, so their trees no longer ship: nothing here may read
a packaged tree.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from whygraph import agents, assets
from whygraph.agents import HttpMcp
from whygraph.project_setup import initialize_project

BEGIN = assets.BEGIN_MARKER
END = assets.END_MARKER
BLOCK_BODY = "## WhyGraph\n\nOLD BLOCK"
USER = "# Team rules\n\nWrite tests.\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


@pytest.fixture(autouse=True)
def _no_packaged_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removal must never read a packaged tree (the retired ones are gone)."""

    def boom(target):
        raise AssertionError(f"packaged tree read for {target.name}")

    monkeypatch.setattr(assets, "packaged_assets_for", boom)


@pytest.fixture
def known(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-manifest hashes for one VS Code file and one VS Code block."""
    monkeypatch.setitem(
        assets.RETIRED_ASSETS,
        "vscode",
        {"agents/planner.agent.md": frozenset({_sha("PLANNER\n")})},
    )
    monkeypatch.setitem(
        assets.RETIRED_BLOCKS,
        "vscode",
        {"copilot-instructions.md": frozenset({_sha(BLOCK_BODY)})},
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _write(repo: Path, rel: str, text: str | bytes) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _block(body: str = BLOCK_BODY) -> str:
    return f"{BEGIN}\n{body}\n{END}\n"


def _remove(repo: Path, name: str = "vscode", **kw) -> assets.InstallResult:
    return assets.remove_agent_files(agents.resolve_agent(name), repo, **kw)


# ---- files -----------------------------------------------------------------


@pytest.mark.usefixtures("known")
def test_unedited_file_is_deleted_with_its_empty_dirs(repo: Path) -> None:
    path = _write(repo, ".github/agents/planner.agent.md", "PLANNER\n")

    result = _remove(repo)

    assert result.removed == [path] and not path.exists()
    assert not (repo / ".github" / "agents").exists()


@pytest.mark.usefixtures("known")
def test_edited_file_asks_and_force_deletes(repo: Path) -> None:
    path = _write(repo, ".github/agents/planner.agent.md", "MINE\n")

    asked = _remove(repo)
    assert asked.needs_confirmation == [path] and path.exists()
    assert "-MINE" in asked.diffs[path]

    forced = _remove(repo, force=True)
    assert forced.removed == [path] and not path.exists()
    assert forced.reasons[path] == "edited since it was installed; will be deleted"


@pytest.mark.usefixtures("known")
def test_tracked_file_asks_until_confirmed(repo: Path) -> None:
    path = _write(repo, ".github/agents/planner.agent.md", "PLANNER\n")
    _git(repo, "add", ".")

    asked = _remove(repo, force=True)
    assert asked.needs_confirmation == [path] and path.exists()
    assert asked.reasons[path] == "tracked by git"

    done = _remove(repo, confirm_tracked=[".github/agents/planner.agent.md"])
    assert done.removed == [path] and not path.exists()


@pytest.mark.usefixtures("known")
def test_dry_run_reports_and_touches_nothing(repo: Path) -> None:
    path = _write(repo, ".github/agents/planner.agent.md", "PLANNER\n")
    merged = _write(repo, ".github/copilot-instructions.md", USER + "\n" + _block())

    dry = _remove(repo, dry_run=True)
    assert dry.removed == [path] and dry.overwritten == [merged]
    assert path.exists() and merged.read_text() == USER + "\n" + _block()

    real = _remove(repo)
    assert real.removed == dry.removed and real.overwritten == dry.overwritten
    assert real.diffs == dry.diffs


def test_manifest_keys_and_bases_are_dropped(repo: Path) -> None:
    path = _write(repo, ".github/agents/x.agent.md", "X\n")
    base = _write(repo, ".whygraph/asset-bases/vscode/agents/x.agent.md", "X\n")
    other = _write(repo, ".whygraph/asset-bases/claude/skills/y/SKILL.md", "Y\n")
    manifest = {
        "version": "2.10.0",
        "files": {
            "vscode/agents/x.agent.md": _sha("X\n"),
            "claude/CLAUDE.md": "a" * 64,
        },
        "bases": {
            "vscode/agents/x.agent.md": "b" * 64,
            "claude/skills/y/SKILL.md": "c" * 64,
        },
    }
    _write(repo, ".whygraph/assets.json", json.dumps(manifest))

    result = _remove(repo)

    assert result.removed == [path]
    assert not base.parent.parent.exists() and other.exists()
    after = json.loads((repo / ".whygraph/assets.json").read_text())
    assert after == {
        "version": "2.10.0",
        "files": {"claude/CLAUDE.md": "a" * 64},
        "bases": {"claude/skills/y/SKILL.md": "c" * 64},
    }


# ---- blocks ------------------------------------------------------------------


@pytest.mark.usefixtures("known")
def test_block_is_stripped_and_the_user_text_kept(repo: Path) -> None:
    path = _write(
        repo, ".github/copilot-instructions.md", USER + "\n" + _block() + "Tail\n"
    )

    result = _remove(repo)

    assert result.overwritten == [path]
    assert path.read_text() == USER + "Tail\n"


@pytest.mark.usefixtures("known")
def test_file_with_only_the_block_is_deleted(repo: Path) -> None:
    path = _write(repo, "AGENTS.md", "\n" + _block())
    # Codex's block, known through the manifest this time.
    _write(
        repo,
        ".whygraph/assets.json",
        json.dumps(
            {"version": "2.10.0", "files": {"codex/AGENTS.md": _sha(BLOCK_BODY)}}
        ),
    )

    result = _remove(repo, "codex")

    assert result.removed == [path] and not path.exists()
    keys = json.loads((repo / ".whygraph/assets.json").read_text())["files"]
    assert keys == {}


@pytest.mark.usefixtures("known")
def test_edited_block_asks_and_force_strips(repo: Path) -> None:
    path = _write(repo, ".github/copilot-instructions.md", USER + "\n" + _block("MINE"))

    asked = _remove(repo)
    assert asked.needs_confirmation == [path]
    assert path.read_text() == USER + "\n" + _block("MINE")

    forced = _remove(repo, force=True)
    assert forced.overwritten == [path] and path.read_text() == USER


@pytest.mark.usefixtures("known")
def test_tracked_merge_file_asks(repo: Path) -> None:
    path = _write(repo, ".github/copilot-instructions.md", USER + "\n" + _block())
    _git(repo, "add", ".")

    asked = _remove(repo)
    assert (
        asked.needs_confirmation == [path] and asked.reasons[path] == "tracked by git"
    )

    done = _remove(repo, confirm_tracked=[".github/copilot-instructions.md"])
    assert done.overwritten == [path] and path.read_text() == USER


@pytest.mark.usefixtures("known")
@pytest.mark.parametrize(
    "text",
    [
        pytest.param(USER + _block() + _block(), id="two-blocks"),
        pytest.param(f"{USER}{BEGIN}\nX\n```\n{END}\n```\n", id="end-in-a-fence"),
        pytest.param(f"{USER}{END}\nX\n{BEGIN}\n", id="end-before-begin"),
        pytest.param(f"{USER}{BEGIN}\nX\n", id="no-end"),
    ],
)
def test_bad_markers_are_refused_with_no_edit(repo: Path, text: str) -> None:
    path = _write(repo, ".github/copilot-instructions.md", text)

    result = _remove(repo, force=True)

    assert result.refused == [path] and path.read_text() == text
    assert (
        result.reasons[path]
        == "WhyGraph markers are missing, duplicated or out of order"
    )


@pytest.mark.usefixtures("known")
def test_markers_quoted_in_a_fence_alone_are_not_a_block(repo: Path) -> None:
    text = f"{USER}```\n{BEGIN}\n{END}\n```\n"
    path = _write(repo, ".github/copilot-instructions.md", text)

    result = _remove(repo, force=True)

    assert (
        result.refused == [] and result.overwritten == [] and path.read_text() == text
    )


@pytest.mark.usefixtures("known")
def test_non_utf8_merge_file_is_refused(repo: Path) -> None:
    data = b"\xff\xfe" + _block().encode()
    path = _write(repo, ".github/copilot-instructions.md", data)

    result = _remove(repo, force=True)

    assert result.refused == [path] and path.read_bytes() == data


@pytest.mark.usefixtures("known")
def test_symlinked_merge_file_is_refused(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(USER + "\n" + _block())
    path = repo / ".github" / "copilot-instructions.md"
    path.parent.mkdir()
    path.symlink_to(outside)

    result = _remove(repo, force=True)

    assert result.refused == [path]
    assert outside.read_text() == USER + "\n" + _block()


def test_a_real_old_block_is_known_without_a_manifest(repo: Path) -> None:
    """A v2.10.0 VS Code block body is in ``retired.json``: stripped without asking."""
    shown = subprocess.run(
        ["git", "show", "v2.10.0:src/whygraph/assets/vscode/copilot-instructions.md"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    if shown.returncode != 0:
        pytest.skip("the v2.10.0 tag is not available in this checkout")
    path = _write(
        repo,
        ".github/copilot-instructions.md",
        USER + "\n" + _block(shown.stdout.rstrip("\n")),
    )

    result = _remove(repo)

    assert result.overwritten == [path] and path.read_text() == USER


# ---- through initialize_project ------------------------------------------


def _init(repo: Path, **kw):
    kw.setdefault("agents", [])
    return initialize_project(
        repo, hooks=False, mcp=HttpMcp(slug="demo"), marker=None, **kw
    )


@pytest.mark.usefixtures("known")
def test_initialize_removes_a_retired_agent_and_preview_matches(repo: Path) -> None:
    _write(repo, ".github/agents/planner.agent.md", "PLANNER\n")
    _write(repo, ".github/copilot-instructions.md", USER + "\n" + _block())
    _write(
        repo,
        ".vscode/mcp.json",
        json.dumps(
            {
                "servers": {
                    "whygraph": {
                        "type": "http",
                        "url": "http://127.0.0.1:${input:whygraph-port}/mcp/demo",
                    }
                }
            }
        ),
    )

    preview = _init(repo, agent_actions={"vscode": "remove"}, dry_run=True)
    real = _init(repo, agent_actions={"vscode": "remove"})

    assert preview.asset_files == real.asset_files
    by = {f.file: f for f in real.asset_files}
    assert by[".github/agents/planner.agent.md"].status == "delete"
    assert by[".github/copilot-instructions.md"].status == "overwrite"
    assert (repo / ".github" / "copilot-instructions.md").read_text() == USER
    assert (
        "whygraph" not in json.loads((repo / ".vscode/mcp.json").read_text())["servers"]
    )


def test_initialize_refuses_only_the_agent_with_an_unsafe_path(
    repo: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AGENTS.md").write_text(_block())
    (repo / "AGENTS.md").symlink_to(outside / "AGENTS.md")

    _write(repo, ".codex/agents/planner.toml", "x\n")

    result = _init(repo, agent_actions={"codex": "remove"}, contained=True)

    refused = [f for f in result.asset_files if f.status == "refused"]
    assert [(f.agent, f.file) for f in refused] == [("codex", ".")]
    assert (outside / "AGENTS.md").read_text() == _block()
    assert (repo / ".codex" / "agents" / "planner.toml").exists()


def test_initialize_refuses_migrate_of_a_retired_agent(repo: Path) -> None:
    with pytest.raises(agents.AgentRetired):
        _init(repo, agent_actions={"codex": "migrate"})
    assert not (repo / ".gitignore").exists()


def test_entry_is_ours_only_for_this_portal_shape(repo: Path) -> None:
    vscode = agents.resolve_agent("vscode")
    config = repo / ".vscode" / "mcp.json"
    config.parent.mkdir()

    def entry(value: object) -> bool:
        config.write_text(json.dumps({"servers": {"whygraph": value}}))
        return agents.entry_is_ours(vscode, repo, "demo")

    assert entry(
        {"type": "http", "url": "http://127.0.0.1:${input:whygraph-port}/mcp/demo"}
    )
    assert not entry({"type": "http", "url": "http://127.0.0.1:8765/mcp/other"})
    assert entry({"command": "whygraph-mcp"})  # a 1.x entry WhyGraph wrote
    assert not entry({"command": "my-server"})
    assert not entry({"url": "https://example.com/my-own-server"})
