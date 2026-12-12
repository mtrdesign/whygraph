"""The ``whygraph_search_history`` MCP tool (plan 76).

The search itself is plan 75's and is tested in ``tests/test_mcp_search.py``;
these tests cover what the tool adds: the checked query, the smaller result
and its keys, and the error shape.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import whygraph.core as core
import whygraph.db.engine as db_engine
from whygraph.core.config import Config
from whygraph.mcp.errors import WhyGraphError, log_tool_errors
from whygraph.mcp.history_search import (
    SEARCH_PAYLOAD_BUDGET,
    checked_query,
    search_history_payload,
    shape_result,
    whygraph_search_history,
)

ROW_KEYS = {
    "sha",
    "match",
    "subject",
    "llm_description",
    "body",
    "authored_at",
    "linked_prs",
    "matched_paths",
}


@pytest.fixture
def search_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An empty project database at head, bound as the current config."""
    from alembic import command

    from whygraph.db.bootstrap import alembic_config

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setattr(core, "_config", Config(whygraph_db=root / "wg.db"))
    db_engine._reset_engine()
    try:
        command.upgrade(alembic_config(), "head")
        yield root
    finally:
        db_engine._reset_engine()
        core._reset_config()


def _add(rows: list[dict]) -> None:
    """Insert default-branch commits; a row is ``sha`` plus optional fields."""
    from whygraph.db import get_session
    from whygraph.db.models import Commit, CommitFileChange

    with get_session() as session:
        for number, row in enumerate(rows):
            when = f"2026-07-{(number % 27) + 1:02d}T00:00:00+00:00"
            session.add(
                Commit(
                    sha=row["sha"],
                    parent_shas="",
                    author_name="dev",
                    author_email="dev@example.com",
                    authored_at=when,
                    committed_at=when,
                    subject=row.get("subject", "a change"),
                    body=row.get("body", ""),
                    files_changed=1,
                    insertions=1,
                    deletions=0,
                    scanned_at="2026-07-30T00:00:00+00:00",
                    llm_description=row.get("description"),
                    on_default_branch=1,
                )
            )
            for path in row.get("paths", ()):
                session.add(
                    CommitFileChange(
                        commit_sha=row["sha"],
                        path=path,
                        change_type="M",
                        lines_added=1,
                        lines_deleted=0,
                    )
                )
        session.commit()


def _attempts() -> None:
    _add(
        [
            {
                "sha": "a" * 40,
                "subject": "feat(client): cache the responses",
                "paths": ["src/client.py"],
            },
            {
                "sha": "b" * 40,
                "subject": "revert(client): remove the response cache",
                "body": "A cached response must expire after 60 seconds.",
                "paths": ["src/client.py"],
            },
            {
                "sha": "c" * 40,
                "subject": "docs: describe the helpers",
                "description": "Adds a README section.",
                "paths": ["README.md"],
            },
        ]
    )


def test_a_query_returns_ranked_rows_with_the_body(search_db) -> None:
    _attempts()
    result = search_history_payload("response cache", None, 8)
    rows = {c["sha"]: c for c in result["commits"]}
    assert set(rows) == {"a" * 40, "b" * 40}
    assert {c["match"] for c in result["commits"]} == {"all"}
    removed = rows["b" * 40]
    assert removed["body"] == "A cached response must expire after 60 seconds."
    assert "llm_description" not in removed  # never described
    assert "body" not in rows["a" * 40]  # an empty body adds no key
    assert set(removed) <= ROW_KEYS
    assert not {"author_name", "files_changed", "insertions"} & set(removed)
    assert result["ranking"] == "relevance"
    assert result["search"] == {"mode": "keyword"}
    assert result["count"] == 2
    assert "path" not in result


def test_a_path_limits_the_search_and_is_echoed(search_db) -> None:
    _attempts()
    result = search_history_payload("helpers", "./README.md/", 8)
    assert result["path"] == "README.md"
    assert [c["sha"] for c in result["commits"]] == ["c" * 40]
    assert result["commits"][0]["matched_paths"] == ["README.md"]
    directory = search_history_payload("cache", "src", 8)
    assert len(directory["commits"]) == 2


