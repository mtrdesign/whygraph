"""Release listing in the GitHub service (plan 85, step 7)."""

from __future__ import annotations

import re
import subprocess

import pytest
from test_services_github_pagination import CmdShell, _Flaky, _gateway

from whygraph.core import ShellError
from whygraph.services.github import GitHubError
from whygraph.services.github.client import GitHubClient
from whygraph.services.github.releases import Release, Releases


def _node(tag: str, **kw) -> dict:
    node = {
        "tagName": tag,
        "name": f"Release {tag}",
        "description": "notes",
        "publishedAt": "2026-10-01T00:00:00Z",
        "isDraft": False,
        "isPrerelease": False,
        "url": f"https://example.test/releases/{tag}",
        "author": {"login": "ann"},
    }
    node.update(kw)
    return node


def _answer(*nodes: dict, more: bool = False) -> dict:
    return {
        "repository": {
            "releases": {
                "pageInfo": {"hasNextPage": more, "endCursor": "c1"},
                "nodes": list(nodes),
            }
        }
    }


def _first(query: str) -> int:
    return int(re.search(r"releases\(\s*first: (\d+)", query).group(1))


def test_one_request_newest_first_and_no_further_page() -> None:
    shell = CmdShell([_answer(_node("v2"), _node("v1"), more=True)])
    got = list(Releases("o", "r", shell=shell))
    assert [r.tag_name for r in got] == ["v2", "v1"]
    assert len(shell.cmds) == 1
    assert _first(shell.query(0)) == 100
    assert "orderBy: {field: CREATED_AT, direction: DESC}" in shell.query(0)
    assert shell.args(0) == {"owner": "o", "name": "r"}


def test_fields_are_parsed() -> None:
    node = _node("v1", name="", description="", isPrerelease=True, author=None)
    got = list(Releases("o", "r", shell=CmdShell([_answer(node)])))
    assert got == [
        Release(
            tag_name="v1",
            name=None,
            body=None,
            published_at="2026-10-01T00:00:00Z",
            prerelease=True,
            author=None,
            html_url="https://example.test/releases/v1",
        )
    ]


def test_drafts_are_dropped() -> None:
    nodes = (_node("v2", isDraft=True, publishedAt=None), _node("v1"))
    got = list(Releases("o", "r", shell=CmdShell([_answer(*nodes)])))
    assert [r.tag_name for r in got] == ["v1"]


def test_a_gateway_timeout_halves_the_page_down_to_25() -> None:
    shell = _Flaky([_gateway(), _gateway(504), _answer(_node("v1"))])
    assert [r.tag_name for r in Releases("o", "r", shell=shell)] == ["v1"]
    assert [_first(shell.query(i)) for i in range(3)] == [100, 50, 25]


@pytest.mark.parametrize(
    "answers",
    [
        [_gateway(), _gateway(), _gateway()],
        [ShellError(["gh"], 1, "", "gh: Bad credentials (HTTP 401)")],
        [subprocess.TimeoutExpired(["gh"], 30)],
        [{"repository": None}],
        [{"repository": {"releases": {"nodes": [{"name": "no tag"}]}}}],
    ],
)
def test_a_failure_is_a_github_error(answers: list) -> None:
    shell = _Flaky(list(answers))
    with pytest.raises(GitHubError):
        list(Releases("o", "r", shell=shell))
    assert len(shell.cmds) == len(answers)


def test_client_exposes_releases() -> None:
    assert isinstance(GitHubClient("o", "r").releases, Releases)
