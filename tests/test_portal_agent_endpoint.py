"""The agent endpoint's dispatcher and MCP server, ``/mcp/<slug>/agent`` (plan 77 section 5.4).

A real production portal (``prod_portal``) on an org host, with org ``acme``
holding ``api`` (over a real two-commit repository crawled by ``GitCrawler``)
and ``web``, and org ``globex`` holding its own ``api``. The tests set the two
switches on the project row and call :func:`agent_tokens.issue` directly
(the Settings routes are a later step). Raw requests go through the
``TestClient``; the MCP SDK client reaches the same portal through an httpx
transport that hands each request to the ``TestClient`` on a thread.
"""

# ruff: noqa: F811 -- pytest fixtures (`env`, `production_env`) are imported

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import anyio.to_thread
import httpx
import mcp.types as types
import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from rich.progress import Progress
from sqlmodel import select

from test_portal_app import (  # noqa: F401 -- fixtures
    PROD_DOMAIN,
    at,
    claim_instance,
    env,
    manual_ctx,
    portal_client,
    prod_portal,
    production_env,
    seed_codegraph,
    signed_in,
)
from test_portal_hosts_isolation import _insert_project
from test_portal_v1 import make_dated_repo
from whygraph.core.config import ConfigError
from whygraph.core.context import current_actor, current_project, use_project
from whygraph.core.safe_paths import UnsafePathError
from whygraph.core.usage import current_usage_sink
from whygraph.chat.endpoint import ENDPOINT_TOOLS, FILE_TOOLS
from whygraph.portal import agent_endpoint, agent_tokens, deps, orgs
from whygraph.portal import db as portal_db
from whygraph.portal.agent_endpoint import (
    BUSY_TEXT,
    EndpointScope,
    build_agent_server,
    use_endpoint_scope,
)
from whygraph.portal.authz import ProjectRole
from whygraph.portal.context import ProjectNotFound
from whygraph.portal.models import (
    AgentCallDay,
    AgentToken,
    Organization,
    Project,
    UsageEvent,
    User,
)
from whygraph.portal.throttle import InFlight
from whygraph.scan.git_crawler import GitCrawler
from whygraph.services.git import Repository

ORG = "acme"
OTHER_ORG = "globex"
SLUG = "api"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
AUTH_CHALLENGE = 'Bearer error="invalid_token"'


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


@dataclass
class World:
    """A production portal, two orgs, three projects and one live agent token."""

    client: TestClient
    root: Path
    user_id: int
    project_id: int
    web_id: int
    other_id: int
    token: str = ""

    @property
    def state(self):  # noqa: ANN201
        return self.client.app.state.portal


def _set_project(project_id: int, **values: Any) -> None:
    with portal_db.get_session() as session:
        project = session.get(Project, project_id)
        for key, value in values.items():
            setattr(project, key, value)
        session.add(project)


def _issue(project_id: int, name: str = "engage") -> str:
    with portal_db.get_session() as session:
        project = session.get(Project, project_id)
        return agent_tokens.issue(session, project=project, name=name, created_by=None)


def _token_row(token_id: int | None = None) -> AgentToken:
    with portal_db.get_session() as session:
        query = select(AgentToken)
        if token_id is not None:
            query = query.where(AgentToken.id == token_id)
        rows = session.exec(query.order_by(AgentToken.id)).all()
        session.expunge_all()
        return rows[0]


