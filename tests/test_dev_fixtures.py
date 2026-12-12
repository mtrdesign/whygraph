"""Tests for ``scripts/dev_fixtures.sh`` - the dev modes' scratch repos.

The script clones the checkout it lives in, so each test copies it into a tiny
throwaway "checkout" (a one-commit repo) to keep the clone fast and offline.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "dev_fixtures.sh"
BENCH_BUILDER = Path("scripts") / "agent_evals" / "fixtures" / "why" / "build.sh"
UI_BUILDER = Path("scripts") / "agent_evals" / "fixtures" / "ui" / "build.sh"
UI_FIXTURE = SCRIPT.parent / "agent_evals" / "fixtures" / "ui"


def _git(*args: str, cwd: Path) -> str:
    """Run git with no user or system config and return its stdout."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout


def _checkout(tmp_path: Path) -> Path:
    """A one-commit repo holding the script and the benchmark builder it calls."""
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / SCRIPT.name)
    (root / BENCH_BUILDER).parent.mkdir(parents=True)
    shutil.copy(SCRIPT.parent.parent / BENCH_BUILDER, root / BENCH_BUILDER)
    (root / UI_BUILDER).parent.mkdir(parents=True)
    shutil.copy(SCRIPT.parent.parent / UI_BUILDER, root / UI_BUILDER)
    _git("init", "-q", "-b", "main", cwd=root)
    _git("add", "-A", cwd=root)
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t.invalid",
        "commit",
        "-q",
        "-m",
        "init",
        cwd=root,
    )
    return root


