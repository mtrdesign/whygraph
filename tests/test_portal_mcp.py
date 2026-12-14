"""Tests for the per-project MCP endpoint, ``/mcp/<slug>`` (plan section 4.5.3).

Covers the thread-offload adapter (schemas unchanged, sync bodies off the
event loop behind their own limiter), the dispatcher (gate, context,
no redirect on the bare URL), the per-app session manager (two apps in
one process) and the SDK's transport-security settings fed from
``PortalOrigins``. The end-to-end cases run a real uvicorn server in a
thread and talk to it with the MCP SDK client.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from test_portal_app import (  # noqa: F401 -- `env` is a fixture
    CLIENT_HEADER,
    env,
    make_repo,
    manual_ctx,
    portal_client,
    seed_codegraph,
)
from whygraph.core.context import use_project
from whygraph.db import get_session
from whygraph.db.models import Commit
from whygraph.mcp import (
    area_history,
    evidence,
    history_search,
    notes,
    plans,
    prompts,
    rationale,
    resources,
)
from whygraph.mcp import server as mcp_server
from whygraph.mcp.evidence import whygraph_evidence_for
from whygraph.services.git import Repository

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _rpc(method: str, params: dict | None = None, id: int = 1) -> dict:
    body: dict = {"jsonrpc": "2.0", "id": id, "method": method}
    if params is not None:
        body["params"] = params
    return body


def _sse_json(text: str) -> dict:
    """The JSON-RPC response of an SSE response body.

    Notifications sent during the call (the rationale tool's progress and
    cache log, plan section 5.4) come first and carry no ``id``; the
    response is the message that does.
    """
    messages = [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]
    if not messages:
        return json.loads(text)
    return next((m for m in messages if "id" in m), messages[0])


def _setup_project(client, root: Path) -> None:
    """Setup + add + initialize ``root`` through any httpx-style client."""
    assert (
        client.post("/api/portal/setup", json={"display_name": "Tess"}).status_code
        == 201
    )
    added = client.post("/api/projects", json={"source": "local", "path": str(root)})
    assert added.status_code == 201, added.text
    slug = added.json()["project"]["slug"]
    init = client.post(f"/api/projects/{slug}/init", json={"agents": []})
    assert init.status_code == 200 and init.json()["initialized"], init.text


def _seed_commits(root: Path) -> None:
    newest, oldest = list(Repository(root).commits)
    with use_project(manual_ctx(root, "demo")), get_session() as session:
        for commit, when in ((oldest, "2026-01-01"), (newest, "2026-02-01")):
            session.add(
                Commit(
                    sha=commit.sha,
                    parent_shas="",
                    author_name="Test User",
                    author_email="tester@example.com",
                    authored_at=f"{when}T00:00:00+00:00",
                    committed_at=f"{when}T00:00:00+00:00",
                    subject=f"commit of {when}",
                    body="",
                    files_changed=1,
                    insertions=1,
                    deletions=0,
                    scanned_at="2026-05-01T00:00:00+00:00",
                    llm_description="Mechanical diff summary.",
                )
            )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def live_portal(port: int) -> Iterator[None]:
    """Run a portal app under a real uvicorn server in a thread."""
    from whygraph.portal.app import create_portal_app

    app = create_portal_app(port=port)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("portal did not start")
        time.sleep(0.02)
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(15)


def _http(port: int, **kw) -> httpx.Client:
    return httpx.Client(
        base_url=f"http://127.0.0.1:{port}",
        headers=CLIENT_HEADER,
        trust_env=False,
        timeout=30,
        **kw,
    )


# ---------------------------------------------------------------------------
# The thread-offload adapter
# ---------------------------------------------------------------------------


def _schema_view(tools) -> list[tuple]:
    return sorted(
        (
            t.name,
            t.description,
            json.dumps(t.inputSchema, sort_keys=True),
            json.dumps(t.outputSchema, sort_keys=True),
        )
        for t in tools
    )


def test_list_tools_schemas_are_unchanged_by_the_adapter() -> None:
    baseline = FastMCP("baseline")
    for module in (
        evidence,
        rationale,
        area_history,
        history_search,
        notes,
        plans,
        resources,
        prompts,
    ):
        module.register(baseline)

    wrapped = asyncio.run(mcp_server.mcp.list_tools())
    raw = asyncio.run(baseline.list_tools())
    assert _schema_view(wrapped) == _schema_view(raw)

    def _prompt_view(server: FastMCP) -> list:
        return sorted(
            (p.name, json.dumps([a.model_dump() for a in p.arguments or []]))
            for p in asyncio.run(server.list_prompts())
        )

    assert _prompt_view(mcp_server.mcp) == _prompt_view(baseline)
    templates = lambda s: sorted(  # noqa: E731
        t.uriTemplate for t in asyncio.run(s.list_resource_templates())
    )
    assert templates(mcp_server.mcp) == templates(baseline)


def test_registered_tools_are_async_and_offloaded() -> None:
    tools = mcp_server.mcp._tool_manager.list_tools()
    assert tools and all(t.is_async for t in tools)


def test_offload_runs_the_body_in_a_worker_thread_with_the_context() -> None:
    from whygraph.core.context import ProjectContext, current_project

    def body(x: int, *, y: int = 1) -> tuple:
        ctx = current_project()
        return x + y, threading.current_thread() is threading.main_thread(), ctx

    wrapped = mcp_server.offload(body, kind="body")
    assert wrapped.__wrapped__ is body

    ctx = ProjectContext(slug="t", root=Path("/r"), config=None)  # type: ignore[arg-type]

    async def _run():
        with use_project(ctx):
            return await wrapped(2, y=3)

    total, on_main, seen = asyncio.run(_run())
    assert total == 5 and on_main is False and seen is ctx


# ---------------------------------------------------------------------------
# Dispatcher behaviour (TestClient)
# ---------------------------------------------------------------------------


def test_two_portal_apps_in_one_process_both_serve_mcp(
    env: SimpleNamespace,  # noqa: F811
) -> None:
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    with portal_client(8765) as first:
        _setup_project(first, root)
        # A second app serving the same project's database: no instance lock.
        with portal_client(8766, instance_lock=False) as second:
            for client in (first, second):
                response = client.post(
                    "/mcp/demo", json=_rpc("tools/list"), headers=MCP_HEADERS
                )
                assert response.status_code == 200, response.text
                names = {t["name"] for t in _sse_json(response.text)["result"]["tools"]}
                assert "whygraph_evidence_for" in names
    # A third app after both managers shut down starts cleanly too.
    with portal_client(8767) as third:
        response = third.post("/mcp/demo", json=_rpc("tools/list"), headers=MCP_HEADERS)
        assert response.status_code == 200


def test_mcp_origin_checks_and_dev_origins(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHYGRAPH_DEV_ORIGINS", "http://localhost:5173")
    root = make_repo(env.shared, "demo")
    with portal_client() as client:
        _setup_project(client, root)
        for origin, status in (
            ("http://localhost:3000", 403),
            ("null", 403),
            ("http://localhost:5173", 200),  # passes the guard AND the SDK check
            ("http://127.0.0.1:8765", 200),
        ):
            response = client.post(
                "/mcp/demo",
                json=_rpc("tools/list"),
                headers={**MCP_HEADERS, "Origin": origin},
            )
            assert response.status_code == status, (origin, response.text)
        # The SDK's own allowlist is fed from the same PortalOrigins.
        settings = client.app.state.portal.session_manager.security_settings
        assert "http://localhost:5173" in settings.allowed_origins
        assert "http://localhost:3000" not in settings.allowed_origins
        assert "127.0.0.1:8765" in settings.allowed_hosts


def test_mcp_unknown_slug_and_setup_gate(env: SimpleNamespace) -> None:  # noqa: F811
    with portal_client() as client:
        before = client.post("/mcp/demo", json=_rpc("tools/list"), headers=MCP_HEADERS)
        assert before.status_code == 409
        assert before.json() == {"error": "setup required", "code": "setup_required"}
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        unknown = client.post("/mcp/nope", json=_rpc("tools/list"), headers=MCP_HEADERS)
        assert unknown.status_code == 404


def test_mcp_dispatch_binds_the_actor_from_the_principal(monkeypatch) -> None:
    from whygraph.core.context import current_actor
    from whygraph.portal import mcp_mount

    ctx = SimpleNamespace(ctx=SimpleNamespace(slug="t"))
    principal = SimpleNamespace(uid="u-mcp", user_id=7)
    access = SimpleNamespace(org_slug="o", user_id=7)

    async def _gate(state, scope):
        return ctx, access, principal

    async def _body(scope, receive):
        return receive

    seen: list[str | None] = []

    async def _handle(scope, receive, send):
        seen.append(current_actor())

    monkeypatch.setattr(mcp_mount, "serves_mcp", lambda state: True)
    monkeypatch.setattr(mcp_mount, "gate_project", _gate)
    monkeypatch.setattr(mcp_mount, "capped_receive", _body)
    monkeypatch.setattr(mcp_mount, "usage_sink_for", lambda *a, **k: None)
    state = SimpleNamespace(session_manager=SimpleNamespace(handle_request=_handle))

    asyncio.run(mcp_mount.McpDispatcher(state)({}, None, None))
    assert seen == ["u-mcp"]
    assert current_actor() is None


# ---------------------------------------------------------------------------
# End to end over a real server
# ---------------------------------------------------------------------------


def test_mcp_client_gets_the_same_evidence_as_a_direct_call(
    env: SimpleNamespace,  # noqa: F811
) -> None:
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    port = _free_port()
    with live_portal(port):
        with _http(port) as http:
            _setup_project(http, root)
            _seed_commits(root)
            # The bare URL is served directly - no 307 to a trailing slash.
            bare = http.post("/mcp/demo", json=_rpc("tools/list"), headers=MCP_HEADERS)
            assert bare.status_code == 200 and not bare.is_redirect

        async def _call():
            async with httpx.AsyncClient(
                trust_env=False, timeout=30, follow_redirects=False
            ) as ac:
                async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp/demo", http_client=ac
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return await session.call_tool(
                            "whygraph_evidence_for",
                            {"path": "sample.py", "line_start": 1, "line_end": 3},
                        )

        result = asyncio.run(_call())

    assert result.isError is False, result.content[0].text
    via_mcp = result.structuredContent
    assert via_mcp is not None and "result" not in via_mcp
    assert json.loads(result.content[0].text) == via_mcp
    with use_project(manual_ctx(root, slug="demo")):
        direct = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)
    assert via_mcp == direct
    assert len(direct["evidence"]) == 2


def test_rationale_progress_reaches_the_client_over_stateless_http(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Progress sent with ``related_request_id`` arrives on the request stream (5.4)."""
    from whygraph.analyze import Rationale

    class _Generator:
        @classmethod
        def from_config(cls, config: object) -> "_Generator":
            return cls()

        def generate(self, evidence, *, symbol_context=None, subject=None, **_):  # noqa: ANN001, ANN003
            return Rationale(
                purpose="p",
                why="w",
                constraints=(),
                tradeoffs=(),
                risks=(),
                model="fake-1",
                provider="fake",
            )

    monkeypatch.setattr(rationale, "RationaleGenerator", _Generator)
    root = make_repo(env.shared, "demo")
    port = _free_port()
    seen: list[tuple] = []

    async def _progress(progress: float, total: float | None, message: str | None):
        seen.append((progress, total, message))

    with live_portal(port):
        with _http(port) as http:
            _setup_project(http, root)
            _seed_commits(root)

        async def _call():
            async with httpx.AsyncClient(
                trust_env=False, timeout=30, follow_redirects=False
            ) as ac:
                async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp/demo", http_client=ac
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return await session.call_tool(
                            "whygraph_rationale_brief",
                            {"path": "sample.py", "line_start": 1, "line_end": 3},
                            progress_callback=_progress,
                        )

        result = asyncio.run(_call())

    assert result.isError is False, result.content[0].text
    card = result.structuredContent
    assert card is not None and json.loads(result.content[0].text) == card
    assert card["generated"] is True and card["evidence"]
    assert set(card["evidence"][0]) == {"sha", "subject", "pull_requests", "issues"}
    assert seen == [
        (1.0, 3.0, "evidence collected (2 commits)"),
        (3.0, 3.0, "generating card"),
    ]


