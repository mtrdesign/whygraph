"""Tests for the ``wg-claude-md`` skill's ``claude_md_tool.py`` (plan 73).

The tool ships as a skill asset and runs with the user's ``python3`` (3.9 or
later, standard library only), so it is loaded from its file, not imported.
"""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from whygraph.services.git.credentials import PROVIDER_KEY_PATTERN, TOKEN_PATTERN

TOOL = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "whygraph"
    / "assets"
    / "claude-code"
    / "skills"
    / "wg-claude-md"
    / "claude_md_tool.py"
)
_spec = importlib.util.spec_from_file_location("claude_md_tool", TOOL)
tool = importlib.util.module_from_spec(_spec)
sys.modules["claude_md_tool"] = tool
_old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
try:
    _spec.loader.exec_module(tool)  # no __pycache__ beside the asset
finally:
    sys.dont_write_bytecode = _old

VALID = """# Demo

A small service for orders.

## Commands
- `make test` - before a pull request

## Boundaries
- Do not change `src/app.py` by hand - the build writes it.
"""
RULE = '---\npaths:\n  - "src/billing/**"\n---\n- Do not retry the importer - the vendor bills each call.\n'
BLOCK = (
    "<!-- CODEGRAPH_START -->\n#### IMPORTANT\n`no/such.py` "
    + "x" * 450
    + "\n<!-- CODEGRAPH_END -->\n"
)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    for name in (
        "src/app.py",
        "src/billing/importer.py",
        "docs/guide.md",
        "web/a.ts",
        "web/b.ts",
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x\n")
    git(tmp_path, "init", "-q", str(root))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")
    monkeypatch.chdir(root)
    return root


def old_file(root: Path, text: str) -> None:
    (root / "CLAUDE.md").write_bytes(text.encode())
    git(root, "add", "CLAUDE.md")
    git(root, "commit", "-qm", "claude")


def run(capsys, *args: str) -> tuple[int, str]:
    code = tool.main(list(args))
    return code, capsys.readouterr().out


def draft(root: Path, text: str, rules: dict[str, str] | None = None) -> None:
    (root / tool.WORK / "draft" / "CLAUDE.md").write_bytes(text.encode())
    for name, body in (rules or {}).items():
        (root / tool.WORK / "draft" / "rules" / name).write_text(body)


def checked(repo, capsys, text, rules=None, old=None, ledger=None):
    if old is not None:
        old_file(repo, old)
    assert run(capsys, "start")[0] == 0
    draft(repo, text, rules)
    if ledger is None and old is not None:
        count = len(tool.old_rules(old))
        ledger = "## Kept\n" + "".join(f"- R{i}\n" for i in range(1, count + 1))
    if ledger is not None:
        (repo / tool.WORK / "ledger.md").write_text(ledger)
    return run(capsys, "check")


def digest(out: str) -> str:
    return next(line for line in out.splitlines() if line.startswith("OK: "))[4:]


# ---- check ------------------------------------------------------------------


def test_a_valid_draft_has_no_finding(repo, capsys):
    code, out = checked(repo, capsys, VALID, {"billing.md": RULE})
    assert code == 0 and "ERROR" not in out and "WARNING" not in out and "OK: " in out


TOKENS = [
    "ghp_" + "B" * 30,
    "wgc_" + "B" * 30,
    "sk-" + "B" * 30,
    "github_pat_" + "B" * 30,
    "AKIA" + "B" * 16,
    "xoxb-" + "1" * 20,
    "-----BEGIN RSA PRIVATE KEY-----",
    "https://user:pass@host/x",
]


@pytest.mark.parametrize("token", TOKENS)
@pytest.mark.parametrize(
    "where",
    [
        "- Token {}\n",
        "<!-- {} -->\n",
        "```\n{}\n```\n",
        "- `config/{}.json`\n",
        "@{}\n",
    ],
)
def test_a_secret_is_an_error_and_is_never_printed(repo, capsys, token, where):
    code, out = checked(repo, capsys, VALID + where.format(token))
    assert code == 1 and "ERROR: CLAUDE.md: secret" in out and token not in out


@pytest.mark.parametrize(
    "token",
    [
        "ghs_" + "1234_" + "C" * 40,
        "gho_" + "D" * 36,
        "wgc_" + "E" * 43,
        "sk-ant-" + "F" * 40,
    ],
)
def test_what_the_portal_redacts_is_a_secret(repo, capsys, token):
    """Each example the two patterns of ``credentials.py`` match stops the write too."""
    assert TOKEN_PATTERN.search(token) or PROVIDER_KEY_PATTERN.search(token)
    code, out = checked(repo, capsys, VALID + f"- Token {token}\n")
    assert code == 1 and "ERROR: CLAUDE.md: secret" in out and token not in out


@pytest.mark.parametrize(
    "text",
    ["highs_and_lows are fine", "git@github.com:a/b.git", "http://localhost:8080/x@y"],
)
def test_ordinary_text_is_no_secret(repo, capsys, text):
    assert checked(repo, capsys, VALID + f"- {text}\n")[0] == 0


def test_size_blocks_a_new_file_and_a_file_that_grew(repo, capsys):
    long = VALID + "- a line\n" * 200
    assert "ERROR: CLAUDE.md: size" in checked(repo, capsys, long)[1]
    assert "ERROR: CLAUDE.md: size" in checked(repo, capsys, long, old=VALID)[1]


def test_size_is_a_warning_when_the_old_file_was_larger(repo, capsys):
    long = VALID + "- a line\n" * 200
    code, out = checked(repo, capsys, long, old=long + "- a line\n")
    assert code == 0 and "WARNING: CLAUDE.md: size" in out


def test_html_comments_do_not_count(repo, capsys):
    assert checked(repo, capsys, VALID + "<!--\n" + "note\n" * 300 + "-->\n")[0] == 0


def test_an_unclosed_comment_is_an_error(repo, capsys):
    assert (
        "ERROR: CLAUDE.md: unclosed"
        in checked(repo, capsys, VALID + "<!--\nhidden\n")[1]
    )


def test_a_start_marker_without_an_end_hides_nothing(repo, capsys):
    _, out = checked(
        repo, capsys, VALID + "<!-- Begin with the docs -->\n" + "- ALWAYS go\n" * 3
    )
    assert out.count("WARNING: CLAUDE.md: emphasis") == 3


def test_a_fence_inside_a_comment_hides_nothing(repo, capsys):
    assert (
        "emphasis"
        in checked(repo, capsys, VALID + "<!-- example:\n```\n-->\n- ALWAYS go\n")[1]
    )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("CODEGRAPH_START", "CODEGRAPH_END"),
        ("BEGIN whygraph", "END whygraph"),
        ("OPENSPEC:START", "OPENSPEC:END"),
        ("BEGIN:nextjs-agent-rules", "END:nextjs-agent-rules"),
        ("nx configuration start", "nx configuration end"),
    ],
)
def test_a_marker_block_stays_byte_for_byte(repo, capsys, start, end):
    block = f"<!-- {start} -->\n#### IMPORTANT\n<!-- {end} -->\n"
    old = VALID + block
    assert checked(repo, capsys, VALID + block, old=old)[0] == 0
    for changed in (VALID, VALID + block.replace("IMPORTANT", "Important")):
        draft(repo, changed)
        assert "ERROR: CLAUDE.md: foreign-block" in run(capsys, "check")[1]