@pytest.fixture
def world(production_env: Any, tmp_path: Path) -> Iterator[World]:
    """Ben owns ``acme`` (``api``, endpoint on; ``web``) and ``globex`` (``api``)."""
    root = make_dated_repo(tmp_path / "roots")
    with prod_portal() as client:
        claim_instance(client)
        client.cookies.clear()
        with portal_db.get_session() as session:
            user = User(display_name="Ben", github_id=6100, github_login="ben")
            session.add(user)
            session.flush()
            user_id = user.id
            org_id = orgs.create_org(session, slug=ORG, name="Acme").id
            other_org = orgs.create_org(session, slug=OTHER_ORG, name="Globex").id
            orgs.add_member(session, org_id=org_id, user_id=user_id, role="owner")
            orgs.add_member(session, org_id=other_org, user_id=user_id, role="owner")
        project_id = _insert_project(org_id, SLUG, "Api", root, user_id)
        web_root = make_dated_repo(tmp_path / "roots", "web")
        other_root = make_dated_repo(tmp_path / "globex")
        web_id = _insert_project(org_id, "web", "Web", web_root, user_id)
        other_id = _insert_project(other_org, SLUG, "Globex api", other_root, user_id)
        seed_codegraph(root)
        with use_project(manual_ctx(root, slug=SLUG, org=ORG)):
            GitCrawler(Progress(), repository=Repository(root)).run()
        for pid in (project_id, web_id, other_id):
            _set_project(pid, agent_endpoint=True)
        w = World(client, root, user_id, project_id, web_id, other_id)
        w.token = _issue(project_id)
        yield w


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def send(
    w: World,
    body: Any = LIST,
    *,
    token: str | None = None,
    org: str | None = ORG,
    slug: str = SLUG,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """One raw request to the agent endpoint with a bearer header and no cookie."""
    w.client.cookies.clear()
    raw = w.token if token is None else token
    sent = dict(MCP_HEADERS)
    if raw:
        sent["Authorization"] = f"Bearer {raw}"
    sent.update(headers or {})
    if body is not None and "content" not in kwargs:
        kwargs["json"] = body
    return w.client.request(
        method, f"{at(org)}/mcp/{slug}/agent", headers=sent, **kwargs
    )


def assert_invalid_token(response: httpx.Response) -> None:
    assert response.status_code == 401, response.text
    assert response.json() == {
        "error": "a valid agent token is required",
        "code": "invalid_token",
    }
    assert response.headers["www-authenticate"] == AUTH_CHALLENGE


def tool_names(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    return [tool["name"] for tool in response.json()["result"]["tools"]]


def call_body(name: str, arguments: dict | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


class _ToTestClient(httpx.AsyncBaseTransport):
    """Hands each request of an async httpx client to a ``TestClient`` on a thread."""

    def __init__(self, client: TestClient) -> None:
        self.client = client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in ("host", "content-length")
        }

        def _send() -> httpx.Response:
            return self.client.request(
                request.method, str(request.url), headers=headers, content=body
            )

        answer = await anyio.to_thread.run_sync(_send)
        return httpx.Response(
            answer.status_code,
            headers=[
                (key, value)
                for key, value in answer.headers.items()
                if key.lower() not in ("content-length", "content-encoding")
            ],
            content=answer.content,
        )


def sdk_session(w: World, work):  # noqa: ANN001, ANN201
    """Run ``work(session, init_result)`` with the MCP SDK client over the agent URL."""
    w.client.cookies.clear()

    async def _run():  # noqa: ANN202
        async with httpx.AsyncClient(
            transport=_ToTestClient(w.client),
            headers={"Authorization": f"Bearer {w.token}"},
            timeout=30,
        ) as http:
            async with streamable_http_client(
                f"{at(ORG)}/mcp/{SLUG}/agent", http_client=http
            ) as (read, write, _):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    return await work(session, init)

    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# The gate, row by row and in order (test #14)
# ---------------------------------------------------------------------------


def test_row_1_local_mode_answers_404(env: SimpleNamespace) -> None:
    with portal_client() as client:
        response = client.post(
            "/mcp/demo/agent",
            json=LIST,
            headers={**MCP_HEADERS, "Authorization": "Bearer wga_" + "a" * 43},
        )
        assert response.status_code == 404
        assert response.json() == {"error": "no MCP endpoint /mcp/demo/agent"}
        assert client.app.state.portal.agent_session_manager is None


def test_row_1_a_degraded_portal_answers_404(
    production_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom() -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(portal_db, "ensure_initialized", _boom)
    with prod_portal() as client:
        state = client.app.state.portal
        assert state.degraded is not None and state.mode is None
        assert state.agent_session_manager is None
        response = client.post(
            f"{at(ORG)}/mcp/{SLUG}/agent",
            json=LIST,
            headers={**MCP_HEADERS, "Authorization": "Bearer wga_" + "a" * 43},
        )
        assert response.status_code == 404
        assert response.json() == {"error": f"no MCP endpoint /mcp/{SLUG}/agent"}


def test_row_1_production_builds_the_agent_manager_and_drops_it_on_exit(
    world: World,
) -> None:
    assert world.state.agent_session_manager is not None
    # The local managers stay local-only.
    assert world.state.session_manager is None
    assert world.state.codegraph_session_manager is None


def test_row_2_a_missing_or_malformed_header_is_401(world: World) -> None:
    assert_invalid_token(send(world, token=""))
    assert_invalid_token(send(world, token="", headers={"Authorization": "Basic x"}))
    assert_invalid_token(send(world, token="", headers={"Authorization": "Bearer "}))


def test_row_2_a_session_cookie_without_a_token_is_401(world: World) -> None:
    """The guard's cookie principal is ignored: a signed-in browser gets nothing."""
    signed_in(world.client, world.user_id, domain=PROD_DOMAIN)
    response = world.client.post(
        f"{at(ORG)}/mcp/{SLUG}/agent", json=LIST, headers=MCP_HEADERS
    )
    assert_invalid_token(response)


def test_row_3_unknown_malformed_and_revoked_tokens_are_401(world: World) -> None:
    assert_invalid_token(send(world, token="wga_short"))
    assert_invalid_token(send(world, token="wga_" + "b" * 43))  # well formed, unknown
    assert_invalid_token(send(world, token="wgc_" + "b" * 43))  # a connection token
    with portal_db.get_session() as session:
        assert agent_tokens.revoke(
            session, _token_row().uid, project_id=world.project_id, by=world.user_id
        )
    assert_invalid_token(send(world))
    body = send(world).json()
    assert "reason" not in body  # a revoked token is answered as an unknown one


def test_row_3_bad_tokens_do_not_lock_out_a_valid_token(world: World) -> None:
    """Test #17: only refused lookups count, and the throttle never refuses a valid one."""
    for _ in range(30):
        assert_invalid_token(send(world, token="wga_bad"))
    throttled = send(world, token="wga_bad")
    assert throttled.status_code == 429
    assert throttled.json()["code"] == "throttled"
    assert int(throttled.headers["retry-after"]) >= 1
    assert tool_names(send(world))  # the valid token from the same address


def test_row_4_the_token_must_match_the_org_host_and_the_slug(world: World) -> None:
    # Another project of the same org.
    assert_invalid_token(send(world, slug="web"))
    # Another org's host with the same project slug.
    assert_invalid_token(send(world, org=OTHER_ORG))
    # The base host names no org.
    assert_invalid_token(send(world, org=None))
    # Globex's token on acme's host.
    other = _issue(world.other_id)
    assert_invalid_token(send(world, token=other))
    assert tool_names(send(world, token=other, org=OTHER_ORG))


def test_row_5_the_per_token_request_limit_is_429(world: World) -> None:
    world.state.endpoint_token.limit = 2
    assert tool_names(send(world))
    assert tool_names(send(world))
    refused = send(world)
    assert refused.status_code == 429
    assert refused.json()["code"] == "throttled"
    assert int(refused.headers["retry-after"]) >= 1
    # Row 5 runs before rows 6 and 8.
    assert send(world, method="GET", body=None).status_code == 429
    _set_project(world.project_id, agent_endpoint=False)
    assert send(world).status_code == 429
    # Another token of the same project has its own count.
    assert tool_names(send(world, token=_issue(world.web_id), slug="web"))


def test_row_6_methods_other_than_post_are_405(world: World) -> None:
    """Test #16 (P18): no event stream, no session to delete."""
    for method in ("GET", "DELETE"):
        response = send(world, method=method, body=None)
        assert response.status_code == 405, method
        assert response.headers["allow"] == "POST"
        assert response.json() == {"error": "method not allowed; use POST"}


def test_row_7_a_suspended_org_is_403_before_the_switch(world: World) -> None:
    with portal_db.get_session() as session:
        org = session.exec(select(Organization).where(Organization.slug == ORG)).one()
        org.suspended_at = "2026-12-01T00:00:00+00:00"
        session.add(org)
    response = send(world)
    assert response.status_code == 403
    assert response.json()["code"] == "org_suspended"
    _set_project(world.project_id, agent_endpoint=False)
    assert send(world).json()["code"] == "org_suspended"


def test_row_8_an_endpoint_that_is_off_is_403_only_for_a_valid_token(
    world: World,
) -> None:
    _set_project(world.project_id, agent_endpoint=False)
    response = send(world)
    assert response.status_code == 403
    assert response.json() == {
        "error": "the agent endpoint is off for this project",
        "code": "agent_endpoint_off",
    }
    # Rows 2 to 5 come first: an invalid token learns nothing about the project.
    assert_invalid_token(send(world, token="wga_" + "c" * 43))
    assert_invalid_token(send(world, token=""))
    # Row 6 comes before row 8 too.
    assert send(world, method="GET", body=None).status_code == 405
    # A refused request does not mark the token used.
    assert _token_row().last_used_at is None


def test_row_9_a_project_gone_from_the_context_cache_is_404(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _gone(project_id: int):  # noqa: ANN202
        raise ProjectNotFound(project_id)

    monkeypatch.setattr(world.state.contexts, "aget", _gone)
    response = send(world)
    assert response.status_code == 404
    assert response.json() == {"error": f"no MCP endpoint /mcp/{SLUG}/agent"}


def test_row_9b_a_config_error_is_503_without_its_text(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _bad(project_id: int):  # noqa: ANN202
        raise ConfigError("bad key at /srv/secret/whygraph.toml")

    monkeypatch.setattr(world.state.contexts, "aget", _bad)
    response = send(world)
    assert response.status_code == 503
    assert response.json() == {"error": "the project is not available"}


def test_row_9b_an_unsafe_path_is_503_without_the_path(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unsafe(root: Path) -> None:
        raise UnsafePathError(Path("/srv/secret/link"), "a symbolic link")

    monkeypatch.setattr(deps, "check_project_paths", _unsafe)
    response = send(world)
    assert response.status_code == 503
    assert response.json() == {"error": "the project is not available"}
    assert "/srv/secret" not in response.text


def test_row_10_an_uninitialized_project_is_409(world: World) -> None:
    _set_project(world.project_id, initialized_at=None)
    response = send(world)
    assert response.status_code == 409
    assert response.json()["code"] == "not_initialized"


def test_row_11_a_body_over_one_mib_is_413(world: World) -> None:
    payload = b"{" + b" " * (1 << 20) + b"}"
    response = send(world, body=None, content=payload)
    assert response.status_code == 413
    assert response.json() == {"error": "request body too large"}


# ---------------------------------------------------------------------------
# The served tools and the bound context (test #15)
# ---------------------------------------------------------------------------


def test_tools_list_has_20_names_and_22_with_file_reading(world: World) -> None:
    names = tool_names(send(world))
    assert names == list(ENDPOINT_TOOLS)
    assert len(names) == 20
    tools = send(world).json()["result"]["tools"]
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in tools)
    _set_project(world.project_id, agent_endpoint_files=True)
    names = tool_names(send(world))
    assert names == list(ENDPOINT_TOOLS + FILE_TOOLS)
    assert len(names) == 22
    # The flag is per project: another project of the portal still has 20.
    assert len(tool_names(send(world, token=_issue(world.web_id), slug="web"))) == 20


def test_a_name_that_is_not_served_is_invalid_params(world: World) -> None:
    for name in ("propose_note", "render_chart", "read_file"):
        response = send(world, call_body(name))
        assert response.status_code == 200, response.text
        error = response.json()["error"]
        assert error["code"] == types.INVALID_PARAMS
        assert error["message"] == f"Unknown tool: {name}"


def test_the_sdk_client_lists_and_calls_end_to_end(world: World) -> None:
    async def _work(session: ClientSession, init: types.InitializeResult):  # noqa: ANN202
        listed = await session.list_tools()
        result = await session.call_tool("find_changes", {"query": "second commit"})
        return init, listed, result

    init, listed, result = sdk_session(world, _work)
    assert init.serverInfo.name == "whygraph-agent"
    assert init.instructions and "read-only" in init.instructions
    assert [tool.name for tool in listed.tools] == list(ENDPOINT_TOOLS)
    assert result.isError is False, result.content[0].text
    assert result.structuredContent is None
    (block,) = result.content
    assert "second commit" in block.text
    json.loads(block.text)
    # The first use is recorded.
    assert _token_row().last_used_at is not None


def test_the_call_runs_as_a_viewer_with_nothing_that_spends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    roles: list[ProjectRole] = []
    real_bound_from = agent_endpoint.bound_from
    real_aget = world.state.contexts.aget

    def _bound_from(project, ctx, role, **kwargs):  # noqa: ANN001, ANN202
        roles.append(role)
        return real_bound_from(project, ctx, role, **kwargs)

    async def _semantic(project_id: int):  # noqa: ANN202
        ctx = await real_aget(project_id)
        config = dataclasses.replace(
            ctx.config,
            search=dataclasses.replace(ctx.config.search, mode="semantic"),
        )
        return dataclasses.replace(
            ctx, config=config, request_embed_sync=lambda project_id: None
        )

    def _capture(name: str, arguments: dict, *, files: bool):  # noqa: ANN202
        ctx = current_project()
        seen.update(
            name=name,
            arguments=arguments,
            files=files,
            ctx=ctx,
            actor=current_actor(),
        )
        return json.dumps({"ok": True}), "ok"

    monkeypatch.setattr(agent_endpoint, "bound_from", _bound_from)
    monkeypatch.setattr(agent_endpoint, "run_endpoint_tool", _capture)
    monkeypatch.setattr(world.state.contexts, "aget", _semantic)
    _set_project(world.project_id, agent_endpoint_files=True)
    response = send(world, call_body("get_repo_overview"))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is False
    ctx = seen["ctx"]
    assert roles == [ProjectRole.VIEWER]
    assert ctx.slug == SLUG
    assert ctx.llm_allowed is False
    assert ctx.llm_block == "role"
    assert ctx.config.search.mode == "keyword"
    assert ctx.request_embed_sync is None
    assert seen["actor"] is None
    assert seen["files"] is True
    assert seen["name"] == "get_repo_overview"


def test_an_error_outcome_is_an_error_result(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        agent_endpoint,
        "run_endpoint_tool",
        lambda name, arguments, *, files: (json.dumps({"error": "nope"}), "error"),
    )
    result = send(world, call_body("get_repo_overview")).json()["result"]
    assert result["isError"] is True
    assert result["content"] == [{"type": "text", "text": '{"error": "nope"}'}]


def test_an_exception_in_the_tool_is_a_fixed_internal_error(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(name: str, arguments: dict, *, files: bool):  # noqa: ANN202
        raise RuntimeError("leaked /srv/secret/path")

    monkeypatch.setattr(agent_endpoint, "run_endpoint_tool", _boom)
    with caplog.at_level(logging.INFO, logger="whygraph.portal.agent_endpoint"):
        result = send(world, call_body("get_repo_overview")).json()["result"]
    assert result["isError"] is True
    assert "/srv/secret" not in json.dumps(result)
    assert "/srv/secret" not in caplog.text
    assert "outcome=internal" in caplog.text


# ---------------------------------------------------------------------------
# The call log (test #19)
# ---------------------------------------------------------------------------


def test_the_log_line_names_the_tool_and_never_an_argument(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="whygraph.portal.agent_endpoint"):
        response = send(world, call_body("find_changes", {"query": "needle-xyz-417"}))
    assert response.status_code == 200, response.text
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "whygraph.portal.agent_endpoint"
    ]
    (line,) = lines
    uid = _token_row().uid
    assert f"token={uid}" in line
    assert "tool=find_changes" in line
    assert "outcome=ok" in line
    assert "duration_ms=" in line
    assert "needle-xyz-417" not in caplog.text
    assert world.token not in caplog.text


def test_a_malformed_call_puts_no_argument_into_the_log(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The SDK logs a request it cannot validate with its value; not here."""
    body = call_body("find_changes")
    body["params"]["arguments"] = "needle-xyz-418 is not an object"
    with caplog.at_level(logging.DEBUG):
        response = send(world, body)
    assert response.status_code == 200, response.text
    assert response.json()["error"]["code"] == types.INVALID_PARAMS
    assert "agent endpoint: a request failed validation" in caplog.text
    assert "needle-xyz-418" not in caplog.text
    assert world.token not in caplog.text


def test_a_real_call_counts_nothing_and_meters_nothing(world: World) -> None:
    """No agent-call counter, no usage row and no usage sink (plan 77 R1)."""
    seen: list[object] = []
    real = agent_endpoint.run_endpoint_tool

    def spy(name: str, arguments: dict, *, files: bool):  # noqa: ANN202
        seen.append(current_usage_sink())
        return real(name, arguments, files=files)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_endpoint, "run_endpoint_tool", spy)
        response = send(world, call_body("find_changes", {"query": "second commit"}))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is False
    assert seen == [None]
    assert len(world.state.agent_calls) == 0
    with portal_db.get_session() as session:
        assert session.exec(select(UsageEvent)).all() == []
        assert session.exec(select(AgentCallDay)).all() == []


# ---------------------------------------------------------------------------
# Concurrency: the in-flight cap and the deadline (test #18)
# ---------------------------------------------------------------------------


def test_the_in_flight_cap_and_the_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    release = threading.Event()
    entered: list[int] = []
    lock = threading.Lock()

    def _block(name: str, arguments: dict, *, files: bool):  # noqa: ANN202
        with lock:
            entered.append(1)
        release.wait(10)
        return json.dumps({"late": True}), "ok"

    monkeypatch.setattr(agent_endpoint, "run_endpoint_tool", _block)
    monkeypatch.setattr(agent_endpoint, "CALL_DEADLINE_SECONDS", 0.5)
    book = InFlight(4)
    server = build_agent_server(SimpleNamespace(endpoint_in_flight=book))
    handler = server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="get_repo_overview", arguments={}),
    )
    texts: list[tuple[str, bool]] = []

    async def _one() -> None:
        result = (await handler(request)).root
        texts.append((result.content[0].text, result.isError))

    async def _main() -> None:
        with use_endpoint_scope(EndpointScope(files=False, token_id=7, token_uid="t7")):
            async with anyio.create_task_group() as group:
                for _ in range(4):
                    group.start_soon(_one)
                for _ in range(200):
                    if len(entered) == 4:
                        break
                    await anyio.sleep(0.01)
                assert len(entered) == 4
                # The fifth concurrent call of the token.
                fifth = (await handler(request)).root
                assert fifth.isError is True
                assert json.loads(fifth.content[0].text) == {"error": BUSY_TEXT}
                # Another token is not affected by this one's cap.
                assert book.try_acquire(8)
                book.release(8)
            # All four timed out, and their threads still hold their slots.
            assert len(texts) == 4
            for text, is_error in texts:
                assert is_error is True
                assert json.loads(text) == {
                    "error": "timed out after 0.5 seconds; try again or narrow "
                    "the question"
                }
            assert not book.try_acquire(7)
            release.set()
            for _ in range(500):
                if book.try_acquire(7):
                    book.release(7)
                    break
                await anyio.sleep(0.01)
            else:
                raise AssertionError("the abandoned threads kept their slots")
            # Every slot is free once the threads ended.
            for _ in range(4):
                assert book.try_acquire(7)

    with caplog.at_level(logging.INFO, logger="whygraph.portal.agent_endpoint"):
        asyncio.run(_main())
    assert caplog.text.count("outcome=timeout") == 4
    assert caplog.text.count("outcome=busy") == 1


def test_a_call_that_never_started_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline can fire while the call waits for a worker thread."""
    ran: list[str] = []

    def _record(name: str, arguments: dict, *, files: bool):  # noqa: ANN202
        ran.append(name)
        return "{}", "ok"

    monkeypatch.setattr(agent_endpoint, "run_endpoint_tool", _record)
    monkeypatch.setattr(agent_endpoint, "CALL_DEADLINE_SECONDS", 0.2)
    monkeypatch.setattr(agent_endpoint, "_ENDPOINT_LIMITER", anyio.CapacityLimiter(1))
    book = InFlight(4)
    server = build_agent_server(SimpleNamespace(endpoint_in_flight=book))
    handler = server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="get_repo_overview", arguments={}),
    )

    async def _main() -> None:
        limiter = agent_endpoint._ENDPOINT_LIMITER
        held = anyio.Event()
        done = anyio.Event()

        async def _hold() -> None:  # another task takes every worker token
            async with limiter:
                held.set()
                await done.wait()

        async with anyio.create_task_group() as group:
            group.start_soon(_hold)
            await held.wait()
            with use_endpoint_scope(
                EndpointScope(files=False, token_id=3, token_uid="t3")
            ):
                result = (await handler(request)).root
            done.set()
        assert result.isError is True
        assert "timed out" in result.content[0].text

    asyncio.run(_main())
    assert ran == []
    for _ in range(4):
        assert book.try_acquire(3)


# ---------------------------------------------------------------------------
# OAuth discovery probes (test #20)
# ---------------------------------------------------------------------------


def test_well_known_is_a_json_404_in_production(world: World) -> None:
    for host in (at(ORG), at(None)):
        response = world.client.get(f"{host}/.well-known/oauth-protected-resource")
        assert response.status_code == 404
        assert response.json() == {"error": "not found"}
        nested = world.client.get(
            f"{host}/.well-known/oauth-protected-resource/mcp/{SLUG}/agent"
        )
        assert nested.status_code == 404
        assert nested.json() == {"error": "not found"}


def test_well_known_is_a_json_404_in_local_mode(env: SimpleNamespace) -> None:
    with portal_client() as client:
        response = client.get("/.well-known/oauth-authorization-server")
        assert response.status_code == 404
        assert response.json() == {"error": "not found"}


def test_the_local_mcp_endpoint_is_unchanged_by_the_agent_route(
    world: World,
) -> None:
    """Production still has no ``/mcp/<slug>``; the agent route is its own."""
    response = world.client.post(
        f"{at(ORG)}/mcp/{SLUG}",
        json=LIST,
        headers={**MCP_HEADERS, "Authorization": f"Bearer {world.token}"},
    )
    assert response.status_code == 404
    assert tool_names(send(world))