def test_slow_mcp_calls_do_not_block_the_ui(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = make_repo(env.shared, "demo")
    port = _free_port()
    release = threading.Event()
    started: list[float] = []

    def _slow_resolve(**kwargs):
        started.append(time.monotonic())
        release.wait(10)  # a blocking body, e.g. git blame or an LLM call
        raise evidence.WhyGraphError("done waiting")

    monkeypatch.setattr(evidence, "resolve_target", _slow_resolve)
    calls = mcp_server.MCP_THREAD_TOKENS + 4

    with live_portal(port):
        with _http(port) as http:
            _setup_project(http, root)

        async def _scenario():
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=30
            ) as ac:
                tool_calls = [
                    asyncio.create_task(
                        ac.post(
                            "/mcp/demo",
                            json=_rpc(
                                "tools/call",
                                {
                                    "name": "whygraph_evidence_for",
                                    "arguments": {"path": "a"},
                                },
                                id=i,
                            ),
                            headers=MCP_HEADERS,
                        )
                    )
                    for i in range(calls)
                ]
                deadline = time.monotonic() + 10
                while len(started) < mcp_server.MCP_THREAD_TOKENS:
                    assert time.monotonic() < deadline, "tool calls never started"
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.2)
                # Only the limiter's worth of bodies run; the rest wait.
                assert len(started) == mcp_server.MCP_THREAD_TOKENS

                t0 = time.monotonic()
                state = await ac.get("/api/portal/state", headers=CLIENT_HEADER)
                elapsed = time.monotonic() - t0
                release.set()
                responses = await asyncio.gather(*tool_calls)
                return state, elapsed, responses

        state, elapsed, responses = asyncio.run(_scenario())

    assert state.status_code == 200
    assert elapsed < 2.0, f"GET /api/portal/state took {elapsed:.2f}s"
    assert all(r.status_code == 200 for r in responses)
    assert len(started) == calls