def test_text_rules_skip_a_marker_block_and_a_fence(repo, capsys):
    text = VALID + BLOCK + "- list\n    ```sh\n    ALWAYS @x no/such.py\n    ```\n"
    code, out = checked(repo, capsys, text, old=text)
    assert code == 0 and "WARNING" not in out


@pytest.mark.parametrize("word", ["docs/missing.md", "src/nope.py"])
def test_a_dead_path_is_a_warning(repo, capsys, word):
    code, out = checked(repo, capsys, VALID + f"- See `{word}`\n")
    assert code == 0 and f"dead-path: line 10: {word}" in out


@pytest.mark.parametrize(
    "word",
    [
        "/api",
        "~/.cache/x",
        "origin/main",
        "application/json",
        "@types/node",
        "src/app.py:12",
        "app.py",
        "billing/importer.py",
        "src/<name>.py",
        "src/**/*.py",
        "Node.js/x",
        "docs/guide.md#top",
        "a/../b.md",
        ".js",
    ],
)
def test_ordinary_words_are_no_dead_path(repo, capsys, word):
    assert "dead-path" not in checked(repo, capsys, VALID + f"- See `{word}`\n")[1]


@pytest.mark.parametrize(
    ("text", "hit"),
    [("NEVER do it", 1), ("YOU **MUST** do it", 1), ("the `NEVER` value", 0)],
)
def test_emphasis(repo, capsys, text, hit):
    assert checked(repo, capsys, VALID + f"- {text}\n")[1].count("emphasis") == hit


