"""Tests for the agent endpoint's tool layer (plan 77, section 5.3).

The main promise is the no-spend one (``test_no_spend_*``): under
:func:`endpoint_context` no tool reaches a provider, an embedding client or
the sync seam, even when the project chose semantic search.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from whygraph import core
from whygraph.chat import endpoint
from whygraph.chat import tools as chat_tools
from whygraph.chat.endpoint import (
    ENDPOINT_INSTRUCTIONS,
    ENDPOINT_TOOLS,
    FILE_TOOLS,
    INTERNAL_ERROR_TEXT,
    MAX_ENDPOINT_RESULT_CHARS,
    endpoint_context,
    endpoint_specs,
    run_endpoint_tool,
)
from whygraph.chat.tools import RESULT_CUT_KEY, TOOL_SPECS, ToolRegistry
from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, use_project
from whygraph.db import engine as db_engine
from whygraph.db import ensure_initialized, get_session
from whygraph.db.models import Commit
from whygraph.mcp import search

NOT_SERVED = (
    "read_file",
    "list_dir",
    "render_chart",
    "propose_note",
    "suggest_preference",
)


# ---------------------------------------------------------------------------
# Specs (#7, #8)
# ---------------------------------------------------------------------------


def test_specs_have_the_twenty_names_and_the_file_tools_add_two() -> None:
    plain = [s.name for s in endpoint_specs(files=False)]
    with_files = [s.name for s in endpoint_specs(files=True)]
    assert plain == list(ENDPOINT_TOOLS) and len(plain) == 20
    assert with_files == list(ENDPOINT_TOOLS + FILE_TOOLS) and len(with_files) == 22
    assert "find_discussions" in plain
    for names in (plain, with_files):
        assert "propose_note" not in names and "render_chart" not in names


@pytest.mark.parametrize("files", [False, True])
def test_no_description_names_a_tool_that_is_not_served(files: bool) -> None:
    specs = endpoint_specs(files=files)
    served = {s.name for s in specs}
    for spec in specs:
        for name in NOT_SERVED:
            if name not in served:
                assert name not in spec.description, (spec.name, name)
    rationale = next(s for s in specs if s.name == "get_rationale")
    assert "GENERATES" not in rationale.description


def test_parameters_are_the_chat_parameters() -> None:
    by_name = {s.name: s for s in TOOL_SPECS}
    for spec in endpoint_specs(files=True):
        assert spec.parameters == by_name[spec.name].parameters


def test_the_instructions_fit_the_cap() -> None:
    assert len(ENDPOINT_INSTRUCTIONS) <= 1300
    assert "[truncated]" not in ENDPOINT_INSTRUCTIONS
    assert "find_discussions" in ENDPOINT_INSTRUCTIONS
    assert RESULT_CUT_KEY in ENDPOINT_INSTRUCTIONS


def test_each_override_fragment_is_present_in_the_chat_text() -> None:
    by_name = {s.name: s.description for s in TOOL_SPECS}
    assert endpoint._MILESTONES_OLD in by_name["get_milestones"]
    assert endpoint._OUTLINE_OLD_1 in by_name["get_area_outline"]
    assert endpoint._OUTLINE_OLD_2 in by_name["get_area_outline"]
    with pytest.raises(AssertionError):
        endpoint._replaced("some other text", "missing", "x")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_NODES = [
    {
        "id": "n_file",
        "kind": "file",
        "name": "sample.py",
        "qualified_name": "sample.py",
        "file_path": "sample.py",
        "language": "python",
        "start_line": 1,
        "end_line": 3,
        "docstring": None,
        "signature": None,
    },
    {
        "id": "n_fn",
        "kind": "function",
        "name": "run_turn",
        "qualified_name": "sample.run_turn",
        "file_path": "sample.py",
        "language": "python",
        "start_line": 1,
        "end_line": 3,
        "docstring": "runs a turn",
        "signature": "def run_turn()",
    },
]


@pytest.fixture
def semantic_world(temp_git_repo: Path, tmp_path: Path, codegraph_db_factory):
    """A real git repo, a CodeGraph index, and a project in semantic mode.

    Yields the unmodified :class:`ProjectContext` and a list that records
    every request for an embedding sync.
    """
    cg_path = codegraph_db_factory(nodes=_NODES, edges=[("n_file", "n_fn", "contains")])
    config = Config.from_dict(
        {
            "whygraph_db": str(tmp_path / "wg.db"),
            "codegraph_db": str(cg_path),
            "search": {"mode": "semantic", "provider": "openai"},
        },
        temp_git_repo,
    )
    asked: list[str] = []
    ctx = ProjectContext(
        slug="demo",
        root=temp_git_repo,
        config=config,
        request_embed_sync=lambda: asked.append("sync"),
    )
    db_engine._reset_engine()
    with use_project(ctx):
        ensure_initialized()
        shas = subprocess.run(
            ["git", "log", "--format=%H"],
            cwd=temp_git_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
        with get_session() as session:
            for number, sha in enumerate(shas):
                when = f"2026-07-{number + 1:02d}T00:00:00+00:00"
                session.add(
                    Commit(
                        sha=sha,
                        parent_shas="",
                        author_name="dev",
                        author_email="dev@example.com",
                        authored_at=when,
                        committed_at=when,
                        subject="session reload fix",
                        body="",
                        files_changed=1,
                        insertions=1,
                        deletions=0,
                        scanned_at="2026-07-30T00:00:00+00:00",
                        llm_description=None,
                        on_default_branch=1,
                    )
                )
            session.commit()
    try:
        yield ctx, asked
    finally:
        db_engine._reset_engine()
        core._reset_config()


def _call(name: str, arguments: dict, *, files: bool = False) -> tuple[dict, str]:
    text, outcome = run_endpoint_tool(name, arguments, files=files)
    return json.loads(text), outcome


# ---------------------------------------------------------------------------
# No spend (#12) - the plan's main promise
# ---------------------------------------------------------------------------


def _run_the_four_tools(monkeypatch: pytest.MonkeyPatch, asked: list[str]):
    spent: list[str] = []

    def spy(label: str):  # noqa: ANN202
        def _raise(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
            spent.append(label)
            raise AssertionError(f"{label} was called")

        return _raise

    import whygraph.analyze as analyze

    monkeypatch.setattr(analyze.LlmDescriptor, "from_config", spy("llm-descriptor"))
    monkeypatch.setattr(search, "make_embedding_client", spy("embedding-client"))

    found, _ = _call("find_changes", {"query": "session reload"})
    card, _ = _call("get_rationale", {"qualified_name": "sample.run_turn"})
    evidence, evidence_outcome = _call(
        "get_evidence", {"qualified_name": "sample.run_turn"}
    )
    history, history_outcome = _call("get_area_history", {"path": "sample.py"})
    return spent, found, card, (evidence, evidence_outcome), (history, history_outcome)


def test_no_spend_under_the_endpoint_context(
    semantic_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, asked = semantic_world
    with use_project(endpoint_context(ctx)):
        spent, found, card, evidence, history = _run_the_four_tools(monkeypatch, asked)
    assert spent == [] and asked == []
    assert found["commits"] and found.get("search", {"mode": "keyword"}) == {
        "mode": "keyword"
    }
    assert card["status"] == "not_generated"
    assert card["note"] == "no rationale card exists for this symbol yet"
    assert evidence[1] == "ok" and "error" not in evidence[0]
    assert history[1] == "ok" and "error" not in history[0]


def test_the_unmodified_context_would_spend(
    semantic_world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard of the test above: without the context, semantic mode spends."""
    ctx, asked = semantic_world
    with use_project(ctx):
        spent, *_ = _run_the_four_tools(monkeypatch, asked)
    assert spent or asked