def test_tools_declare_an_output_schema() -> None:
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    for name, required in {
        "whygraph_rationale_brief": {"target"},
        "whygraph_evidence_for": {"target", "evidence", "describing"},
        "whygraph_area_history": {"path", "include_renames", "evidence", "describing"},
        "whygraph_search_history": {"query", "count", "commits"},
        "whygraph_propose_note": {"note_id", "status", "duplicate", "review"},
    }.items():
        schema = tools[name].outputSchema
        assert schema is not None and set(schema["required"]) == required
    props = tools["whygraph_rationale_brief"].outputSchema["properties"]
    assert {"status", "evidence", "generated", "platform", "notes"} <= set(props)
    # The fallback of a fast-intent miss and the stale card (plan 81 section 4.3).
    assert {
        "commits",
        "commits_omitted",
        "changed_since",
        "reason",
        "error_code",
    } <= set(props)
    assert props["commits"]["type"] == "array"
    assert props["commits_omitted"]["type"] == "integer"
    # Each constraint and risk is an object with its source (plan 54 D5).
    defs = tools["whygraph_rationale_brief"].outputSchema["$defs"]
    for key in ("constraints", "risks"):
        assert props[key]["items"] == {"$ref": "#/$defs/RationaleItem"}
    item = defs["RationaleItem"]
    assert set(item["required"]) == {"text", "basis", "refs"}
    assert set(item["properties"]) == {"text", "basis", "refs", "quote"}
    # The verification pass is gone (R49): no verdict type is left.
    assert "RationaleItemCheck" not in defs
    assert item["properties"]["basis"]["enum"] == [
        "quoted",
        "cited",
        "inferred",
        "unknown",
    ]
    ref = defs["RationaleItemRef"]
    assert set(ref["required"]) == {"kind", "id"}
    assert ref["properties"]["kind"]["enum"] == ["commit", "pr", "issue"]
    propose_props = tools["whygraph_propose_note"].outputSchema["properties"]
    assert {"note", "anchor_downgraded", "dropped_refs", "platform"} <= set(
        propose_props
    )
    # The card's depth and what the next level adds (plan 62 section 14.4).
    assert {"depth", "deeper", "coverage"} <= set(props)
    assert set(defs["RationaleDepth"]["required"]) == {
        "requested",
        "resolved",
        "reason",
    }
    assert set(defs["RationaleDeeper"]["required"]) == {"level", "adds"}
    assert props["deeper"]["anyOf"] == [
        {"$ref": "#/$defs/RationaleDeeper"},
        {"type": "null"},
    ]
    brief_inputs = tools["whygraph_rationale_brief"].inputSchema["properties"]
    assert "cached_only" in brief_inputs
    assert {"type": "null"} in brief_inputs["cached_only"]["anyOf"]
    # intent and depth carry their guidance in the input schema; high and
    # xhigh are not offered (R49), so validation refuses them.
    assert brief_inputs["intent"]["anyOf"][0]["enum"] == [
        "explain",
        "edit",
        "refactor",
        "delete",
        "review",
        "plan",
    ]
    assert brief_inputs["depth"]["anyOf"][0]["enum"] == ["low", "medium"]
    for name in ("intent", "depth"):
        assert brief_inputs[name]["description"]
        assert name not in tools["whygraph_rationale_brief"].inputSchema.get(
            "required", []
        )
    supersedes = tools["whygraph_propose_note"].inputSchema["properties"][
        "supersedes_id"
    ]
    assert "integer" in json.dumps(supersedes)
    assert "supersedes_id" not in tools["whygraph_propose_note"].inputSchema.get(
        "required", []
    )