def test_the_rows_stay_inside_the_budget(search_db) -> None:
    _add(
        [
            {
                "sha": f"{n:040d}",
                "subject": f"vanish fix {n}",
                "body": "why " * 300,
                "description": "Sessions vanish. " + "detail " * 400,
            }
            for n in range(20)
        ]
    )
    result = search_history_payload("vanish", None, 20)
    assert len(json.dumps(result["commits"])) <= SEARCH_PAYLOAD_BUDGET
    assert result["count"] + result["omitted"] == 20
    assert 0 < len(result["withheld"]) <= result["omitted"]
    assert "`git show <sha>`" in result["note"] and "get_commit" not in result["note"]
    assert all(len(c["llm_description"]) <= 603 for c in result["commits"])
    assert all(len(c["body"]) <= 403 for c in result["commits"])


@pytest.mark.parametrize("query", ["", "   ", '""', '"   "'])
@pytest.mark.parametrize("path", [None, "src"])
def test_a_query_without_a_search_word_is_refused(
    search_db, query: str, path: str | None
) -> None:
    with pytest.raises(WhyGraphError) as caught:
        search_history_payload(query, path, 8)
    assert "area" not in str(caught.value)
    assert str(caught.value) in ("query is required", "query holds no search words")


def test_a_token_in_the_query_is_refused_with_the_search_wording() -> None:
    token = "ghp_" + "a" * 36
    with pytest.raises(WhyGraphError) as caught:
        checked_query(f"why was {token} removed")
    assert caught.value.code is None
    assert "search query" in str(caught.value)
    assert token not in str(caught.value)


def test_the_error_shape_carries_the_prefix_and_no_code(search_db) -> None:
    tool = log_tool_errors(whygraph_search_history)
    with pytest.raises(ToolError) as caught:
        tool("   ")
    assert str(caught.value) == "[WhyGraph] query is required"


def test_an_unscanned_project_gives_the_unscanned_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setattr(core, "_config", Config(whygraph_db=root / "wg.db"))
    db_engine._reset_engine()
    try:
        with pytest.raises(WhyGraphError, match="scan"):
            search_history_payload("cache", None, 8)
    finally:
        db_engine._reset_engine()
        core._reset_config()


def test_the_query_is_in_no_log_record(search_db, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _attempts()
    whygraph_search_history("response cache secretword")
    assert "secretword" not in caplog.text


def test_shape_result_keeps_known_keys_and_cuts_rows() -> None:
    raw = {
        "query": "q",
        "count": 30,
        "commits": [{"sha": str(n), "extra": "x", "body": None} for n in range(30)],
        "withheld": [{"sha": "w", "subject": "s", "match": "some", "x": 1}],
        "surprise": {"a": 1},
        "path": None,
    }
    shaped = shape_result(raw, 8)
    assert set(shaped) == {"query", "count", "commits", "withheld"}
    assert shaped["count"] == 8 and len(shaped["commits"]) == 8
    assert shaped["commits"][0] == {"sha": "0"}
    assert shaped["withheld"] == [{"sha": "w", "subject": "s", "match": "some"}]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        {"count": 0, "commits": []},
        {"query": "q", "commits": []},
        {"query": "q", "count": "1", "commits": []},
        {"query": "q", "count": 0, "commits": {}},
        {"query": "q", "count": 1, "commits": ["sha"]},
    ],
)
def test_shape_result_refuses_a_reply_of_another_shape(raw) -> None:
    with pytest.raises(WhyGraphError, match="not the expected shape"):
        shape_result(raw, 8)


def test_the_result_validates_against_the_output_schema(search_db) -> None:
    import jsonschema

    from whygraph.mcp.server import mcp

    _attempts()
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    schema = tools["whygraph_search_history"].outputSchema
    for query, path in (("response cache", None), ("helpers", "README.md")):
        jsonschema.validate(search_history_payload(query, path, 8), schema)


def test_the_input_schema_carries_the_bounds() -> None:
    from whygraph.mcp.server import mcp

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    props = tools["whygraph_search_history"].inputSchema["properties"]
    assert (props["limit"]["minimum"], props["limit"]["maximum"]) == (1, 20)
    assert props["limit"]["default"] == 8
    assert props["query"]["maxLength"] == 500
    assert tools["whygraph_search_history"].inputSchema["required"] == ["query"]