def test_at_most_ten_findings_for_a_rule(repo, capsys):
    out = checked(repo, capsys, VALID + "- ALWAYS go\n" * 25)[1]
    assert out.count("emphasis: line") == 10 and "emphasis: 15 more" in out


def test_agents_md_must_be_imported_by_a_new_file(repo, capsys):
    (repo / "AGENTS.md").write_text("x\n")
    git(repo, "add", "AGENTS.md")
    assert "ERROR: CLAUDE.md: agents-md" in checked(repo, capsys, VALID)[1]
    draft(repo, "@AGENTS.md\n\n" + VALID)
    assert run(capsys, "check")[0] == 0


def test_an_old_import_may_not_disappear(repo, capsys):
    assert (
        "ERROR: CLAUDE.md: import-lost"
        in checked(repo, capsys, VALID, old="@docs/guide.md\n" + VALID)[1]
    )


# ---- rule files ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "rule"),
    [
        ("billing.md", RULE.replace("src/billing/**", "src/none/**"), "rule-path"),
        ("billing.md", RULE.replace("src/billing/**", "src/{a,b}/**"), "rule-path"),
        ("billing.md", RULE.replace("src/billing/**", "*.py"), "rule-path"),
        ("billing.md", RULE.replace("src/billing/**", "../x/**"), "rule-path"),
        ("billing.md", RULE.replace('"', ""), "rule-head"),
        ("billing.md", "- no frontmatter\n", "rule-head"),
        ("billing.md", RULE.split("- Do")[0], "empty"),
        ("Billing.md", RULE, "rule-name"),
        ("whygraph-x.md", RULE, "rule-name"),
        ("billing.md", RULE + "- x\n" * 80, "size"),
    ],
)
def test_each_rule_file_error(repo, capsys, name, text, rule):
    code, out = checked(repo, capsys, VALID, {name: text})
    assert code == 1 and f"ERROR: rules/{name}: {rule}" in out


def test_an_existing_or_ignored_rule_file_is_refused(repo, capsys):
    (repo / ".claude" / "rules").mkdir(parents=True)
    (repo / ".claude" / "rules" / "billing.md").write_text("mine\n")
    assert "rule-exists" in checked(repo, capsys, VALID, {"billing.md": RULE})[1]
    (repo / ".gitignore").write_text(".claude/\n")
    draft(repo, VALID, {"other.md": RULE})
    assert "rule-ignored" in run(capsys, "check")[1]


def test_more_than_five_rule_files_is_an_error(repo, capsys):
    assert (
        "rule-count"
        in checked(repo, capsys, VALID, {f"r{n}.md": RULE for n in range(6)})[1]
    )


def test_a_wide_rule_is_a_warning(repo, capsys):
    assert (
        "wide-rule"
        in checked(
            repo, capsys, VALID, {"all.md": RULE.replace("src/billing/**", "**/*")}
        )[1]
    )


# ---- start ----------------------------------------------------------------------


def test_start_lists_what_loads(repo, capsys):
    rules = repo / ".claude" / "rules"
    rules.mkdir(parents=True)
    (rules / "always.md").write_text("always\n")
    (rules / "scoped.md").write_text(RULE)
    (repo / ".claude" / "CLAUDE.md").write_text(
        "<!-- BEGIN whygraph -->\nblock\n<!-- END whygraph -->\nmine\n"
    )
    (repo / "CLAUDE.local.md").write_text("private words\n")
    (repo / "web" / "CLAUDE.md").write_text("web\n")
    old_file(repo, VALID + BLOCK)
    git(repo, "add", "web/CLAUDE.md")
    code, out = run(capsys, "start")
    assert code == 0
    assert (
        "PATH RULE: .claude/rules/scoped.md" in out
        and "FILE: .claude/rules/always.md" in out
    )
    assert (
        "outside the WhyGraph block" in out
        and "BLOCK: 'codegraph'" in out
        and "NESTED: web/CLAUDE.md" in out
    )
    assert "private words" not in out and "STATE: git holds" in out


