"""``GET /api/projects/{slug}/overview`` (M2f-3 plan sections 4.10, 6.2 #9).

The shape; the coverage points (``summary.coverage`` as the runner writes
it, seeded directly here), their 180-day window and the thinning to 120;
the chart events; ``last_failure`` only after the last ok run; ``usage``
only with ``project.usage``; the agent block's 30 zero-filled days from the
counters and the unflushed book; and in production ``people`` (with
``project.usage``) and ``connections`` (with ``project.configure``).
"""

# ruff: noqa: F811 -- pytest fixtures (`env`, `local`, `v1`, ...) are imported

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import delete, select

from test_portal_app import (  # noqa: F401 -- fixtures
    at,
    env,
    prod_portal,
    production_env,
    signed_in,
)
from test_portal_runner import TERMINAL, wait_for
from test_portal_usage import local, stub_llm  # noqa: F401 -- fixtures
from test_portal_v1 import V1World, _mint, call, v1  # noqa: F401
from whygraph.portal import db as portal_db
from whygraph.portal.models import (
    AgentCallDay,
    ConnectionToken,
    Membership,
    ScanRun,
    UsageEvent,
)

NOW = datetime.now(timezone.utc)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the route's and the counter's clock to NOW, so a run across midnight stays green."""
    monkeypatch.setattr("whygraph.portal.overview_routes._utcnow", lambda: NOW)
    monkeypatch.setattr("whygraph.portal.agent_calls._utcnow", lambda: NOW)


_KEYS = {"coverage", "events", "last_failure", "usage", "agents", "codegraph"}
_AGENT_KEYS = {
    "days",
    "total_calls",
    "llm_calls",
    "llm_cost_usd",
    "errors",
    "internal_errors",
    "by_kind",
    "people",
    "connections",
    "last_call_day",
    "chat_tools",
}


def _stamp(days_ago: float = 0, minutes: int = 0) -> str:
    moment = NOW - timedelta(days=days_ago) + timedelta(minutes=minutes)
    return moment.isoformat(timespec="seconds")


def _run(
    project_id: int,
    *,
    trigger: str = "manual",
    status: str = "ok",
    analyze: bool = False,
    kind: str = "scan",
    summary: Any = None,
    days_ago: float = 1,
    minutes: int = 0,
) -> int:
    finished = _stamp(days_ago, minutes)
    raw = (
        summary if isinstance(summary, str) or summary is None else json.dumps(summary)
    )
    with portal_db.get_session() as session:
        run = ScanRun(
            project_id=project_id,
            kind=kind,
            trigger=trigger,
            analyze=analyze,
            status=status,
            queued_at=finished,
            started_at=finished,
            finished_at=finished,
            summary=raw,
        )
        session.add(run)
        session.flush()
        return run.id


def _coverage(commits: int, described: int, at: str, cards: int = 0) -> dict:
    return {
        "coverage": {
            "commits": commits,
            "described": described,
            "described_pct": round(100 * described / commits, 1),
            "pull_requests": 2,
            "issues": 1,
            "rationale_cards": cards,
            "at": at,
        }
    }


def _overview(client: Any, prefix: str = "", slug: str = "demo") -> dict:
    response = client.get(f"{prefix}/api/projects/{slug}/overview")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == _KEYS
    assert set(body["agents"]) == _AGENT_KEYS
    return body


def _usage_event(w: Any, *, source: str, cost: str, days_ago: float = 0) -> None:
    with portal_db.get_session() as session:
        session.add(
            UsageEvent(
                org_id=w.org_id,
                project_id=w.project_id,
                project_slug="demo",
                project_name="Demo",
                actor_kind="member",
                user_id=w.user_id,
                actor_label="Tess",
                source=source,
                task="analyze",
                provider="anthropic",
                model_requested="claude-opus-4-7",
                key_scope="org",
                cost_source="estimated",
                input_tokens=10,
                output_tokens=1,
                cost_usd=Decimal(cost),
                created_at=_stamp(days_ago),
            )
        )


def _calls(
    w: Any,
    day: str,
    kind: str,
    calls: int,
    source: str = "mcp",
    errors: int = 0,
    internal_errors: int = 0,
    duration_ms: int = 0,
) -> None:
    with portal_db.get_session() as session:
        session.add(
            AgentCallDay(
                org_id=w.org_id,
                project_id=w.project_id,
                day=day,
                source=source,
                user_id=w.user_id,
                kind=kind,
                calls=calls,
                errors=errors,
                internal_errors=internal_errors,
                duration_ms=duration_ms,
            )
        )


# ---------------------------------------------------------------------------
# Coverage, events, last failure
# ---------------------------------------------------------------------------


@pytest.fixture
def quiet(local: SimpleNamespace) -> SimpleNamespace:
    """``local`` with no scan history: its initial scan ended, then cleared.

    Adding the project starts that scan on its own; under load (xdist) it
    could end before an assertion and chart a point of its own.
    """
    pid = local.project_id

    def ended() -> bool:
        with portal_db.get_session() as session:
            statuses = session.exec(
                select(ScanRun.status).where(ScanRun.project_id == pid)
            ).all()
        return all(status in TERMINAL for status in statuses)

    wait_for(ended)
    with portal_db.get_session() as session:
        session.exec(delete(ScanRun).where(ScanRun.project_id == pid))
    return local


def test_an_empty_overview(quiet: SimpleNamespace) -> None:
    body = _overview(quiet.client)
    assert body["coverage"] == {"points": []}
    assert body["events"] == []
    assert body["last_failure"] is None
    agents = body["agents"]
    assert len(agents["days"]) == 30
    assert agents["days"][-1] == {"day": TODAY.isoformat(), "mcp": 0, "agent": 0}
    assert agents["days"][0]["day"] == (TODAY - timedelta(days=29)).isoformat()
    assert (agents["total_calls"], agents["llm_calls"], agents["by_kind"]) == (0, 0, [])
    assert agents["last_call_day"] is None
    # The local user is the project admin: usage, but no people / connections.
    assert body["usage"] == {
        "month": TODAY.strftime("%Y-%m"),
        "spent_usd": 0.0,
        "budget_usd": None,
        "pct": None,
        "by_task": [],
    }
    assert agents["llm_cost_usd"] == 0.0
    assert agents["people"] is None and agents["connections"] is None


def test_coverage_points_and_events(quiet: SimpleNamespace) -> None:
    pid = quiet.project_id
    _run(pid, trigger="initial", summary=_coverage(10, 0, "old"), days_ago=200)
    imported = _run(
        pid, trigger="initial", summary=_coverage(10, 0, _stamp(9)), days_ago=9
    )
    full = _run(
        pid,
        analyze=True,
        summary=_coverage(10, 4, _stamp(8), cards=2),
        days_ago=8,
    )
    hooked = _run(pid, trigger="hook", summary=_coverage(12, 4, _stamp(7)), days_ago=7)
    _run(pid, trigger="hook", summary="not json", days_ago=6, minutes=1)
    _run(pid, kind="sync", trigger="push", summary={"scanned": True}, days_ago=6)
    stopped = _run(
        pid,
        trigger="describe",
        analyze=True,
        status="cancelled",
        summary={"cancelled_by": "budget"},
        days_ago=5,
    )
    _run(pid, status="cancelled", summary={"cancelled_by": "user"}, days_ago=5)
    described = _run(pid, trigger="describe", analyze=True, days_ago=4)
    cloned = _run(pid, trigger="initial", summary={"cloned": True}, days_ago=3.5)
    failed = _run(pid, status="failed", summary={"error": "boom"}, days_ago=3)
    with portal_db.get_session() as session:  # queued / running: never charted
        session.add(ScanRun(project_id=pid, trigger="manual", status="queued"))
    body = _overview(quiet.client)
    assert body["coverage"]["points"] == [
        {
            "run_id": imported,
            "at": _stamp(9),
            "commits": 10,
            "described": 0,
            "described_pct": 0.0,
            "rationale_cards": 0,
        },
        {
            "run_id": full,
            "at": _stamp(8),
            "commits": 10,
            "described": 4,
            "described_pct": 40.0,
            "rationale_cards": 2,
        },
        {
            "run_id": hooked,
            "at": _stamp(7),
            "commits": 12,
            "described": 4,
            "described_pct": 33.3,
            "rationale_cards": 0,
        },
    ]
    assert [(e["run_id"], e["kind"]) for e in body["events"]] == [
        (imported, "first_scan"),
        (full, "full_scan"),
        (stopped, "budget_stop"),
        (described, "describe"),
        (cloned, "import"),
        (failed, "failed"),
    ]
    assert body["events"][0]["at"] == _stamp(9)
    assert body["last_failure"] == {
        "run_id": failed,
        "at": _stamp(3),
        "message": "boom",
    }
    # A newer interruption is the last failure; an ok run after it clears it.
    interrupted = _run(pid, status="interrupted", days_ago=2)
    assert _overview(quiet.client)["last_failure"] == {
        "run_id": interrupted,
        "at": _stamp(2),
        "message": "The scan was interrupted.",
    }
    _run(pid, trigger="hook", days_ago=1)
    assert _overview(quiet.client)["last_failure"] is None


def test_a_github_only_run_is_not_a_failure_or_a_scan(quiet: SimpleNamespace) -> None:
    """Plan 84, decision R7 (criterion 16)."""
    pid = quiet.project_id
    _run(pid, trigger="manual", days_ago=5)
    # A failed GitHub-only run after an ok scan: no "last failure", no marker.
    _run(
        pid, trigger="forge", status="failed", summary={"error": "offline"}, days_ago=4
    )
    body = _overview(quiet.client)
    assert body["last_failure"] is None
    assert body["events"] == []

    # A failed scan stays the last failure after an ok GitHub-only run.
    failed = _run(
        pid, trigger="hook", status="failed", summary={"error": "boom"}, days_ago=3
    )
    _run(pid, trigger="forge", days_ago=2)
    assert _overview(quiet.client)["last_failure"] == {
        "run_id": failed,
        "at": _stamp(3),
        "message": "boom",
    }
    _run(pid, trigger="hook", days_ago=1)
    assert _overview(quiet.client)["last_failure"] is None


def test_coverage_points_are_thinned_to_120(quiet: SimpleNamespace) -> None:
    pid = quiet.project_id
    with portal_db.get_session() as session:
        # Only these runs (not the first Initialize's own scan).
        session.exec(delete(ScanRun).where(ScanRun.project_id == pid))
        runs = [
            ScanRun(
                project_id=pid,
                trigger="hook",
                analyze=False,
                status="ok",
                finished_at=_stamp(100, minutes=n),
                summary=json.dumps(_coverage(300, n, _stamp(100, minutes=n))),
            )
            for n in range(300)
        ]
        session.add_all(runs)
        session.flush()
        ids = [run.id for run in runs]
    points = _overview(quiet.client)["coverage"]["points"]
    assert len(points) == 120
    assert points[0]["run_id"] == ids[0] and points[-1]["run_id"] == ids[-1]
    assert [p["run_id"] for p in points] == sorted({p["run_id"] for p in points})


# ---------------------------------------------------------------------------
# Usage and agent activity
# ---------------------------------------------------------------------------


def test_usage_and_agent_activity(local: SimpleNamespace) -> None:
    w = local
    _usage_event(w, source="mcp", cost="0.25")
    _usage_event(w, source="explorer", cost="1.00")
    _usage_event(w, source="mcp", cost="0.50", days_ago=40)  # outside 30 days
    three = (TODAY - timedelta(days=3)).isoformat()
    _calls(w, three, "whygraph_evidence_for", 5)
    _calls(w, three, "whygraph_commit", 1)
    _calls(w, (TODAY - timedelta(days=40)).isoformat(), "whygraph_issue", 7)
    w.state.agent_calls.add(
        org_id=w.org_id,
        project_id=w.project_id,
        source="mcp",
        user_id=w.user_id,
        connection_id=None,
        kind="whygraph_commit",
    )
    body = _overview(w.client)
    agents = body["agents"]
    by_day = {d["day"]: d for d in agents["days"]}
    assert by_day[three] == {"day": three, "mcp": 6, "agent": 0}
    assert by_day[TODAY.isoformat()] == {"day": TODAY.isoformat(), "mcp": 1, "agent": 0}
    assert sum(d["mcp"] + d["agent"] for d in agents["days"]) == 7
    assert agents["total_calls"] == 7
    none = {"errors": 0, "internal_errors": 0, "mean_ms": None}
    assert agents["by_kind"] == [
        {"kind": "whygraph_evidence_for", "calls": 5, **none},
        {"kind": "whygraph_commit", "calls": 2, **none},
    ]
    assert (agents["errors"], agents["internal_errors"]) == (0, 0)
    assert agents["last_call_day"] == TODAY.isoformat()
    assert (agents["llm_calls"], agents["llm_cost_usd"]) == (1, 0.25)
    usage = body["usage"]
    assert usage["month"] == TODAY.strftime("%Y-%m")
    # This month's ledger, every source (the 40-day-old row is last month's).
    assert usage["by_task"] == [{"task": "analyze", "calls": 2, "cost_usd": 1.25}]


def test_agent_rows_carry_errors_and_mean_latency(local: SimpleNamespace) -> None:
    w = local
    day = (TODAY - timedelta(days=1)).isoformat()
    # An old row (no duration), a timed row, and a flushed-plus-pending mix.
    _calls(w, (TODAY - timedelta(days=2)).isoformat(), "whygraph_commit", 10)
    _calls(w, day, "whygraph_commit", 4, errors=1, internal_errors=1, duration_ms=400)
    _calls(w, day, "v1:evidence", 3)
    _calls(w, day, "find_changes", 2, source="chat", errors=2, duration_ms=50)
    w.state.agent_calls.add(
        org_id=w.org_id,
        project_id=w.project_id,
        source="mcp",
        user_id=w.user_id,
        connection_id=None,
        kind="whygraph_commit",
        outcome="error",
        duration_ms=100,
    )
    agents = _overview(w.client)["agents"]
    by_kind = {e["kind"]: e for e in agents["by_kind"]}
    # 10 old + 4 flushed + 1 pending calls; the mean covers only timed rows.
    assert by_kind["whygraph_commit"] == {
        "kind": "whygraph_commit",
        "calls": 15,
        "errors": 2,
        "internal_errors": 1,
        "mean_ms": 100,  # (400 + 100) / (4 + 1)
    }
    assert by_kind["v1:evidence"] == {
        "kind": "v1:evidence",
        "calls": 3,
        "errors": None,
        "internal_errors": None,
        "mean_ms": None,
    }
    assert (agents["errors"], agents["internal_errors"]) == (2, 1)
    assert agents["chat_tools"]["by_kind"] == [
        {
            "kind": "find_changes",
            "calls": 2,
            "errors": 2,
            "internal_errors": 0,
            "mean_ms": 25,
        }
    ]
    assert agents["chat_tools"]["errors"] == 2


def test_block_error_totals_cover_kinds_beyond_the_top_eight(
    local: SimpleNamespace,
) -> None:
    w = local
    day = (TODAY - timedelta(days=1)).isoformat()
    for n in range(9):
        _calls(w, day, f"tool_{n}", 10 - n)
    _calls(w, day, "rare_tool", 1, internal_errors=1)
    agents = _overview(w.client)["agents"]
    assert "rare_tool" not in {e["kind"] for e in agents["by_kind"]}
    assert len(agents["by_kind"]) == 8
    assert agents["internal_errors"] == 1


def test_chat_tool_rows_appear_only_in_chat_tools(local: SimpleNamespace) -> None:
    w = local
    day = (TODAY - timedelta(days=2)).isoformat()
    _calls(w, day, "find_changes", 4, source="chat")
    _calls(w, day, "get_commit", 2, source="chat")
    _calls(w, day, "whygraph_commit", 1)
    w.state.agent_calls.add(
        org_id=w.org_id,
        project_id=w.project_id,
        source="chat",
        user_id=None,
        connection_id=None,
        kind="find_changes",
    )
    agents = _overview(w.client)["agents"]
    none = {"errors": 0, "internal_errors": 0, "mean_ms": None}
    assert agents["chat_tools"] == {
        "total_calls": 7,
        "errors": 0,
        "internal_errors": 0,
        "by_kind": [
            {"kind": "find_changes", "calls": 5, **none},
            {"kind": "get_commit", "calls": 2, **none},
        ],
    }
    assert agents["total_calls"] == 1
    assert agents["by_kind"] == [{"kind": "whygraph_commit", "calls": 1, **none}]
    assert agents["last_call_day"] == day
    assert sum(d["mcp"] + d["agent"] for d in agents["days"]) == 1
    assert agents["people"] is None


def test_last_call_day_ignores_chat_rows(local: SimpleNamespace) -> None:
    w = local
    _calls(w, TODAY.isoformat(), "find_changes", 1, source="chat")
    assert _overview(w.client)["agents"]["last_call_day"] is None


# ---------------------------------------------------------------------------
# Production: people and connections by action
# ---------------------------------------------------------------------------


def _prod_overview(w: V1World, user: str) -> dict:
    w.client.cookies.clear()
    signed_in(w.client, w.ids[user])
    try:
        return _overview(w.client, prefix=at("acme"), slug="api")
    finally:
        w.client.cookies.clear()


def test_production_people_and_connections_by_action(v1: V1World) -> None:
    cy_token = _mint(v1.ids["cy"], v1.project_id, name="cys-box")
    assert call(v1, "GET", "/overview").status_code == 200
    assert call(v1, "GET", "/overview").status_code == 200
    assert call(v1, "GET", "/prs/1", token=cy_token).status_code == 404
    v1.state.agent_calls.flush()

    owner = _prod_overview(v1, "ben")
    agents = owner["agents"]
    today = TODAY.isoformat()
    assert agents["days"][-1] == {"day": today, "mcp": 0, "agent": 3}
    assert agents["people"] == [
        {"label": "laptop (Ben)", "calls": 2, "last_day": today},
        {"label": "cys-box (Cy)", "calls": 1, "last_day": today},
    ]
    assert sorted(
        (c["client_name"], c["user_label"]) for c in agents["connections"]
    ) == [
        ("cys-box", "Cy (@cy)"),
        ("laptop", "Ben (@ben)"),
    ]
    assert owner["usage"] is not None and agents["llm_cost_usd"] == 0.0

    # A contributor reads the activity, never who or what it cost.
    member = _prod_overview(v1, "cy")
    assert member["agents"]["total_calls"] == 3
    assert member["agents"]["people"] is None
    assert member["agents"]["connections"] is None
    assert member["agents"]["llm_cost_usd"] is None
    assert member["usage"] is None

    # A removed member's calls stay, under one label; a deleted token's
    # calls fall back to the person.
    with portal_db.get_session() as session:
        session.execute(
            delete(Membership).where(
                Membership.org_id == v1.org_id, Membership.user_id == v1.ids["cy"]
            )
        )
        session.execute(
            delete(ConnectionToken).where(ConnectionToken.user_id == v1.ids["ben"])
        )
    people = _prod_overview(v1, "ben")["agents"]["people"]
    assert people == [
        {"label": "Ben (@ben)", "calls": 2, "last_day": today},
        {"label": "Removed member", "calls": 1, "last_day": today},
    ]


def test_an_overview_of_another_orgs_project_is_not_found(v1: V1World) -> None:
    v1.client.cookies.clear()
    signed_in(v1.client, v1.ids["ben"])
    response = v1.client.get(at("acme") + "/api/projects/nope/overview")
    assert response.status_code == 404
    v1.client.cookies.clear()