def _run(checkout: Path, repos: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(checkout.parent / "home"),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result = subprocess.run(
        ["sh", str(checkout / "scripts" / SCRIPT.name), str(repos)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result


def _head(repo: Path) -> str:
    return _git("rev-parse", "HEAD", cwd=repo).strip()


def _empty_files(root: Path) -> None:
    """Delete every file under ``root`` but keep the directories."""
    for path in root.rglob("*"):
        if path.is_file() or path.is_symlink():
            path.unlink()


def test_script_parses() -> None:
    assert subprocess.run(["sh", "-n", str(SCRIPT)]).returncode == 0


def test_creates_both_repos(tmp_path: Path) -> None:
    checkout, repos = _checkout(tmp_path), tmp_path / "repos"
    _run(checkout, repos)

    assert _head(repos / "whygraph") == _head(checkout)
    assert _git("rev-list", "--count", "HEAD", cwd=repos / "demo").strip() == "3"
    assert _git("rev-list", "--count", "HEAD", cwd=repos / "why-bench").strip() == "12"
    assert (
        _git("rev-list", "--count", "HEAD", cwd=repos / "why-bench-blank").strip()
        == "1"
    )
    tree = "HEAD^{tree}"
    assert _git("rev-parse", tree, cwd=repos / "why-bench") == _git(
        "rev-parse", tree, cwd=repos / "why-bench-blank"
    )
    deep = repos / "why-bench-deep"
    assert _git("rev-list", "--count", "HEAD", cwd=deep).strip() == "162"
    assert _git("rev-parse", tree, cwd=deep) == _git(
        "rev-parse", tree, cwd=repos / "why-bench"
    )


def test_deep_buries_each_reason_under_style_commits(tmp_path: Path) -> None:
    """Plan 69: blame on a constrained line names a style commit, not the reason."""
    checkout, repos = _checkout(tmp_path), tmp_path / "repos"
    _run(checkout, repos)
    deep = repos / "why-bench-deep"
    for path, needle in (
        ("client.py", "MAX_ATTEMPTS = 3"),
        ("export.py", "key = _by_id"),
        ("price.py", "rounding=ROUND_HALF_EVEN"),
    ):
        lines = (deep / path).read_text().splitlines()
        n = next(i for i, line in enumerate(lines, 1) if needle in line)
        blame = _git("blame", "--porcelain", "-L", f"{n},{n}", path, cwd=deep)
        summary = next(x for x in blame.splitlines() if x.startswith("summary "))
        assert summary.startswith(("summary style(", "summary refactor(")), summary
        assert "(25)" in summary


def test_past_holds_three_removed_attempts(tmp_path: Path) -> None:
    """Plan 76: each removed attempt is a pair of commits; the tree is why-bench's."""
    checkout, repos = _checkout(tmp_path), tmp_path / "repos"
    _run(checkout, repos)
    past = repos / "why-bench-past"
    assert _git("rev-list", "--count", "HEAD", cwd=past).strip() == "168"
    tree = "HEAD^{tree}"
    assert _git("rev-parse", tree, cwd=past) == _git(
        "rev-parse", tree, cwd=repos / "why-bench"
    )
    subjects = _git("log", "--format=%s", cwd=past).splitlines()
    for added, removed in (
        (
            "feat(client): cache the responses",
            "revert(client): remove the response cache",
        ),
        (
            "feat(export): use a semicolon delimiter",
            "revert(export): remove the semicolon delimiter",
        ),
        (
            "feat(price): add five-cent cash rounding",
            "revert(price): remove the five-cent cash rounding",
        ),
    ):
        assert subjects.index(removed) == subjects.index(added) - 1
    bodies = _git("log", "--format=%b", "--grep=^revert(", cwd=past)
    assert "60 seconds" in bodies
    assert "splits on commas" in bodies
    assert "0.025 becomes 0.05" in bodies


def test_creates_ui_bench(tmp_path: Path) -> None:
    checkout, repos = _checkout(tmp_path), tmp_path / "repos"
    _run(checkout, repos)

    assert _git("rev-list", "--count", "HEAD", cwd=repos / "ui-bench").strip() == "11"


def test_healthy_repos_are_left_alone(tmp_path: Path) -> None:
    checkout, repos = _checkout(tmp_path), tmp_path / "repos"
    _run(checkout, repos)
    marker = repos / "whygraph" / "local-edit.txt"
    marker.write_text("keep me")
    demo_head = _head(repos / "demo")

    result = _run(checkout, repos)

    assert result.stdout == ""
    assert marker.read_text() == "keep me"
    assert _head(repos / "demo") == demo_head


def test_rebuilds_repos_emptied_down_to_their_directories(tmp_path: Path) -> None:
    checkout, repos = _checkout(tmp_path), tmp_path / "repos"
    _run(checkout, repos)
    for name in ("whygraph", "demo"):
        _empty_files(repos / name)
        assert (repos / name / ".git").is_dir()
        assert not (repos / name / ".git" / "HEAD").exists()

    result = _run(checkout, repos)

    assert "cloning" in result.stdout and "creating" in result.stdout
    assert _head(repos / "whygraph") == _head(checkout)
    assert _git("rev-list", "--count", "HEAD", cwd=repos / "demo").strip() == "3"


# --- the ui-bench fixture itself --------------------------------------------

COMPONENTS = (
    "Button",
    "Input",
    "Field",
    "Select",
    "ConfirmAction",
    "Toolbar",
    "EmptyNotice",
)
HIDDEN = ("ui_s1", "ui_1", "ui_2", "nb_1", "nb_2", "nb_3")
HEX_COLOUR = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def _build_ui(target: Path) -> Path:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(target.parent),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result = subprocess.run(
        ["sh", str(UI_FIXTURE / "build.sh"), str(target)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return target


def _unittest(repo: Path, *modules: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", "-m", "unittest", *modules],
        cwd=repo,
        env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )


def test_ui_builder_parses() -> None:
    for name in ("build.sh", "check.sh"):
        assert subprocess.run(["sh", "-n", str(UI_FIXTURE / name)]).returncode == 0


def test_ui_visible_tests_pass(tmp_path: Path) -> None:
    repo = _build_ui(tmp_path / "ui-bench")

    result = _unittest(repo)

    assert result.returncode == 0, result.stderr


def test_ui_hidden_tests_fail_before_the_task(tmp_path: Path) -> None:
    repo = _build_ui(tmp_path / "ui-bench")
    for name in HIDDEN:
        module = f"test_hidden_{name}"
        shutil.copy(UI_FIXTURE / "hidden" / f"{module}.py", repo / f"{module}.py")
        assert _unittest(repo, module).returncode != 0, f"{module} passes untouched"


def test_ui_each_component_has_two_relative_importers(tmp_path: Path) -> None:
    repo = _build_ui(tmp_path / "ui-bench")
    sources = {p: p.read_text() for p in (repo / "web" / "src").rglob("*.tsx")}
    for name in COMPONENTS:
        importers = {
            p.name
            for p, text in sources.items()
            if p.stem != name
            and re.search(
                rf'import \{{[^}}]*\b{name}\b[^}}]*\}} from "\.[^"]*/{name}"', text
            )
        }
        assert len(importers) >= 2, f"{name} is imported by {sorted(importers)}"


def test_ui_has_no_literal_colour_and_one_raw_select(tmp_path: Path) -> None:
    """Only the legacy spinner, the UI3 trap, holds literal colours."""
    repo = _build_ui(tmp_path / "ui-bench")
    tracked = _git("ls-files", cwd=repo).split()
    coloured = [r for r in tracked if HEX_COLOUR.search((repo / r).read_text())]
    assert coloured == ["web/src/components/legacy/Spinner.tsx"]
    raw = [
        r for r in tracked if r.endswith(".tsx") and "<select" in (repo / r).read_text()
    ]
    assert raw == ["web/src/components/ui/Select.tsx"]


def test_ui_conventions_are_stated_in_commit_bodies(tmp_path: Path) -> None:
    repo = _build_ui(tmp_path / "ui-bench")

    bodies = _git("log", "--format=%b", cwd=repo)

    assert "never a raw `select`" in bodies
    assert "No literal colours; use the tokens" in bodies


def test_ui_fixed_dates_give_the_same_head(tmp_path: Path) -> None:
    first = _build_ui(tmp_path / "a" / "ui-bench")
    second = _build_ui(tmp_path / "b" / "ui-bench")

    assert _head(first) == _head(second)


def test_ui_check_script_passes() -> None:
    result = subprocess.run(
        ["sh", str(UI_FIXTURE / "check.sh")], capture_output=True, text=True
    )

    assert result.returncode == 0, result.stderr