@pytest.mark.parametrize("hide", ["edit", "skip-worktree", "exclude"])
def test_start_sees_content_that_git_does_not_hold(repo, capsys, hide):
    if hide == "exclude":
        (repo / ".git" / "info" / "exclude").write_text("CLAUDE.md\n")
        (repo / "CLAUDE.md").write_text(VALID)
    else:
        old_file(repo, VALID)
        if hide == "skip-worktree":
            git(repo, "update-index", "--skip-worktree", "CLAUDE.md")
        (repo / "CLAUDE.md").write_text(VALID + "- mine\n")
    assert "STATE: git does not hold" in run(capsys, "start")[1]


@pytest.mark.parametrize(
    "case",
    [
        "root-link",
        "work-link",
        "claude-link",
        "tracked-work",
        "letter-case",
        "binary",
        "no-git",
    ],
)
def test_start_stops(repo, capsys, tmp_path, monkeypatch, case):
    if case == "root-link":
        (repo / "CLAUDE.md").symlink_to("docs/guide.md")
    elif case == "work-link":
        (repo / ".whygraph").mkdir()
        (repo / ".whygraph" / "claude-md").symlink_to("../docs")
    elif case == "claude-link":
        (repo / ".claude").symlink_to("docs")
    elif case == "tracked-work":
        (repo / tool.WORK).mkdir(parents=True)
        (repo / tool.WORK / "x").write_text("x")
        git(repo, "add", "-f", tool.WORK)
    elif case == "letter-case":
        (repo / "claude.md").write_text("x\n")
    elif case == "binary":
        (repo / "CLAUDE.md").write_bytes(b"\xff\xfe\x00")
    else:
        (tmp_path / "plain").mkdir()
        monkeypatch.chdir(tmp_path / "plain")
    code, out = run(capsys, "start")
    assert code == 1 and out.startswith("STOP: ")
    assert (repo / "docs" / "guide.md").read_text() == "x\n"


def test_start_removes_an_earlier_draft_and_ignores_its_folder(repo, capsys):
    run(capsys, "start")
    draft(repo, "stale\n")
    assert run(capsys, "start")[0] == 0
    assert not (repo / tool.WORK / "draft" / "CLAUDE.md").exists()
    assert git(repo, "status", "--porcelain") == ""


# ---- apply --------------------------------------------------------------------------


def test_apply_writes_the_approved_bytes_and_a_backup(repo, capsys):
    old = VALID + BLOCK + "- Do not retry the importer.\n"
    out = checked(repo, capsys, VALID + BLOCK, {"billing.md": RULE}, old=old)[1]
    code, done = run(capsys, "apply", digest(out))
    assert code == 0 and (repo / "CLAUDE.md").read_text() == VALID + BLOCK
    assert (repo / ".claude" / "rules" / "billing.md").read_text() == RULE
    assert [p.read_text() for p in (repo / tool.WORK / "backup").iterdir()] == [old]
    assert done.index("WROTE: .claude/rules/billing.md") < done.index(
        "WROTE: CLAUDE.md"
    )
    assert not (repo / tool.WORK / "draft").exists()


@pytest.mark.parametrize(
    "case", ["wrong-digest", "draft-changed", "target-changed", "error"]
)
def test_apply_refuses_and_writes_nothing(repo, capsys, case):
    key = digest(
        checked(repo, capsys, VALID + "- new\n", {"billing.md": RULE}, old=VALID)[1]
    )
    if case == "wrong-digest":
        key = "0" * 12
    elif case == "draft-changed":
        draft(repo, VALID + "- other\n")
    elif case == "target-changed":
        (repo / "CLAUDE.md").write_text(VALID + "- mine\n")
    else:
        draft(repo, VALID + "- ghp_" + "B" * 30 + "\n")
    before = (repo / "CLAUDE.md").read_bytes()
    code, out = run(capsys, "apply", key)
    assert code == 1 and "STOP: " in out and (repo / "CLAUDE.md").read_bytes() == before
    assert not (repo / ".claude").exists()