def test_endpoint_context_is_a_copy_that_cannot_spend(semantic_world) -> None:
    ctx, _ = semantic_world
    bound = endpoint_context(ctx)
    assert bound is not ctx
    assert (bound.config.search.mode, bound.llm_allowed, bound.llm_block) == (
        "keyword",
        False,
        "role",
    )
    assert bound.request_embed_sync is None
    assert ctx.config.search.mode == "semantic" and ctx.llm_allowed
    assert ctx.request_embed_sync is not None


# ---------------------------------------------------------------------------
# Dispatch rules (#9, #10, #11, #13)
# ---------------------------------------------------------------------------


@pytest.fixture
def no_handler(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def dispatch_outcome(self, name, arguments):  # noqa: ANN001, ANN202
        calls.append(name)
        return json.dumps({"ok": True}), "ok"

    monkeypatch.setattr(ToolRegistry, "dispatch_outcome", dispatch_outcome)
    return calls


def test_a_tool_outside_the_served_set_is_refused_without_a_handler_call(
    no_handler: list[str],
) -> None:
    result, outcome = _call("propose_note", {"body": "x"})
    assert outcome == "error" and result == {"error": "unknown tool 'propose_note'"}
    result, outcome = _call("read_file", {"path": "a.py"}, files=False)
    assert outcome == "error" and "unknown tool" in result["error"]
    _, outcome = _call("read_file", {"path": "a.py"}, files=True)
    assert outcome == "ok"
    assert no_handler == ["read_file"]


def test_none_arguments_are_dropped_and_bad_types_are_refused(
    no_handler: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []

    def dispatch_outcome(self, name, arguments):  # noqa: ANN001, ANN202
        seen.append(arguments)
        return json.dumps({"ok": True}), "ok"

    monkeypatch.setattr(ToolRegistry, "dispatch_outcome", dispatch_outcome)
    _, outcome = _call("search_symbols", {"query": "x", "limit": None})
    assert outcome == "ok" and seen == [{"query": "x"}]
    result, outcome = _call("get_pr", {"number": "x"})
    assert outcome == "error" and "invalid arguments for get_pr" in result["error"]
    assert len(seen) == 1


def test_charts_off_mints_no_chart_ref() -> None:
    rows = {"columns": ["a", "b"], "rows": [[i, i] for i in range(10)]}
    assert "chart_ref" in ToolRegistry(max_rationale_generations=0)._mint_chart_ref(
        dict(rows)
    )
    off = ToolRegistry(max_rationale_generations=0, charts=False)
    result = off._mint_chart_ref(dict(rows))
    assert "chart_ref" not in result and "chartable" not in result


def test_budget_zero_has_its_own_note(semantic_world) -> None:
    ctx, _ = semantic_world
    with use_project(ctx):
        result = json.loads(
            ToolRegistry(max_rationale_generations=0).dispatch(
                "get_rationale", {"qualified_name": "sample.run_turn"}
            )
        )
        assert result["note"] == "no rationale card exists for this symbol yet"


def test_an_internal_outcome_hides_the_exception_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(**_kwargs):  # noqa: ANN003, ANN202
        raise RuntimeError("secret path /srv/x")

    monkeypatch.setattr(chat_tools, "_get_commit", boom)
    text, outcome = run_endpoint_tool("get_commit", {"sha": "abc"}, files=False)
    assert outcome == "internal"
    assert json.loads(text) == {"error": INTERNAL_ERROR_TEXT}
    assert "secret" not in text
    # The server log names the tool, the exception type and the stack frames,
    # never the exception's text: it can quote a caller's argument.
    assert "get_commit failed unexpectedly (RuntimeError)" in caplog.text
    assert "in boom" in caplog.text
    assert "secret path" not in caplog.text


def test_a_long_result_is_cut_at_the_endpoint_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_tools, "_get_commit", lambda sha: {"text": "x" * 20_000})
    text, outcome = run_endpoint_tool("get_commit", {"sha": "abc"}, files=False)
    assert outcome == "ok"
    assert len(text) <= MAX_ENDPOINT_RESULT_CHARS
    result = json.loads(text)
    assert result[RESULT_CUT_KEY]["of_chars"] == 20_000
    assert result["text"] == "x" * result[RESULT_CUT_KEY]["kept_chars"]


def test_the_endpoint_cuts_once_so_the_counts_are_the_true_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A result over Chat's cap too: one cut, not 30,000 and then 12,000."""
    rows = [{"n": i, "text": "y" * 100} for i in range(400)]
    assert len(json.dumps({"rows": rows})) > chat_tools.MAX_RESULT_CHARS
    monkeypatch.setattr(chat_tools, "_get_commit", lambda sha: {"rows": rows})
    text, _ = run_endpoint_tool("get_commit", {"sha": "abc"}, files=False)
    assert len(text) <= MAX_ENDPOINT_RESULT_CHARS
    result = json.loads(text)
    cut = result[RESULT_CUT_KEY]
    assert (cut["path"], cut["of"]) == ("rows", 400)
    assert result["rows"] == rows[: cut["kept"]]


def test_server_paths_are_hidden_in_a_cut_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replacement runs on the whole result, before the one cut."""
    root = tmp_path / "repo"
    root.mkdir()
    config = Config.from_dict({"whygraph_db": str(tmp_path / "wg.db")}, root)
    ctx = endpoint_context(ProjectContext(slug="demo", root=root, config=config))
    lines = [f"{root}/src/file_{i}.py" for i in range(2_000)]
    monkeypatch.setattr(chat_tools, "_get_commit", lambda sha: {"lines": lines})
    with use_project(ctx):
        text, _ = run_endpoint_tool("get_commit", {"sha": "abc"}, files=False)
    assert len(text) <= MAX_ENDPOINT_RESULT_CHARS
    assert str(tmp_path) not in text
    result = json.loads(text)
    assert result["lines"][0] == "<repo>/src/file_0.py"
    assert result[RESULT_CUT_KEY]["of"] == 2_000


def test_an_error_text_never_carries_a_server_path(tmp_path: Path) -> None:
    """A missing index names its absolute path in Chat; not for an outside caller."""
    root = tmp_path / "repo"
    root.mkdir()
    data = tmp_path / "data" / "projects" / "acme" / "demo"
    data.mkdir(parents=True)
    config = Config.from_dict({"whygraph_db": str(data / "wg.db")}, root)
    ctx = endpoint_context(ProjectContext(slug="demo", root=root, config=config))
    db_engine._reset_engine()
    with use_project(ctx):
        for name, arguments in (
            ("search_symbols", {"query": "x"}),
            ("get_symbol", {"qualified_name": "a.b"}),
            ("get_evidence", {"qualified_name": "a.b"}),
        ):
            text, outcome = run_endpoint_tool(name, arguments, files=True)
            assert outcome == "error", (name, text)
            assert str(tmp_path) not in text, (name, text)
            assert os.path.realpath(tmp_path) not in text, (name, text)
        text, _ = run_endpoint_tool("search_symbols", {"query": "x"}, files=True)
        assert "<repo>/.codegraph/codegraph.db" in text
    db_engine._reset_engine()


def test_find_discussions_is_validated_by_its_schema() -> None:
    """The endpoint validates before the handler: a bad enum never runs."""
    text, outcome = run_endpoint_tool(
        "find_discussions", {"query": "cache", "kind": "commit"}, files=False
    )
    assert outcome == "error"
    assert "invalid arguments for find_discussions" in json.loads(text)["error"]


def test_an_invalid_arguments_answer_is_cut_too() -> None:
    text, outcome = run_endpoint_tool("get_pr", {"number": "9" * 50_000}, files=False)
    assert outcome == "error"
    assert text.startswith('{"error": "invalid arguments for get_pr:')
    assert len(text) <= MAX_ENDPOINT_RESULT_CHARS
    assert json.loads(text)[RESULT_CUT_KEY]["path"] == "error"


# ---------------------------------------------------------------------------
# find_notes(ids=...) (plan 87)
# ---------------------------------------------------------------------------

from test_mcp_notes import (  # noqa: E402
    PROJECT,
    _confirmed,
    _insert,
    _propose,
    project as notes_project,  # noqa: F401 -- a fixture
)


def test_note_ids_return_confirmed_notes_only(notes_project) -> None:  # noqa: F811
    good = _confirmed(PROJECT, "Kept.")
    hidden = [
        _propose("Pending.")["id"],
        _insert(kind="instruction", status="confirmed", confirmed_by="u2"),
        _insert(status="retired"),
    ]
    result, outcome = _call("find_notes", {"ids": [*hidden, good]})
    assert outcome == "ok" and [n["id"] for n in result["notes"]] == [good]
    result, _ = _call("find_notes", {"ids": hidden})
    assert result["notes"] == []