def test_tools_carry_titles_annotations_and_server_instructions() -> None:
    from whygraph.mcp.descriptions import WHYGRAPH_INSTRUCTIONS

    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    expected = {
        "whygraph_rationale_brief": ("Rationale card", True, True),
        "whygraph_evidence_for": ("Evidence for a target", True, False),
        "whygraph_area_history": ("Area history", True, False),
        "whygraph_search_history": ("Search history", True, True),
        "whygraph_propose_note": ("Propose a note", False, False),
    }
    for name, (title, read_only, open_world) in expected.items():
        ann = tools[name].annotations
        assert ann is not None and ann.title == title
        assert ann.readOnlyHint is read_only
        assert ann.destructiveHint is (None if read_only else False)
        assert ann.openWorldHint is open_world
        assert len(tools[name].description) <= 600
        assert "whygraph scan" not in tools[name].description
    for name in ("whygraph_rationale_brief", "whygraph_evidence_for"):
        assert tools[name].annotations.idempotentHint is True
    assert tools["whygraph_propose_note"].annotations.readOnlyHint is False
    brief = tools["whygraph_rationale_brief"].description
    assert all(f"`{basis}`" in brief for basis in ("quoted", "cited", "inferred"))
    assert "reading of the diffs, not a recorded statement" in brief
    assert mcp_server.mcp.instructions == WHYGRAPH_INSTRUCTIONS
    assert WHYGRAPH_INSTRUCTIONS.startswith("WhyGraph")
    assert "`partial: true`" in WHYGRAPH_INSTRUCTIONS
    assert len(WHYGRAPH_INSTRUCTIONS) <= 2200
    assert "`status: generating`" in WHYGRAPH_INSTRUCTIONS
    assert "generating" in brief and "changed_since" in brief
    assert "`plans`: plans that built this code." in brief
    assert "`plans` lists committed plans" in tools["whygraph_area_history"].description
    assert "plans" not in tools["whygraph_evidence_for"].description