def test_windows_line_ends_stay(repo, capsys):
    old = (VALID + BLOCK).replace("\n", "\r\n")
    code, out = checked(repo, capsys, VALID + BLOCK + "- new\n", old=old)
    assert code == 0 and run(capsys, "apply", digest(out))[0] == 0
    raw = (repo / "CLAUDE.md").read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n")


def test_it_runs_from_a_subfolder(repo, capsys, monkeypatch):
    monkeypatch.chdir(repo / "src")
    assert checked(repo, capsys, VALID)[0] == 0


# ---- the script itself ----------------------------------------------------------------


@pytest.mark.parametrize("args", [[], ["apply"], ["check", "x"], ["nope"]])
def test_wrong_usage(args):
    assert tool.main(args) == 2


def test_it_starts_git_only_and_imports_the_standard_library_only():
    tree = ast.parse(TOOL.read_text())
    found = {
        n.names[0].name.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import)
    }
    found |= {
        n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
    }
    assert found <= {
        "__future__",
        "hashlib",
        "os",
        "re",
        "shutil",
        "subprocess",
        "sys",
        "tempfile",
        "dataclasses",
        "datetime",
        "pathlib",
    }
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Name)
        and n.value.id == "subprocess"
    ]
    assert {c.attr for c in calls} == {"run", "CompletedProcess"}


# ---- lost rules -----------------------------------------------------------------

OLD_RULES = (
    VALID
    + "- Never run `make reset` - it drops the data. Use `make safe`.\n- The API must stay stable.\n<!-- never in a comment -->\n```\nnever in a fence\n```\n"
)


def test_old_rules_are_sentences_with_a_rule_word():
    found = [text for _, text in tool.old_rules(OLD_RULES)]
    assert found == [
        "- Do not change `src/app.py` by hand - the build writes it.",
        "- Never run `make reset` - it drops the data.",
        "- The API must stay stable.",
    ]


def test_start_lists_the_old_rules(repo, capsys):
    old_file(repo, OLD_RULES)
    code, out = run(capsys, "start")
    assert code == 0 and "RULES: 3 rules" in out
    listed = (repo / tool.WORK / "old" / "rules.md").read_text()
    assert listed.startswith("R1 (line 9): - Do not change")


def test_a_rule_that_the_ledger_does_not_name_is_an_error(repo, capsys):
    code, out = checked(
        repo, capsys, VALID, old=OLD_RULES, ledger="## Kept\n- R1\n- R3\n"
    )
    assert code == 1 and "ERROR: CLAUDE.md: lost-rule: R2 (line 10)" in out
    assert "R1 (" not in out.split("lost-rule")[1]


def test_a_missing_ledger_loses_every_rule(repo, capsys):
    out = checked(repo, capsys, VALID, old=OLD_RULES, ledger="")[1]
    assert out.count("lost-rule:") == 3


def test_dropped_rules_are_printed(repo, capsys):
    ledger = "## Kept\n- R1, R2\n\n## Dropped\n- R3 - a test checks it\n\n## Suggested\n- R9 is not an old rule\n"
    code, out = checked(repo, capsys, VALID, old=OLD_RULES, ledger=ledger)
    assert (
        code == 0 and "DROPPED-RULE: R3 (line 11): - The API must stay stable." in out
    )
    assert out.count("DROPPED-RULE") == 1


def test_a_new_file_needs_no_ledger(repo, capsys):
    assert checked(repo, capsys, VALID)[0] == 0


def test_every_always_and_keep_are_rule_words():
    text = "# X\n\n- Every handler is a sync `def`.\n- Always run `make a`.\n- Keep both invariants.\n"
    assert len(tool.old_rules(text)) == 3


def test_a_kept_rule_without_its_code_terms_is_a_warning(repo, capsys):
    old = VALID + "- `/api/v1` reads the `Authorization` header and never a cookie.\n"
    ledger = "## Kept\n- R1\n- R2\n"
    code, out = checked(repo, capsys, VALID, old=old, ledger=ledger)
    assert code == 0 and "WARNING: CLAUDE.md: kept-rule: R2 (line 10)" in out
    draft(repo, VALID + "- `/api/v1` takes only a bearer token.\n")
    assert "kept-rule" not in run(capsys, "check")[1]
