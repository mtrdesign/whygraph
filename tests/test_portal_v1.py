"""The platform's ``/api/v1`` data routes and the org limits (M2e plan section 4.5).

Layer 1 of the testing plan: a real production portal (``prod_portal``), raw
bearer headers, and the ``api`` project of org ``acme`` over a **real** git
repository whose WhyGraph DB is filled by a **real** ``GitCrawler`` run - so
``/evidence``, ``/rationale`` and ``/history`` answer from genuine blame and
genuine commit rows. Layer 4 (cross-mode evidence in one process) rides along
in :func:`test_v1_evidence_after_uncommitted_edit_matches_local_project`: the
local side's ``collect_evidence`` and the route's ``evidence_from_hunks`` run
against the same repository in the same process.

Only the LLM is stubbed (``RationaleGenerator`` / the description backfill),
the way ``tests/test_mcp_rationale.py`` and ``tests/test_analyze_backfill.py``
do.
"""

# ruff: noqa: F811 -- pytest fixtures (`env`, `production_env`) are imported

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from rich.progress import Progress
from sqlmodel import select

from test_portal_app import (  # noqa: F401 -- fixtures
    GITHUB_FAKE_URL,
    V1_ROUTES,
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
from whygraph.analyze import AnalyzeError, Item, ItemRef, Rationale
from whygraph.api_v1 import (
    EvidenceReplyOut,
    NoteOut,
    NoteProposeOut,
    NotesForOut,
    PlanOut,
    PlanSectionOut,
    PlansForOut,
    RationaleOut,
    StatusOut,
    hunk_in_from_blame,
)
from whygraph.core.context import use_project
from whygraph.db import get_session
from whygraph.db.models import Commit, Plan, PlanLink
from whygraph.db.models.project_note import ProjectNote
from whygraph.mcp import notes as notes_mod
from whygraph.mcp import plans as plans_mod
from whygraph.mcp import rationale as rationale_mod
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.evidence import collect_evidence
from whygraph.mcp.rationale import NoEvidenceError
from whygraph.mcp import targets as targets_mod
from whygraph.mcp.targets import Target
from whygraph.portal import connections
from whygraph.portal import db as portal_db
from whygraph.portal import orgs
from whygraph.portal import policy, v1_routes
from whygraph.portal.config_layers import load_layer, save_layer
from whygraph.portal.models import (
    ConnectionToken,
    Membership,
    Organization,
    Project,
    User,
)
from whygraph.portal.v1_routes import GIT_BUDGET, MAX_BODY_BYTES, org_limit
from whygraph.scan.git_crawler import GitCrawler
from whygraph.services.git import GitError, Repository
from whygraph.services.llm import LlmError

from test_mcp_rationale_jobs import _gated_generator, _recorded

SLUG = "api"
ORG = "acme"
ZERO_SHA = "0" * 40


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


@dataclass
class V1World:
    """A production portal with one crawled project and one bearer token."""

    client: TestClient
    root: Path
    org_id: int
    project_id: int
    ids: dict[str, int] = field(default_factory=dict)
    token: str = ""

    @property
    def state(self):  # noqa: ANN201
        return self.client.app.state.portal

    def ctx(self):
        """A manual context over the project's own DB paths (in-process reads)."""
        return manual_ctx(self.root, slug=SLUG, org=ORG)


def _git(root: Path, *args: str, when: str | None = None) -> str:
    env = dict(os.environ)
    if when is not None:
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout


def make_dated_repo(parent: Path, name: str = SLUG) -> Path:
    """``make_repo``'s two-commit ``sample.py``, at **fixed** commit dates.

    The dates (and so the SHAs) are constant, which keeps the area-history
    ordering - and the recorded ``/api/v1`` fixtures - deterministic;
    ``make_repo`` stamps "now", so two commits can share a second and the
    tie's order is then the database's whim.
    """
    root = parent / name
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "tester@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "sample.py").write_text("line one\nline two\n")
    _git(root, "add", "sample.py")
    _git(root, "commit", "-q", "-m", "first commit", when="2026-01-01T00:00:00+00:00")
    (root / "sample.py").write_text("line one\nline two\nline three\n")
    _git(root, "add", "sample.py")
    _git(root, "commit", "-q", "-m", "second commit", when="2026-01-02T00:00:00+00:00")
    return Path(os.path.realpath(root))


def _mint(user_id: int, project_id: int, name: str = "laptop") -> str:
    with portal_db.get_session() as session:
        return connections.issue(
            session,
            user=session.get(User, user_id),
            project=session.get(Project, project_id),
            client_name=name,
        )


@pytest.fixture
def v1(production_env: Any, tmp_path: Path) -> Iterator[V1World]:
    """Ada claims the instance; Ben owns ``acme``, which holds ``api``.

    ``api``'s root is a real two-commit repository with a seeded CodeGraph
    index (``sample.fn`` at ``sample.py`` lines 1-3) and a WhyGraph DB filled
    by a real ``GitCrawler`` run. Cy is a member and Fay
    an admin, so the owner-only org settings can be checked.
    """
    root = make_dated_repo(tmp_path / "roots")
    with prod_portal() as client:
        claim_instance(client)
        client.cookies.clear()
        ids: dict[str, int] = {}
        with portal_db.get_session() as session:
            for n, login in enumerate(("ben", "cy", "fay")):
                user = User(
                    display_name=login.title(),
                    github_id=6100 + n,
                    github_login=login,
                )
                session.add(user)
                session.flush()
                ids[login] = user.id
            org_id = orgs.create_org(session, slug=ORG, name="Acme").id
            for login, role in (("ben", "owner"), ("cy", "member"), ("fay", "admin")):
                orgs.add_member(session, org_id=org_id, user_id=ids[login], role=role)
        project_id = _insert_project(
            org_id,
            SLUG,
            "Api project",
            root,
            ids["ben"],
            github=(70, 7000),
            remote_url=f"{GITHUB_FAKE_URL}/{ORG}/{SLUG}",
            default_branch="main",
        )
        seed_codegraph(root)
        world = V1World(client, root, org_id, project_id, ids)
        with use_project(world.ctx()):
            GitCrawler(Progress(), repository=Repository(root)).run()
        world.token = _mint(ids["ben"], project_id)
        yield world


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def call(
    w: V1World,
    method: str,
    tail: str = "",
    *,
    token: str | None = None,
    org: str = ORG,
    slug: str = SLUG,
    **kwargs: Any,
) -> httpx.Response:
    """One ``/api/v1`` request with a bearer header and no cookie."""
    w.client.cookies.clear()
    raw = w.token if token is None else token
    headers = {"Authorization": f"Bearer {raw}"} if raw else {}
    return w.client.request(
        method, f"{at(org)}/api/v1/projects/{slug}{tail}", headers=headers, **kwargs
    )


def target_body(
    path: str = "sample.py",
    start: int = 1,
    end: int = 3,
    name: str | None = None,
) -> dict:
    body = {"path": path, "line_start": start, "line_end": end}
    if name is not None:
        body["qualified_name"] = name
    return body


def hunks_of(w: V1World, start: int = 1, end: int = 3) -> list[dict]:
    """The committed blame hunks of the repository's own working tree, on the wire."""
    with use_project(w.ctx()):
        blamed = Repository(w.root).blame("sample.py", start, end)
    return [
        hunk_in_from_blame(hunk).model_dump()
        for hunk in blamed
        if set(hunk.sha) != {"0"}
    ]


def _target(start: int, end: int, name: str | None = None) -> Target:
    """The in-process :class:`Target` the route's body would build."""
    return Target(path="sample.py", line_start=start, line_end=end, qualified_name=name)


def labels(items: Sequence[dict]) -> list[tuple[str, str]]:
    return [(item["commit"]["sha"], item["source"]) for item in items]


CONSTRAINTS = (
    Item(
        "keep it small",
        "quoted",
        (
            ItemRef("commit", "c" * 40),
            ItemRef("pr", "7", "https://github.com/acme/api/pull/7"),
        ),
        quote="keep it small",
    ),
    Item("no network in the hot path", "inferred"),
)
"""The stub card's constraints: one quoted with two refs, one inferred."""

RISKS = (Item("callers pass bytes", "cited", (ItemRef("issue", "3"),)),)
"""The stub card's risks: one cited."""


class _Generator:
    """Stub :class:`~whygraph.analyze.RationaleGenerator`; counts generations."""

    calls = 0
    threads: list[dict] = []
    """The review-thread arguments of each generation (plan 62 section 4.9)."""

    @classmethod
    def from_config(cls, config: object) -> _Generator:
        return cls()

    def generate(  # noqa: ANN001
        self,
        evidence,
        *,
        symbol_context=None,
        subject=None,
        paths=None,
        file_lines=None,
        target_range=None,
        **_,
    ) -> Rationale:
        type(self).calls += 1
        type(self).threads.append(
            {"paths": paths, "file_lines": file_lines, "target_range": target_range}
        )
        return Rationale(
            purpose="Holds the sample lines.",
            why="Two commits built it up.",
            constraints=CONSTRAINTS,
            tradeoffs=(),
            risks=RISKS,
            model="fake-1",
            provider="fake",
        )


@pytest.fixture
def generator(monkeypatch: pytest.MonkeyPatch) -> type[_Generator]:
    """``RationaleGenerator`` stubbed; ``generator.calls`` counts generations."""
    _Generator.calls = 0
    _Generator.threads = []
    monkeypatch.setattr(rationale_mod, "RationaleGenerator", _Generator)
    # A configured, reachable provider: the key pre-check is its own test.
    monkeypatch.setattr(v1_routes, "_missing_key", lambda *a, **k: None)
    return _Generator


def set_defaults(w: V1World, config: dict, *, who: str = "ben") -> httpx.Response:
    """``PUT /api/portal/defaults`` as ``who`` (the org layer)."""
    w.client.cookies.clear()
    signed_in(w.client, w.ids[who])
    response = w.client.put(f"{at(ORG)}/api/portal/defaults", json={"config": config})
    w.client.cookies.clear()
    return response


# ---------------------------------------------------------------------------
# Evidence (plan section 4.5, 5.3 "v1 data")
# ---------------------------------------------------------------------------


def test_v1_evidence_matches_local_evidence(v1: V1World) -> None:
    """The route's bundle equals what ``collect_evidence`` builds locally."""
    with use_project(v1.ctx()):
        local = collect_evidence(_target(1, 3))
    assert local, "the crawled repo must yield evidence"

    response = call(
        v1, "POST", "/evidence", json={"target": target_body(), "hunks": hunks_of(v1)}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    reply = EvidenceReplyOut.model_validate(body)
    assert labels(body["evidence"]) == [(e.commit.sha, e.source) for e in local]
    assert reply.unknown_shas == []
    assert StatusOut.model_validate(body["project"]).slug == SLUG


def test_v1_evidence_after_uncommitted_edit_matches_local_project(
    v1: V1World,
) -> None:
    """Layer 4: an uncommitted edit changes neither side's answer.

    The developer's blame of a dirty working tree yields one uncommitted hunk
    (dropped before the request) plus the pushed ones; the platform answers
    from the pushed hunks alone and matches the local collector.
    """
    (v1.root / "sample.py").write_text("line one\nline two\nline three\nedited\n")
    with use_project(v1.ctx()):
        blamed = Repository(v1.root).blame("sample.py", 1, 4)
        local = collect_evidence(_target(1, 4))
    assert any(set(hunk.sha) == {"0"} for hunk in blamed), "the edit is uncommitted"

    pushed = [
        hunk_in_from_blame(hunk).model_dump()
        for hunk in blamed
        if set(hunk.sha) != {"0"}
    ]
    response = call(
        v1,
        "POST",
        "/evidence",
        json={"target": target_body(end=4), "hunks": pushed},
    )
    assert response.status_code == 200, response.text
    assert labels(response.json()["evidence"]) == [
        (e.commit.sha, e.source) for e in local
    ]


def test_v1_evidence_reports_unknown_shas(v1: V1World) -> None:
    """A pushed SHA the platform has never scanned comes back labelled."""
    unknown = "b" * 40
    response = call(
        v1,
        "POST",
        "/evidence",
        json={
            "target": target_body(),
            "hunks": [
                {
                    "sha": unknown,
                    "origins": [{"path": "sample.py", "start": 1, "end": 1}],
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["unknown_shas"] == [unknown]


@pytest.mark.parametrize(
    ("field_path", "value"),
    [
        ("sha", "--upload-pack=touch"),
        ("sha", ZERO_SHA),
        ("sha", "HEAD"),
        ("sha", "A" * 40),
        ("path", "-o/tmp/pwn"),
        ("path", "/etc/passwd"),
        ("path", "../outside.py"),
        ("path", "ok\nnewline"),
    ],
)
def test_v1_rejects_option_like_sha_and_path(
    v1: V1World, field_path: str, value: str
) -> None:
    """Nothing option-like reaches ``git blame``'s argv (mutation #11)."""
    origin = {"path": "sample.py", "start": 1, "end": 1}
    hunk: dict[str, Any] = {"sha": "a" * 40, "origins": [origin]}
    if field_path == "sha":
        hunk["sha"] = value
    else:
        origin["path"] = value
    response = call(
        v1, "POST", "/evidence", json={"target": target_body(), "hunks": [hunk]}
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "bad_request"
    assert value not in response.text


@pytest.mark.parametrize("sha", ["--help", "nothex", "a" * 39, ZERO_SHA])
def test_v1_commit_resource_rejects_an_unsafe_sha(v1: V1World, sha: str) -> None:
    response = call(v1, "GET", f"/commits/{sha}")
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "bad_request"


@pytest.mark.parametrize("path", ["-o/tmp/pwn", "/etc/passwd", "../outside.py"])
def test_v1_history_rejects_an_unsafe_path(v1: V1World, path: str) -> None:
    response = call(v1, "GET", "/history", params={"path": path})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "bad_request"


def test_v1_hides_git_stderr(v1: V1World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``GitError`` becomes ``422 bad_hunk`` - never git's own words."""
    leak = "fatal: bad object deadbeef\nhint: /srv/clones/acme/api/.git"

    def boom(*args: Any, **kwargs: Any):
        raise GitError(leak)

    monkeypatch.setattr(v1_routes, "evidence_from_hunks", boom)
    response = call(
        v1, "POST", "/evidence", json={"target": target_body(), "hunks": hunks_of(v1)}
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "bad_hunk"
    assert "fatal" not in response.text and "/srv/clones" not in response.text


def test_v1_git_budget(
    v1: V1World, generator: type[_Generator], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every heavy route caps the blame calls one request may make."""
    assert GIT_BUDGET == 50
    seen: list[dict] = []

    def spy(repo, target, hunks, **kwargs: Any):  # noqa: ANN001
        seen.append(kwargs)
        return real(repo, target, hunks, **kwargs)

    real = v1_routes.evidence_from_hunks
    monkeypatch.setattr(v1_routes, "evidence_from_hunks", spy)
    assert (
        call(
            v1,
            "POST",
            "/evidence",
            json={"target": target_body(), "hunks": hunks_of(v1)},
        ).status_code
        == 200
    )
    assert (
        call(
            v1,
            "POST",
            "/rationale",
            json={"target": target_body(), "hunks": hunks_of(v1)},
        ).status_code
        == 200
    )
    assert len(seen) == 2
    assert seen and all(kwargs["git_budget"] == GIT_BUDGET for kwargs in seen)


def test_v1_body_too_large(v1: V1World) -> None:
    """A body past the cap is refused before it is parsed."""
    filler = "x" * (MAX_BODY_BYTES + 1)
    v1.client.cookies.clear()
    response = v1.client.post(
        f"{at(ORG)}/api/v1/projects/{SLUG}/evidence",
        content=json.dumps({"target": target_body(), "note": filler}),
        headers={
            "Authorization": f"Bearer {v1.token}",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 413, response.text
    assert response.json()["code"] == "body_too_large"


# ---------------------------------------------------------------------------
# Rationale
# ---------------------------------------------------------------------------


def test_rationale_keyed_by_platform_symbol_range(
    v1: V1World, generator: type[_Generator]
) -> None:
    """A known symbol is answered at the platform's own indexed range."""
    response = call(
        v1,
        "POST",
        "/rationale",
        json={
            "target": target_body(start=100, end=120, name="sample.fn"),
            "hunks": [],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    card = RationaleOut.model_validate(body)
    assert (card.target.path, card.target.line_start, card.target.line_end) == (
        "sample.py",
        1,
        3,
    )
    assert card.target.qualified_name == "sample.fn"
    assert card.evidence_count.commits > 0
    assert generator.calls == 1
    assert StatusOut.model_validate(body["project"]).slug == SLUG
    # Each item travels as an object with its source (plan 54 D5).
    assert body["constraints"] == [item.as_dict() for item in CONSTRAINTS]
    assert body["risks"] == [item.as_dict() for item in RISKS]
    assert [item.basis for item in card.constraints] == ["quoted", "inferred"]


def test_rationale_cache_shared_across_working_trees(
    v1: V1World, generator: type[_Generator]
) -> None:
    """Two checkouts' different ranges share one cache row (plan section 0.1 #3)."""
    first = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(start=1, end=3, name="sample.fn"), "hunks": []},
    )
    second = call(
        v1,
        "POST",
        "/rationale",
        json={
            "target": target_body(start=40, end=44, name="sample.fn"),
            "hunks": [],
        },
    )
    assert (first.status_code, second.status_code) == (200, 200), second.text
    assert generator.calls == 1
    assert first.json()["cached_at"] == second.json()["cached_at"]
    # The cache hit serves the same items, sources and all.
    assert second.json()["constraints"] == [item.as_dict() for item in CONSTRAINTS]
    assert second.json()["risks"] == first.json()["risks"]


def test_rationale_symbol_in_several_files_is_answered_for_the_sent_path(
    v1: V1World, generator: type[_Generator]
) -> None:
    """A linked portal narrows a name by its file; the platform keeps that file."""
    import sqlite3

    db = v1.root / ".codegraph" / "codegraph.db"
    with sqlite3.connect(db) as conn:
        # The other file's row first, so a lookup by name alone picks it.
        row = conn.execute("SELECT * FROM nodes WHERE id = 'n_fn'").fetchone()
        conn.execute("DELETE FROM nodes WHERE id = 'n_fn'")
        conn.execute(
            "INSERT INTO nodes (id, kind, name, qualified_name, file_path, "
            "language, start_line, end_line) VALUES "
            "('n_other', 'function', 'fn', 'sample.fn', 'other.py', 'python', 7, 9)"
        )
        conn.execute(f"INSERT INTO nodes VALUES ({','.join('?' * len(row))})", row)
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(start=40, end=44, name="sample.fn"), "hunks": []},
    )
    assert response.status_code == 200, response.text
    card = RationaleOut.model_validate(response.json())
    assert (card.target.path, card.target.line_start, card.target.line_end) == (
        "sample.py",
        1,
        3,
    )


def test_rationale_depth_inputs_resolve_with_the_platform_projects_settings(
    v1: V1World, generator: type[_Generator]
) -> None:
    """Plan 62 section 14.4: `intent`, `depth` and `cached_only` reach the card."""
    target = target_body(name="sample.fn")
    miss = call(v1, "POST", "/rationale", json={"target": target, "intent": "review"})
    assert miss.status_code == 200, miss.text
    assert RationaleOut.model_validate(miss.json()).status == "not_cached"
    assert set(miss.json()) == {"status", "target", "project"}
    assert generator.calls == 0

    low = call(v1, "POST", "/rationale", json={"target": target, "depth": "low"})
    assert low.status_code == 200, low.text
    card = RationaleOut.model_validate(low.json())
    assert card.depth is not None
    assert (card.depth.requested, card.depth.resolved) == ("low", "low")
    assert generator.calls == 1

    # A review accepts any cached depth; an explicit cached_only=false too.
    again = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target, "intent": "review", "cached_only": False},
    )
    assert again.status_code == 200, again.text
    assert again.json()["depth"]["resolved"] == "low"
    assert generator.calls == 1

    # Not offered (R49), and strict: refused, never coerced.
    for bad in (
        {"depth": "high"},
        {"depth": "xhigh"},
        {"cached_only": "true"},
        {"intent": "guess"},
    ):
        refused = call(v1, "POST", "/rationale", json={"target": target, **bad})
        assert refused.status_code == 422, refused.text

    status = call(v1, "GET", "")
    assert status.status_code == 200, status.text
    assert (
        status.json()["rationale_depth"],
        status.json()["rationale_max_depth"],
    ) == ("auto", "medium")


def test_rationale_without_a_symbol_uses_the_requested_range(
    v1: V1World, generator: type[_Generator]
) -> None:
    """An unindexed name falls back to the hunks over the request's range."""
    response = call(
        v1,
        "POST",
        "/rationale",
        json={
            "target": target_body(name="nosuch.symbol"),
            "hunks": hunks_of(v1),
        },
    )
    assert response.status_code == 200, response.text
    card = RationaleOut.model_validate(response.json())
    assert (card.target.line_start, card.target.line_end) == (1, 3)
    assert generator.calls == 1


def test_rationale_for_an_indexed_symbol_checks_threads_on_the_clone(
    v1: V1World, generator: type[_Generator]
) -> None:
    """The platform's own range and blame: review threads are scoped to its clone."""
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(start=100, end=120, name="sample.fn"), "hunks": []},
    )
    assert response.status_code == 200, response.text
    (inputs,) = generator.threads
    assert "sample.py" in inputs["paths"]
    assert inputs["file_lines"] is not None and len(inputs["file_lines"]) >= 3
    assert inputs["target_range"] == (1, 3)


def test_rationale_for_an_explicit_range_renders_no_threads(
    v1: V1World, generator: type[_Generator]
) -> None:
    """The requester's working-tree numbers: no scope, so no threads (fail closed)."""
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="nosuch.symbol"), "hunks": hunks_of(v1)},
    )
    assert response.status_code == 200, response.text
    assert generator.threads == [
        {"paths": None, "file_lines": None, "target_range": None}
    ]


def test_rationale_without_evidence_is_404(
    v1: V1World, generator: type[_Generator]
) -> None:
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(path="never/seen.py"), "hunks": []},
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "no_evidence"
    assert generator.calls == 0


def test_rationale_without_a_configured_key_is_409(v1: V1World) -> None:
    """A cache miss with no provider key is refused before any LLM call."""
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="sample.fn"), "hunks": []},
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "no_llm_key"
    assert v1.state.agent_budget.check(f"card:{v1.org_id}", limit=1) is None


@pytest.mark.parametrize(
    ("raised", "status", "code"),
    [
        (lambda: NoEvidenceError("none"), 404, "no_evidence"),
        (lambda: LlmError("the provider said no"), 409, "no_llm_key"),
        (lambda: AnalyzeError("unparseable card"), 409, "no_llm_key"),
        (lambda: GitError("fatal: bad object"), 422, "bad_hunk"),
        (
            lambda: WhyGraphError("bad thing with ghp_0123456789abcdef"),
            422,
            "bad_request",
        ),
    ],
)
def test_v1_error_mapping(
    v1: V1World,
    monkeypatch: pytest.MonkeyPatch,
    raised,  # noqa: ANN001
    status: int,
    code: str,
) -> None:
    """Every refusal the evidence / rationale code can raise has one envelope."""

    def boom(*args: Any, **kwargs: Any):
        raise raised()

    monkeypatch.setattr(v1_routes, "collect_evidence", boom)
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="sample.fn"), "hunks": []},
    )
    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    assert "0123456789abcdef" not in response.text


def test_v1_llm_failure_without_a_missing_key_is_503(
    v1: V1World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a key configured, a provider failure is ``503 llm_unavailable``."""

    def boom(*args: Any, **kwargs: Any):
        raise LlmError("rate limited")

    monkeypatch.setattr(v1_routes, "collect_evidence", boom)
    monkeypatch.setattr(v1_routes, "_missing_key", lambda *a, **k: None)
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="sample.fn"), "hunks": []},
    )
    assert response.status_code == 503, response.text
    assert response.json()["code"] == "llm_unavailable"


# ---------------------------------------------------------------------------
# The org budgets (plan section 0.1 #7)
# ---------------------------------------------------------------------------


def test_rationale_throttled_per_org(v1: V1World, generator: type[_Generator]) -> None:
    """One generation an hour: the second uncached card is refused, cached ones stay."""
    assert (
        set_defaults(v1, {"rationale": {"agent_generations_per_hour": 1}}).status_code
        == 200
    )

    first = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="sample.fn"), "hunks": []},
    )
    assert first.status_code == 200, first.text

    second = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(start=2, end=3), "hunks": hunks_of(v1, 2, 3)},
    )
    assert second.status_code == 429, second.text
    assert second.json()["code"] == "generation_limited"
    assert int(second.headers["Retry-After"]) >= 1
    assert generator.calls == 1

    cached = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="sample.fn"), "hunks": []},
    )
    assert cached.status_code == 200, cached.text
    assert generator.calls == 1


def test_rationale_generation_disabled_at_zero(
    v1: V1World, generator: type[_Generator]
) -> None:
    """``0`` serves cached cards only (``403 generation_disabled``)."""
    assert (
        set_defaults(v1, {"rationale": {"agent_generations_per_hour": 0}}).status_code
        == 200
    )
    response = call(
        v1,
        "POST",
        "/rationale",
        json={"target": target_body(name="sample.fn"), "hunks": []},
    )
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "generation_disabled"
    assert generator.calls == 0


def _card_call(v1: V1World, start: int, token: str | None = None) -> httpx.Response:
    return call(
        v1,
        "POST",
        "/rationale",
        token=token,
        json={
            "target": target_body(start=start, end=start + 1),
            "hunks": hunks_of(v1, start, start + 1),
        },
    )


def test_member_cap_refuses_without_consuming_the_org_counter(
    v1: V1World, generator: type[_Generator]
) -> None:
    """The member cap refuses with scope member; the org counter is not charged."""
    config = {
        "rationale": {
            "agent_generations_per_hour": 100,
            "agent_generations_per_member_per_hour": 1,
        }
    }
    assert set_defaults(v1, config).status_code == 200
    assert _card_call(v1, 1).status_code == 200
    refused = _card_call(v1, 2)
    assert refused.status_code == 429, refused.text
    assert refused.json()["code"] == "generation_limited"
    assert refused.json()["scope"] == "member"
    assert int(refused.headers["Retry-After"]) >= 1
    org_key = f"card:{v1.org_id}"
    assert v1.state.agent_budget.check(org_key, limit=1) is not None
    assert v1.state.agent_budget.check(org_key, limit=2) is None
    # Another member has a counter of their own.
    cy = _mint(v1.ids["cy"], v1.project_id)
    assert _card_call(v1, 2, token=cy).status_code == 200


def test_org_cap_refuses_every_member(v1: V1World, generator: type[_Generator]) -> None:
    """The org ceiling binds everyone, with scope org."""
    config = {"rationale": {"agent_generations_per_hour": 1}}
    assert set_defaults(v1, config).status_code == 200
    assert _card_call(v1, 1).status_code == 200
    cy = _mint(v1.ids["cy"], v1.project_id)
    refused = _card_call(v1, 2, token=cy)
    assert refused.status_code == 429, refused.text
    assert refused.json()["scope"] == "org"


def test_member_limit_zero_disables_generation(
    v1: V1World, generator: type[_Generator]
) -> None:
    """A member limit of ``0`` answers ``403 generation_disabled`` (scope member)."""
    config = {"rationale": {"agent_generations_per_member_per_hour": 0}}
    assert set_defaults(v1, config).status_code == 200
    response = _card_call(v1, 1)
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "generation_disabled"
    assert response.json()["scope"] == "member"
    assert generator.calls == 0


def test_member_description_cap_stops_the_backfill(
    v1: V1World, described: list[str]
) -> None:
    """The member's description cap stops the backfill (no error answer)."""
    config = {"analyze": {"agent_descriptions_per_member_per_hour": 1}}
    assert set_defaults(v1, config).status_code == 200
    body = {"target": target_body(), "hunks": hunks_of(v1)}
    assert call(v1, "POST", "/evidence", json=body).status_code == 200
    assert len(described) == 1, described


@pytest.fixture
def described(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub the description backfill; the list collects the SHAs described.

    The fakes call ``descriptor.describe(...)``, so the bound, ``allow()``
    and the slots of the backfill's guard run; nothing is written, so a
    commit stays undescribed for the next request.
    """
    import whygraph.analyze as analyze_pkg
    from whygraph.analyze import Description

    seen: list[str] = []

    class _Descriptor:
        @classmethod
        def from_config(cls, config: object) -> _Descriptor:
            return cls()

        def describe(self, diff: str, *, subject: str | None = None) -> Description:
            seen.append(str(subject))
            return Description(text="described", model="m", provider="fake")

    def backfill_commit(commit, *, repository, descriptor) -> bool:  # noqa: ANN001
        descriptor.describe("diff", subject=commit.sha)
        return True

    def backfill_file(commit, path, *, repository, descriptor) -> str:  # noqa: ANN001
        return descriptor.describe("diff", subject=commit.sha).text

    monkeypatch.setattr(analyze_pkg, "LlmDescriptor", _Descriptor)
    monkeypatch.setattr(analyze_pkg, "backfill_commit_description", backfill_commit)
    monkeypatch.setattr(analyze_pkg, "backfill_file_description", backfill_file)
    return seen


def test_v1_backfill_counts_against_org_limit(
    v1: V1World, described: list[str]
) -> None:
    """Each described commit spends one of the org's hourly descriptions (#14)."""
    with use_project(v1.ctx()):
        with get_session() as session:
            undescribed = session.exec(
                select(Commit.sha).where(Commit.llm_description.is_(None))
            ).all()
    assert len(undescribed) >= 2, undescribed

    assert (
        set_defaults(v1, {"analyze": {"agent_descriptions_per_hour": 1}}).status_code
        == 200
    )
    body = {"target": target_body(), "hunks": hunks_of(v1)}
    assert call(v1, "POST", "/evidence", json=body).status_code == 200
    assert len(described) == 1, described
    assert call(v1, "POST", "/evidence", json=body).status_code == 200
    assert len(described) == 1, described


def test_v1_backfill_describes_every_commit_by_default(
    v1: V1World, described: list[str]
) -> None:
    """The default limit is generous enough that nothing is held back."""
    body = {"target": target_body(), "hunks": hunks_of(v1)}
    assert call(v1, "POST", "/evidence", json=body).status_code == 200
    assert len(described) >= 2, described


def test_a_viewer_never_generates_or_backfills(
    v1: V1World,
    generator: type[_Generator],
    described: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A viewer's token: cached cards only, no budget charged (M2f-1 section 4.6)."""
    charged: list[int] = []
    before = v1_routes._before_generate

    def counting(state, org_id: int, user_id: int) -> None:  # noqa: ANN001
        charged.append(org_id)
        before(state, org_id, user_id)

    monkeypatch.setattr(v1_routes, "_before_generate", counting)
    with portal_db.get_session() as session:
        session.get(Organization, v1.org_id).default_project_role = "viewer"
    viewer = _mint(v1.ids["cy"], v1.project_id)
    card = {"target": target_body(name="sample.fn"), "hunks": []}

    miss = call(v1, "POST", "/rationale", token=viewer, json=card)
    assert miss.status_code == 403, miss.text
    assert miss.json()["code"] == "generation_not_permitted"
    body = {"target": target_body(), "hunks": hunks_of(v1)}
    assert call(v1, "POST", "/evidence", token=viewer, json=body).status_code == 200
    history = call(v1, "GET", "/history", token=viewer, params={"path": "sample.py"})
    assert history.status_code == 200, history.text
    assert (generator.calls, charged, described) == (0, [], [])

    # The owner generates (and pays for) the card; the viewer is then served it.
    assert call(v1, "POST", "/rationale", json=card).status_code == 200
    assert (generator.calls, charged) == (1, [v1.org_id])
    hit = call(v1, "POST", "/rationale", token=viewer, json=card)
    assert hit.status_code == 200, hit.text
    assert hit.json()["purpose"] == "Holds the sample lines."
    assert (generator.calls, charged) == (1, [v1.org_id])


def test_agent_limit_read_from_org_layer(v1: V1World) -> None:
    """The limits come from the org layer row; a project layer is never consulted."""
    assert org_limit(v1.org_id, "rationale", "agent_generations_per_hour") == 120
    assert org_limit(v1.org_id, "analyze", "agent_descriptions_per_hour") == 600
    assert org_limit(
        v1.org_id,
        "rationale",
        "agent_generations_per_hour",
        "agent_generations_per_member_per_hour",
    ) == (120, 30)

    with portal_db.get_session() as session:
        save_layer(
            session,
            v1.project_id,
            {"rationale": {"agent_generations_per_hour": 7}},
            org_id=v1.org_id,
        )
    assert org_limit(v1.org_id, "rationale", "agent_generations_per_hour") == 120

    assert (
        set_defaults(v1, {"rationale": {"agent_generations_per_hour": 9}}).status_code
        == 200
    )
    assert org_limit(v1.org_id, "rationale", "agent_generations_per_hour") == 9
    with portal_db.get_session() as session:
        assert (
            load_layer(session, None, org_id=v1.org_id)["rationale"][
                "agent_generations_per_hour"
            ]
            == 9
        )


@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("rationale", "agent_generations_per_hour"),
        ("analyze", "agent_descriptions_per_hour"),
    ],
)
def test_agent_limits_not_importable_from_repo(
    tmp_path: Path, section: str, key: str
) -> None:
    """A repo's ``whygraph.toml`` can never raise them (mutation #9)."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "whygraph.toml").write_text(f"[{section}]\n{key} = 9999\n")
    preview = policy.preview_import(root)
    assert key not in preview.layer.get(section, {})
    assert f"{section}.{key}" in {entry["key"] for entry in preview.dropped}
    for name in ("IMPORT_ALLOWLIST", "PUT_ALLOWLIST", "PRODUCTION_PUT_ALLOWLIST"):
        assert key not in getattr(policy, name).get(section, {}), name
    assert policy.DEFAULTS_ALLOWLIST[section][key] is True


@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("rationale", "agent_generations_per_hour"),
        ("analyze", "agent_descriptions_per_hour"),
    ],
)
def test_agent_limits_not_settable_per_project(
    v1: V1World, section: str, key: str
) -> None:
    """Production's and local mode's project ``PUT`` both refuse them."""
    v1.client.cookies.clear()
    signed_in(v1.client, v1.ids["ben"])
    response = v1.client.put(
        f"{at(ORG)}/api/projects/{SLUG}/config",
        json={"config": {section: {key: 5}}},
    )
    assert response.status_code == 422, response.text
    assert response.json()["keys"] == [f"{section}.{key}"]
    assert key not in policy.put_allowlist("local").get(section, {})
    assert key not in policy.put_allowlist("production").get(section, {})


@pytest.mark.parametrize("who", ["cy", "fay"])
def test_agent_limits_settable_by_owner_only(v1: V1World, who: str) -> None:
    """``org.configure`` is the owner's alone, so a member or admin is ``403``."""
    refused = set_defaults(
        v1, {"rationale": {"agent_generations_per_hour": 3}}, who=who
    )
    assert refused.status_code == 403, refused.text
    assert (
        set_defaults(v1, {"rationale": {"agent_generations_per_hour": 3}}).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# The fast card path (plan 81 section 4.8)
# ---------------------------------------------------------------------------

FAST_WAIT = 0.2
"""``CARD_WAIT_SEC`` for the fast-path tests: short, so a gated job times out."""

TODAYS_CARD_KEYS = {
    "target",
    "purpose",
    "why",
    "constraints",
    "tradeoffs",
    "risks",
    "model",
    "provider",
    "cached_at",
    "evidence_count",
    "partial",
    "describing",
    "completing",
    "context_stale",
    "depth",
    "deeper",
    "project",
}
"""The keys of a generated or cached card before plan 81 (the recorded fixture's)."""


def _card_body(
    intent: str | None = "edit",
    fast: bool | None = True,
    *,
    start: int | None = None,
) -> dict:
    """A ``/rationale`` body: the indexed symbol, or lines ``start``..+1 without a name."""
    if start is None:
        body: dict = {"target": target_body(name="sample.fn"), "hunks": []}
    else:
        body = {"target": target_body(start=start, end=start + 1)}
    if intent is not None:
        body["intent"] = intent
    if fast is not None:
        body["fast"] = fast
    return body


def _fast_call(
    w: V1World,
    intent: str | None = "edit",
    fast: bool | None = True,
    *,
    start: int | None = None,
    token: str | None = None,
    org: str = ORG,
) -> httpx.Response:
    body = _card_body(intent, fast, start=start)
    if start is not None:
        body["hunks"] = hunks_of(w, start, start + 1)
    return call(w, "POST", "/rationale", token=token, org=org, json=body)


def _jobs() -> list:
    return list(rationale_mod._generations.values())


def _settle(jobs: Sequence) -> None:
    """Wait for every job of a test to end, so none outlives its portal."""
    for job in jobs:
        assert job.done.wait(10)


def test_v1_fast_edit_answers_generating_and_the_job_stores_the_card(
    v1: V1World, generator: type[_Generator], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", FAST_WAIT)
    gated = _gated_generator(monkeypatch)
    try:
        response = _fast_call(v1)
        jobs = _jobs()
        # The heavy slot was held for the wait only: the job runs on without it.
        assert v1.state.v1_in_flight._held == {}
        assert len(jobs) == 1 and not jobs[0].done.is_set()
    finally:
        gated.gate.set()
    _settle(jobs)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "status",
        "target",
        "completing",
        "commits",
        "commits_omitted",
        "project",
    }
    assert body["status"] == "generating" and body["completing"] is True
    assert (body["target"]["qualified_name"], body["commits_omitted"]) == (
        "sample.fn",
        0,
    )
    assert [c["subject"] for c in body["commits"]] == ["second commit", "first commit"]
    answer = RationaleOut.model_validate(body)
    assert (
        answer.commits is not None
        and answer.commits[0].sha == body["commits"][0]["sha"]
    )

    again = _fast_call(v1)
    assert again.status_code == 200, again.text
    assert again.json()["purpose"] == "Holds two sample lines."
    assert gated.calls == ["medium"]


@pytest.mark.parametrize(
    ("intent", "fast"),
    [("edit", None), ("edit", False), ("explain", True), ("plan", True), (None, True)],
)
def test_v1_a_request_without_fast_or_a_fast_intent_waits_for_the_card(
    v1: V1World,
    generator: type[_Generator],
    monkeypatch: pytest.MonkeyPatch,
    intent: str | None,
    fast: bool | None,
) -> None:
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", 0)  # a fast read could not wait
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")

    response = _fast_call(v1, intent, fast)

    assert response.status_code == 200, response.text
    assert response.json()["purpose"] == "Holds two sample lines."
    assert "status" not in response.json()
    assert starts == [] and len(gated.calls) == 1


def test_v1_the_platform_projects_force_full_cards_blocks_a_fast_request(
    v1: V1World, generator: type[_Generator], monkeypatch: pytest.MonkeyPatch
) -> None:
    signed_in(v1.client, v1.ids["ben"])
    saved = v1.client.put(
        f"{at(ORG)}/api/projects/{SLUG}/config",
        json={"config": {"rationale": {"force_full_cards": True}}},
    )
    assert saved.status_code == 200, saved.text
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", 0)
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")

    response = _fast_call(v1)

    assert response.status_code == 200, response.text
    assert response.json()["purpose"] == "Holds two sample lines."
    assert starts == [] and gated.calls == ["medium"]


@pytest.mark.parametrize(
    ("config", "status", "code"),
    [
        ({"agent_generations_per_hour": 0}, 403, "generation_disabled"),
        ({"agent_generations_per_member_per_hour": 0}, 403, "generation_disabled"),
    ],
)
def test_v1_a_budget_refusal_after_admission_is_todays_error_and_leaves_no_job(
    v1: V1World,
    generator: type[_Generator],
    monkeypatch: pytest.MonkeyPatch,
    config: dict,
    status: int,
    code: str,
) -> None:
    assert set_defaults(v1, {"rationale": config}).status_code == 200
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", FAST_WAIT)
    gated = _gated_generator(monkeypatch, open_gate=True)

    fast = _fast_call(v1)
    today = _fast_call(v1, fast=None)

    assert (fast.status_code, fast.json()["code"]) == (status, code), fast.text
    assert fast.json() == today.json()
    assert _jobs() == [] and gated.calls == []
    assert v1.state.v1_in_flight._held == {}


def test_v1_generation_limited_after_admission_is_todays_error(
    v1: V1World, generator: type[_Generator], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hourly cap refuses a fast miss with ``429`` and its ``Retry-After``."""
    assert (
        set_defaults(v1, {"rationale": {"agent_generations_per_hour": 1}}).status_code
        == 200
    )
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", 10)
    _gated_generator(monkeypatch, open_gate=True)
    assert _fast_call(v1).status_code == 200  # the one card of the hour

    refused = _fast_call(v1, start=2)

    assert refused.status_code == 429, refused.text
    assert refused.json()["code"] == "generation_limited"
    assert int(refused.headers["Retry-After"]) >= 1
    assert _jobs() == []


def _second_org(w: V1World, tmp_path: Path) -> str:
    """Org ``umbra`` (owner Ben) with its own crawled ``api`` project; Ben's token."""
    root = make_dated_repo(tmp_path / "roots-umbra")
    with portal_db.get_session() as session:
        org_id = orgs.create_org(session, slug="umbra", name="Umbra").id
        orgs.add_member(session, org_id=org_id, user_id=w.ids["ben"], role="owner")
    project_id = _insert_project(
        org_id,
        SLUG,
        "Umbra api",
        root,
        w.ids["ben"],
        github=(71, 7001),
        remote_url=f"{GITHUB_FAKE_URL}/umbra/{SLUG}",
        default_branch="main",
    )
    seed_codegraph(root)
    with use_project(manual_ctx(root, slug=SLUG, org="umbra")):
        GitCrawler(Progress(), repository=Repository(root)).run()
    return _mint(w.ids["ben"], project_id)


def test_v1_an_orgs_job_cap_answers_busy_while_another_org_starts(
    v1: V1World,
    generator: type[_Generator],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Plan 81 section 4.8: ``GENERATIONS_PER_ORG_MAX`` per org (one here, eight live)."""
    umbra = _second_org(v1, tmp_path)
    assert v1_routes.GENERATIONS_PER_ORG_MAX == rationale_mod.GENERATIONS_PER_ORG_MAX
    assert rationale_mod.GENERATIONS_PER_ORG_MAX == 8
    monkeypatch.setattr(v1_routes, "GENERATIONS_PER_ORG_MAX", 1)
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", FAST_WAIT)
    gated = _gated_generator(monkeypatch)
    try:
        first = _fast_call(v1)
        busy = _fast_call(v1, start=2)
        other = _fast_call(v1, token=umbra, org="umbra")
        jobs = _jobs()
    finally:
        gated.gate.set()
    _settle(jobs)

    assert first.json()["status"] == "generating", first.text
    assert busy.status_code == 200, busy.text
    assert (busy.json()["status"], busy.json()["reason"]) == ("not_generated", "busy")
    assert busy.json()["completing"] is False
    RationaleOut.model_validate(busy.json())
    assert other.json()["status"] == "generating", other.text
    owners = [job.owner for job in jobs]
    assert len(owners) == 2 and set(owners) - {v1.org_id} and v1.org_id in owners
    assert rationale_mod._generation_failures == {}


def test_v1_a_request_without_fast_during_a_queued_job_gets_the_card_inline(
    v1: V1World, generator: type[_Generator], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older connected portal never waits on a queued job; the job then hits."""
    monkeypatch.setattr(rationale_mod, "GENERATIONS_MAX", 1)
    rationale_mod._reset_completions()
    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", FAST_WAIT)
    gated = _gated_generator(monkeypatch, open_gate=True)
    permits = rationale_mod._generation_permits()
    assert permits.acquire(timeout=10)  # every slot is taken: jobs queue
    try:
        fast = _fast_call(v1)
        jobs = _jobs()
        assert len(jobs) == 1 and jobs[0].running is False
        today = _fast_call(v1, fast=None)
    finally:
        permits.release()
    _settle(jobs)

    assert fast.json()["status"] == "generating", fast.text
    assert today.status_code == 200, today.text
    assert today.json()["purpose"] == "Holds two sample lines."
    assert isinstance(jobs[0].outcome, rationale_mod.Hit)
    assert gated.calls == ["medium"]  # the inline call only


def test_v1_an_older_portals_request_gets_todays_card_shape(
    v1: V1World, generator: type[_Generator]
) -> None:
    """No ``fast``, no ``intent``: the same keys as before plan 81, miss or hit."""
    body = {"target": target_body(name="sample.fn"), "hunks": []}
    miss = call(v1, "POST", "/rationale", json=body)
    hit = call(v1, "POST", "/rationale", json=body)
    for response in (miss, hit):
        assert response.status_code == 200, response.text
        assert set(response.json()) == TODAYS_CARD_KEYS
    assert generator.calls == 1


def test_v1_fast_is_strict(v1: V1World, generator: type[_Generator]) -> None:
    """``fast: "yes"`` and an unknown field are refused, as every strict field."""
    for extra in ({"fast": "yes"}, {"fast": 1}, {"wait": 10}):
        body = {**_card_body(), **extra}
        refused = call(v1, "POST", "/rationale", json=body)
        assert refused.status_code == 422, refused.text
        assert refused.json()["code"] == "bad_request"
    assert generator.calls == 0


def test_v1_a_fast_generating_answer_relays_through_a_connected_portal(
    v1: V1World, generator: type[_Generator], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform's real answer passes the client's model and the linked cut."""
    from platform_fake import ORG as FAKE_ORG
    from platform_fake import PLATFORM_ORIGIN, TOKEN, FakePlatform
    from platform_fake import SLUG as FAKE_SLUG

    from whygraph.portal.linked import LinkedProject
    from whygraph.portal.platform_client import PlatformHttp, api_origin_for

    monkeypatch.setattr(rationale_mod, "CARD_WAIT_SEC", FAST_WAIT)
    gated = _gated_generator(monkeypatch)
    try:
        response = _fast_call(v1)
        jobs = _jobs()
    finally:
        gated.gate.set()
    _settle(jobs)
    assert response.json()["status"] == "generating", response.text

    fake = FakePlatform()
    fake.add_token()
    fake.responses["rationale"] = (200, response.json())
    remote = LinkedProject(
        PlatformHttp(
            platform_origin=PLATFORM_ORIGIN,
            api_origin=api_origin_for(PLATFORM_ORIGIN, FAKE_ORG),
            token=TOKEN,
            transport=httpx.MockTransport(fake.handle),
        ),
        slug=FAKE_SLUG,
        org=FAKE_ORG,
        platform_origin=PLATFORM_ORIGIN,
    )
    card = remote.rationale(_target(1, 3, "sample.fn"), [], intent="edit")
    expected = {k: v for k, v in response.json().items() if k != "project"}
    assert card == expected


# ---------------------------------------------------------------------------
# Limits that are not about money
# ---------------------------------------------------------------------------


def test_v1_heavy_concurrency_cap(v1: V1World) -> None:
    """Two heavy requests at once per org; the third is ``503 busy``."""
    in_flight = v1.state.v1_in_flight
    assert in_flight.limit == 2
    assert in_flight.try_acquire(v1.org_id) and in_flight.try_acquire(v1.org_id)
    try:
        response = call(
            v1,
            "POST",
            "/evidence",
            json={"target": target_body(), "hunks": hunks_of(v1)},
        )
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "busy"
        assert response.headers["Retry-After"] == "1"
    finally:
        in_flight.release(v1.org_id)
        in_flight.release(v1.org_id)
    assert (
        call(
            v1,
            "POST",
            "/evidence",
            json={"target": target_body(), "hunks": hunks_of(v1)},
        ).status_code
        == 200
    )


def test_v1_rate_limits_are_per_token(v1: V1World) -> None:
    """The read and heavy throttles are the plan's, keyed by the token."""
    state = v1.state
    assert (state.v1_token.limit, state.v1_token.window) == (600, 60)
    assert (state.v1_heavy.limit, state.v1_heavy.window) == (60, 60)
    for _ in range(state.v1_heavy.limit):
        state.v1_heavy.record(_token_id(v1.token))
    response = call(
        v1, "POST", "/evidence", json={"target": target_body(), "hunks": []}
    )
    assert response.status_code == 429, response.text
    assert response.json()["code"] == "throttled"
    assert int(response.headers["Retry-After"]) >= 1
    assert call(v1, "GET").status_code == 200  # the read throttle is its own


def _token_id(raw: str) -> int:
    with portal_db.get_session() as session:
        return connections.lookup(session, raw).token_id


# ---------------------------------------------------------------------------
# The reads and the resources
# ---------------------------------------------------------------------------


def test_v1_status(v1: V1World) -> None:
    response = call(v1, "GET")
    assert response.status_code == 200, response.text
    status = StatusOut.model_validate(response.json())
    assert (status.slug, status.role, status.access_lost) == (SLUG, "owner", False)
    assert status.github_full_name == f"{ORG}/{SLUG}"


def test_v1_history(v1: V1World) -> None:
    response = call(v1, "GET", "/history", params={"path": "sample.py"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["path"], body["include_renames"]) == ("sample.py", True)
    assert {item["commit"]["sha"] for item in body["evidence"]}
    assert StatusOut.model_validate(body["project"]).slug == SLUG


def test_v1_overview(v1: V1World) -> None:
    response = call(v1, "GET", "/overview")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["counts"]["commits"] == 2
    assert StatusOut.model_validate(body["project"]).slug == SLUG


def test_v1_commit_resource(v1: V1World) -> None:
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=v1.root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    response = call(v1, "GET", f"/commits/{sha}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["commit"]["sha"] == sha
    assert StatusOut.model_validate(body["project"]).slug == SLUG


@pytest.mark.parametrize("tail", ["/commits/" + "c" * 40, "/prs/4242", "/issues/4242"])
def test_v1_unknown_resource_is_not_found(v1: V1World, tail: str) -> None:
    response = call(v1, "GET", tail)
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "not_found"


# ---------------------------------------------------------------------------
# Plans (plan 61 section 4.7, 9.2 case 13)
# ---------------------------------------------------------------------------

PLAN_STEM = "sample-plan"
PLAN_BODY = """# Plan: Build the sample module

**Objective:** Give the project a sample module.

## Steps

1. **Write it**
   - **Files:** sample.py:1-3

## Resolved decisions

| # | Question | Decision |
|---|---|---|
| Q1 | Where? | In `sample.py` |
"""


def seed_plan(w: V1World, stem: str = PLAN_STEM, body: str = PLAN_BODY) -> str:
    """Add one present plan, linked to HEAD and ``sample.py``; return HEAD."""
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=w.root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    spans = plans_mod.echo_spans(body)
    outline = plans_mod.build_outline(body, spans)
    title, objective = plans_mod.parse_header(body)
    now = "2026-02-01T00:00:00+00:00"
    with use_project(w.ctx()), get_session() as session:
        session.add(
            Plan(
                stem=stem,
                path=f"docs/plans/{stem}.md",
                blob_sha="ab" * 20,
                parser_version=1,
                title=title or stem,
                line_count=plans_mod.line_count(body),
                objective=objective,
                digest=plans_mod.build_digest(body, outline, spans, stem=stem),
                outline=json.dumps(outline),
                why_index=json.dumps(plans_mod.build_why_index(body, outline, spans)),
                body=body,
                first_seen_at=now,
                updated_at=now,
            )
        )
        session.add(PlanLink(stem=stem, kind="commit", ref=head))
        session.add(PlanLink(stem=stem, kind="path", ref="sample.py"))
    return head


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The agent-call kinds the v1 routes count."""
    kinds: list[str] = []
    monkeypatch.setattr(v1_routes, "count_agent_call", kinds.append)
    return kinds


def test_v1_plans_for_serves_compact_and_full_refs(
    v1: V1World, counted: list[str]
) -> None:
    head = seed_plan(v1)
    response = call(
        v1, "POST", "/plans/for", json={"shas": [head], "paths": ["sample.py"]}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    PlansForOut.model_validate(body)
    (ref,) = body["plans"]
    assert ref["stem"] == PLAN_STEM and ref["link"] == "commit"
    assert ref["uri"] == f"whygraph://plan/{PLAN_STEM}"
    assert "objective" not in ref and "path" not in ref
    assert StatusOut.model_validate(body["project"]).slug == SLUG

    full = call(
        v1,
        "POST",
        "/plans/for",
        json={"shas": [head], "paths": ["sample.py"], "detail": "full"},
    ).json()["plans"][0]
    assert full["path"] == f"docs/plans/{PLAN_STEM}.md" and full["present"] is True
    assert full["commits"] == [head[:8]]
    assert counted == ["v1:plans_for", "v1:plans_for"]


def test_v1_plans_for_symbol_scope_anchors_on_the_platform_range(
    v1: V1World,
) -> None:
    head = seed_plan(v1)
    unshipped = call(
        v1,
        "POST",
        "/plans/for",
        json={
            "shas": [head],
            "paths": ["sample.py"],
            "scope": "symbol",
            "target": {"qualified_name": "sample.fn", "line_start": 50, "line_end": 60},
        },
    )
    assert unshipped.status_code == 200, unshipped.text
    # a commit link still answers beside a card, never a `file` link
    assert {p["link"] for p in unshipped.json()["plans"]} <= {
        "commit",
        "pr",
        "declared",
    }
    nothing = call(
        v1,
        "POST",
        "/plans/for",
        json={"shas": [], "paths": ["sample.py"], "scope": "symbol", "target": None},
    )
    assert nothing.json()["plans"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"shas": ["-x"], "paths": []},
        {"shas": [], "paths": ["../x"]},
        {"shas": [], "paths": [], "query": "x"},
        {"shas": [], "paths": [], "status": "shipped"},
        {"shas": [], "paths": [], "scope": "area"},
        {"shas": ["a" * 40] * 51, "paths": []},
        {"shas": [], "paths": ["a.py"] * 21},
        {"shas": [], "paths": [], "target": {"line_start": 1}},
    ],
)
def test_v1_plans_for_refuses_a_bad_body(v1: V1World, payload: dict) -> None:
    response = call(v1, "POST", "/plans/for", json=payload)
    assert response.status_code == 422, response.text


def test_v1_plans_for_needs_a_bearer(v1: V1World) -> None:
    response = call(v1, "POST", "/plans/for", token="", json={"shas": [], "paths": []})
    assert response.status_code == 401


def test_v1_plan_serves_digest_and_contents_never_the_body(
    v1: V1World, counted: list[str]
) -> None:
    seed_plan(v1)
    response = call(v1, "GET", f"/plans/{PLAN_STEM}")
    assert response.status_code == 200, response.text
    body = response.json()
    PlanOut.model_validate(body)
    assert body["stem"] == PLAN_STEM and body["kind"] == "plan"
    assert body["digest"] and body["contents"]
    assert (
        "body" not in body and "Give the project a sample module" in body["objective"]
    )
    assert PlanOut.model_fields.keys().isdisjoint({"body", "full"})
    same = call(v1, "GET", f"/plans/{PLAN_STEM}", params={"full": "true"})
    assert same.json() == body
    assert counted == ["v1:plan", "v1:plan"]


def test_v1_plan_section_serves_one_section(v1: V1World, counted: list[str]) -> None:
    seed_plan(v1)
    contents = call(v1, "GET", f"/plans/{PLAN_STEM}").json()["contents"]
    response = call(v1, "GET", f"/plans/{PLAN_STEM}/sections/{contents[0]['n']}")
    assert response.status_code == 200, response.text
    body = response.json()
    section = PlanSectionOut.model_validate(body)
    assert section.n == contents[0]["n"] and len(section.text) <= 8000
    assert counted[-1] == "v1:plan_section"


def test_plan_section_out_refuses_an_over_long_text() -> None:
    base = {"stem": "x", "status": "shipped", "n": 1, "title": "t"}
    PlanSectionOut.model_validate({**base, "text": "x" * 8000})
    with pytest.raises(ValueError):
        PlanSectionOut.model_validate({**base, "text": "x" * 8001})


@pytest.mark.parametrize(
    "tail", ["/plans/nosuch-plan", "/plans/nosuch-plan/sections/1", "/plans/.._x"]
)
def test_v1_unknown_plan_is_not_found(v1: V1World, tail: str) -> None:
    response = call(v1, "GET", tail)
    assert response.status_code == 404, response.text
    assert response.json().get("code") in ("not_found", None)


def test_v1_unknown_plan_section_is_not_found(v1: V1World) -> None:
    seed_plan(v1)
    missing = call(v1, "GET", f"/plans/{PLAN_STEM}/sections/250")
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert call(v1, "GET", f"/plans/{PLAN_STEM}/sections/300").status_code == 422


def test_v1_status_carries_the_plans_dir(v1: V1World) -> None:
    body = call(v1, "GET").json()
    assert StatusOut.model_validate(body).plans_dir == body["plans_dir"] == "docs/plans"
    assert StatusOut.model_validate({**body, "plans_dir": ""}).plans_dir == ""
    for bad in ("a\nb=c", "docs/plans\n", "/abs", "a b"):
        with pytest.raises(ValueError):
            StatusOut.model_validate({**body, "plans_dir": bad})


def test_v1_overview_carries_the_plans_block(v1: V1World) -> None:
    assert call(v1, "GET", "/overview").json()["plans"] == {
        "dir": "docs/plans",
        "count": 0,
    }
    seed_plan(v1)
    assert call(v1, "GET", "/overview").json()["plans"]["count"] == 1


# ---------------------------------------------------------------------------
# Notes (plan 63 section 4.2, 9 "Platform" P1-P13)
# ---------------------------------------------------------------------------

_WIRE_FORBIDDEN = (
    "proposed_by",
    "confirmed_by",
    "reconfirmed_by",
    "retired_by",
    "origin",
    "review",
)
"""Keys no ``/notes`` reply may carry (uids, the origin, a local review path)."""


def _uid(w: V1World, who: str) -> str:
    with portal_db.get_session() as session:
        return session.get(User, w.ids[who]).uid


def _proposal(body: str, anchor: dict | None = None, **extra: Any) -> dict:
    return {
        "body": body,
        "kind": "decision",
        "anchor": anchor or {"kind": "project"},
        **extra,
    }


def _row(w: V1World, note_id: int) -> ProjectNote:
    with use_project(w.ctx()), get_session() as session:
        row = session.get(ProjectNote, note_id)
        session.expunge(row)
        return row


def seed_notes(w: V1World, *rows: dict) -> list[int]:
    """Insert raw ``project_note`` rows (confirmed project notes by Cy by default)."""
    ids = []
    with use_project(w.ctx()), get_session() as session:
        for n, row in enumerate(rows):
            values = {
                "kind": "decision",
                "body": f"seeded note {n}",
                "status": "confirmed",
                "anchor_kind": "project",
                "source": "mcp",
                "origin": "mcp",
                "proposed_by": _uid(w, "cy"),
                "proposed_at": "2026-11-01T00:00:00+00:00",
                "confirmed_at": f"2026-11-02T00:00:{n:02d}+00:00",
            }
            values.update(row)
            note = ProjectNote(**values)
            session.add(note)
            session.flush()
            ids.append(int(note.id))
    return ids


def _no_wire_identity(payload: Any, *uids: str) -> None:
    """No uid, origin or review path anywhere in a reply."""

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            assert not set(value) & set(_WIRE_FORBIDDEN), sorted(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk({k: v for k, v in payload.items() if k != "project"})
    text = json.dumps(payload)
    for uid in uids:
        assert uid not in text


def test_v1_note_propose_stores_the_tokens_user_and_connection(v1: V1World) -> None:
    """P1: 201, ``source="mcp"``, ``origin="link:<token id>"``, the token's user."""
    cy = _mint(v1.ids["cy"], v1.project_id, name="cy-laptop")
    response = call(v1, "POST", "/notes", token=cy, json=_proposal("Keep it small."))
    assert response.status_code == 201, response.text
    body = response.json()
    NoteProposeOut.model_validate(body)
    assert (body["status"], body["duplicate"], body["dropped_refs"]) == (
        "proposed",
        False,
        [],
    )
    assert "anchor_downgraded" not in body
    assert body["note"]["source"] == "mcp" and body["note"]["status"] == "proposed"
    assert StatusOut.model_validate(body["project"]).slug == SLUG
    _no_wire_identity(body, _uid(v1, "cy"))
    row = _row(v1, body["note_id"])
    assert (row.source, row.origin, row.proposed_by) == (
        "mcp",
        f"link:{_token_id(cy)}",
        _uid(v1, "cy"),
    )
    # The client names neither the proposer nor the origin.
    for forged in (
        {"origin": "ui"},
        {"proposed_by": _uid(v1, "ben")},
        {"source": "human"},
    ):
        refused = call(
            v1, "POST", "/notes", token=cy, json=_proposal("Forged.", **forged)
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["code"] == "bad_request"


def test_v1_note_propose_refuses_a_viewer(v1: V1World) -> None:
    """P2: a viewer's token reads notes but cannot propose (``403 forbidden``)."""
    with portal_db.get_session() as session:
        session.get(Organization, v1.org_id).default_project_role = "viewer"
    viewer = _mint(v1.ids["cy"], v1.project_id)
    refused = call(v1, "POST", "/notes", token=viewer, json=_proposal("No."))
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "forbidden"
    assert call(v1, "GET", "/notes/project", token=viewer).status_code == 200
    with use_project(v1.ctx()), get_session() as session:
        assert session.exec(select(ProjectNote)).all() == []


def test_v1_note_propose_keeps_the_daily_cap(v1: V1World) -> None:
    """P3: the member's 21st agent proposal of the day is ``429 note_limit``."""
    today = notes_mod._iso(notes_mod._utcnow())
    seed_notes(
        v1,
        *(
            {"status": "proposed", "confirmed_at": None, "proposed_at": today}
            for _ in range(notes_mod.MAX_AGENT_PROPOSALS_PER_USER_PER_DAY)
        ),
    )
    cy = _mint(v1.ids["cy"], v1.project_id)
    refused = call(v1, "POST", "/notes", token=cy, json=_proposal("One too many."))
    assert refused.status_code == 429, refused.text
    assert refused.json()["code"] == "note_limit"
    # Another member still proposes.
    assert call(v1, "POST", "/notes", json=_proposal("Ben's.")).status_code == 201


def test_v1_note_propose_duplicate_is_200_and_trims_anothers_pending(
    v1: V1World,
) -> None:
    """P4: a duplicate answers 200; another member's pending note is not echoed."""
    first = call(v1, "POST", "/notes", json=_proposal("Same text."))
    assert first.status_code == 201, first.text
    cy = _mint(v1.ids["cy"], v1.project_id)
    again = call(v1, "POST", "/notes", token=cy, json=_proposal("Same  text."))
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["duplicate"] is True and body["note_id"] == first.json()["note_id"]
    assert "note" not in body
    mine = call(v1, "POST", "/notes", json=_proposal("Same text."))
    assert mine.status_code == 200 and mine.json()["note"]["id"] == body["note_id"]
    _no_wire_identity(mine.json(), _uid(v1, "ben"))


@pytest.mark.parametrize(
    "anchor",
    [
        {"kind": "path", "path": "missing.py"},
        {"kind": "symbol", "qualified_name": "sample.nope"},
        {"kind": "range", "path": "sample.py", "line_start": 2, "line_end": 40},
    ],
    ids=["path", "symbol", "range"],
)
def test_v1_note_anchor_not_on_platform_falls_back_to_the_project(
    v1: V1World, anchor: dict
) -> None:
    """P5: a lacking anchor is filed project-wide, or refused without the fallback."""
    kept = call(v1, "POST", "/notes", json=_proposal(f"On {anchor['kind']}.", anchor))
    assert kept.status_code == 201, kept.text
    body = kept.json()
    assert body["note"]["anchor"] == {"kind": "project"}
    assert body["anchor_downgraded"] == {
        "from": anchor["kind"],
        "to": "project",
        "reason": "not_on_platform",
    }
    assert _row(v1, body["note_id"]).anchor_kind == "project"
    refused = call(
        v1,
        "POST",
        "/notes",
        json=_proposal("Strict.", anchor, fallback_to_project=False),
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == "note_invalid"


def test_v1_note_unknown_refs_are_dropped(v1: V1World) -> None:
    """P6: refs the clone has not scanned are dropped; the known one is kept."""
    head = _git(v1.root, "rev-parse", "HEAD").strip()
    unknown = "c" * 40
    response = call(
        v1,
        "POST",
        "/notes",
        json=_proposal("With refs.", refs=[unknown, head, "#4242"]),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["dropped_refs"] == [
        {"ref": unknown, "reason": "not_on_platform"},
        {"ref": "#4242", "reason": "not_on_platform"},
    ]
    assert body["note"]["refs"] == [head]
    # A missing anchor and missing refs together: both fall back.
    both = call(
        v1,
        "POST",
        "/notes",
        json=_proposal(
            "Both.", {"kind": "path", "path": "gone.py"}, refs=[unknown, "#7"]
        ),
    )
    assert both.status_code == 201, both.text
    assert both.json()["anchor_downgraded"]["from"] == "path"
    assert len(both.json()["dropped_refs"]) == 2


def test_v1_note_bad_supersedes_keeps_its_code(v1: V1World) -> None:
    """P7: ``note_not_found`` 404 and ``note_state`` 409 pass through."""
    missing = call(v1, "POST", "/notes", json=_proposal("Rev.", supersedes_id=4242))
    assert (missing.status_code, missing.json()["code"]) == (404, "note_not_found")
    pending = call(v1, "POST", "/notes", json=_proposal("Pending.")).json()["note_id"]
    state = call(v1, "POST", "/notes", json=_proposal("Rev 2.", supersedes_id=pending))
    assert (state.status_code, state.json()["code"]) == (409, "note_state")


def test_v1_note_symbol_propose_never_syncs_codegraph(
    v1: V1World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P8: a symbol anchor resolves from the index as it stands."""
    synced: list[str] = []
    real = targets_mod.resolve_target

    def resolve_spy(**kwargs: Any) -> Target:
        if kwargs.get("qualified_name"):
            synced.append(kwargs["qualified_name"])
        return real(**kwargs)

    def resync_spy(*args: Any, **kwargs: Any) -> Any:
        synced.append("resync")
        raise AssertionError("codegraph sync on the platform")

    monkeypatch.setattr(targets_mod, "resolve_target", resolve_spy)
    monkeypatch.setattr(targets_mod, "_resync_and_lookup", resync_spy)
    anchor = {"kind": "symbol", "qualified_name": "sample.fn"}
    response = call(v1, "POST", "/notes", json=_proposal("On fn.", anchor))
    assert response.status_code == 201, response.text
    assert response.json()["note"]["anchor"]["qualified_name"] == "sample.fn"
    assert "anchor_downgraded" not in response.json()
    assert synced == []


def _trust_world(v1: V1World) -> dict[str, int]:
    """Path notes on ``sample.py`` across the trust cases (Fay is an org admin)."""
    cy, ben, fay = (_uid(v1, who) for who in ("cy", "ben", "fay"))
    path = {"anchor_kind": "path", "anchor_path": "sample.py"}
    names = (
        "self_member",
        "second_member",
        "self_admin",
        "reconfirmed",
        "pending",
        "retired",
    )
    ids = seed_notes(
        v1,
        {**path, "confirmed_by": cy},
        {**path, "confirmed_by": ben},
        {**path, "proposed_by": fay, "confirmed_by": fay},
        {**path, "confirmed_by": cy, "reconfirmed_by": ben},
        {**path, "status": "proposed", "confirmed_at": None},
        {
            **path,
            "status": "retired",
            "confirmed_by": ben,
            "retired_by": ben,
            "retire_reason": "wrong",
        },
    )
    return dict(zip(names, ids))


def test_v1_notes_for_serves_link_trusted_notes_only(v1: V1World) -> None:
    """P9: second-member, reconfirmed and admin-confirmed; never self-confirmed."""
    ids = _trust_world(v1)
    cy = _mint(v1.ids["cy"], v1.project_id)
    response = call(v1, "POST", "/notes/for", token=cy, json={"path": "sample.py"})
    assert response.status_code == 200, response.text
    body = response.json()
    NotesForOut.model_validate(body)
    assert {n["id"] for n in body["notes"]} == {
        ids["second_member"],
        ids["self_admin"],
        ids["reconfirmed"],
    }
    _no_wire_identity(body, *(_uid(v1, who) for who in ("ben", "cy", "fay")))
    # The admin set is read per request: Fay demoted, her note stops vouching.
    with portal_db.get_session() as session:
        member = session.exec(
            select(Membership).where(
                Membership.org_id == v1.org_id, Membership.user_id == v1.ids["fay"]
            )
        ).one()
        member.role = "member"
    again = call(v1, "POST", "/notes/for", token=cy, json={"path": "sample.py"})
    assert {n["id"] for n in again.json()["notes"]} == {
        ids["second_member"],
        ids["reconfirmed"],
    }
    lines = call(
        v1,
        "POST",
        "/notes/for",
        token=cy,
        json={"path": "sample.py", "line_start": 1},
    )
    assert lines.status_code == 422  # both lines or neither


def test_v1_note_resource_is_link_trusted_and_confirmed_only(v1: V1World) -> None:
    """P10: 200 for a link-trusted note; ``404 not_found`` for everything else."""
    ids = _trust_world(v1)
    ok = call(v1, "GET", f"/notes/{ids['second_member']}")
    assert ok.status_code == 200, ok.text
    body = ok.json()
    NoteOut.model_validate(body)
    assert body["id"] == ids["second_member"] and body["status"] == "confirmed"
    assert body["resource"] == f"whygraph://note/{ids['second_member']}"
    assert StatusOut.model_validate(body["project"]).slug == SLUG
    _no_wire_identity(body, _uid(v1, "cy"), _uid(v1, "ben"))
    for name in ("pending", "retired", "self_member"):
        refused = call(v1, "GET", f"/notes/{ids[name]}")
        assert refused.status_code == 404, (name, refused.text)
        assert refused.json()["code"] == "not_found"
    assert call(v1, "GET", "/notes/4242").json()["code"] == "not_found"
    assert call(v1, "GET", "/notes/0").status_code == 422


def test_v1_project_notes_are_trusted_purpose_first_within_budget(
    v1: V1World,
) -> None:
    """P11: link-trusted project notes, purpose first, within the budget."""
    cy, ben = _uid(v1, "cy"), _uid(v1, "ben")
    big = "x" * 900
    purpose, self_confirmed, *trusted = seed_notes(
        v1,
        {
            "kind": "purpose",
            "source": "analysis",
            "origin": None,
            "proposed_by": ben,
            "confirmed_by": _uid(v1, "fay"),
            "confirmed_at": "2026-11-01T00:00:00+00:00",
        },
        {"confirmed_by": cy},
        *({"body": f"{big} {n}", "confirmed_by": ben} for n in range(4)),
    )
    response = call(v1, "GET", "/notes/project")
    assert response.status_code == 200, response.text
    body = response.json()
    NotesForOut.model_validate(body)
    got = [n["id"] for n in body["notes"]]
    assert got[0] == purpose and self_confirmed not in got
    assert 1 < len(got) < 2 + len(trusted)  # the budget dropped some
    admins = v1_routes._admin_uids(
        type("P", (), {"id": v1.project_id, "org_id": v1.org_id})()
    )
    with use_project(v1.ctx()):
        local = notes_mod.project_notes(
            keep=lambda row: notes_mod.link_trusted(row, admins)
        )
    assert [n["id"] for n in local] == got
    used = sum(len(notes_mod.render_note_line(n)) + 1 for n in local)
    assert used <= notes_mod.PROJECT_NOTES_BUDGET_CHARS
    _no_wire_identity(body, cy, ben)


def test_v1_notes_routes_count_their_kinds(v1: V1World, counted: list[str]) -> None:
    """P12: one agent call per note route, by kind."""
    (nid,) = seed_notes(v1, {"confirmed_by": _uid(v1, "ben")})
    assert call(v1, "POST", "/notes", json=_proposal("Counted.")).status_code == 201
    assert call(v1, "POST", "/notes/for", json={"path": "sample.py"}).status_code == 200
    assert call(v1, "GET", "/notes/project").status_code == 200
    assert call(v1, "GET", f"/notes/{nid}").status_code == 200
    assert counted == ["v1:note_propose", "v1:notes_for", "v1:notes_project", "v1:note"]


def test_v1_note_errors_are_redacted_and_busy_is_503(
    v1: V1World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P13: a note error message never carries a token; a locked DB is ``503 busy``."""
    import sqlite3

    secret = "ghp_" + "A" * 36

    def leaky(*args: Any, **kwargs: Any) -> Any:
        raise WhyGraphError(f"refused {secret}", code="note_invalid")

    monkeypatch.setattr(notes_mod, "propose", leaky)
    refused = call(v1, "POST", "/notes", json=_proposal("Leak."))
    assert (refused.status_code, refused.json()["code"]) == (400, "note_invalid")
    assert secret not in refused.text and "ghp_***" in refused.text

    def locked(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(notes_mod, "project_notes", locked)
    busy = call(v1, "GET", "/notes/project")
    assert (busy.status_code, busy.json()["code"]) == (503, "busy")
    assert busy.headers["Retry-After"] == "1"


_GH_SECRET = "ghp_" + "B" * 36
_PROVIDER_SECRET = "sk-" + "c" * 30


@pytest.mark.parametrize(
    ("proposal", "secret"),
    [
        (_proposal(f"Use {_GH_SECRET} here."), _GH_SECRET),
        (_proposal(f"Key {_PROVIDER_SECRET}."), _PROVIDER_SECRET),
        (
            _proposal(
                "Checked.",
                check={"kind": "absent", "text": _PROVIDER_SECRET, "glob": "*.py"},
            ),
            _PROVIDER_SECRET,
        ),
        (
            _proposal(
                "Globbed.",
                check={"kind": "absent", "text": "abc", "glob": f"{_GH_SECRET}/*"},
            ),
            _GH_SECRET,
        ),
        (_proposal("Area.", {"kind": "area", "area": _GH_SECRET}), _GH_SECRET),
    ],
)
def test_v1_note_secret_text_is_refused_on_the_platform(
    v1: V1World, proposal: dict, secret: str
) -> None:
    """The platform refuses credential-shaped text itself; no client is trusted to."""
    refused = call(v1, "POST", "/notes", json=proposal)
    assert (refused.status_code, refused.json()["code"]) == (400, "note_invalid")
    assert secret not in refused.text
    with use_project(v1.ctx()), get_session() as session:
        assert session.exec(select(ProjectNote)).all() == []


# ---------------------------------------------------------------------------
# Mode
# ---------------------------------------------------------------------------


def test_v1_and_connect_routes_404_in_local_mode(env: Any) -> None:
    """A local portal serves neither ``/api/v1`` nor ``/api/connect``."""
    with portal_client() as client:
        for path, method in sorted(V1_ROUTES):
            url = (
                path.replace("{slug}", "demo")
                .replace("{sha}", "a" * 40)
                .replace("{number}", "1")
            )
            response = client.request(
                method, url, headers={"Authorization": "Bearer wgc_" + "x" * 43}
            )
            assert response.status_code == 404, (url, method, response.text)
            assert response.json() == {"error": "not found"}
        for path, method in (
            ("/api/connect/validate", "POST"),
            ("/api/connect/token", "POST"),
            ("/api/v1/meta", "GET"),
        ):
            assert client.request(method, path).status_code == 404, path


def test_member_limits_are_org_only_keys() -> None:
    """The new keys are org-only: the defaults allowlist has them, a project PUT does not."""
    from whygraph.portal import policy

    for section, key in (
        ("rationale", "agent_generations_per_member_per_hour"),
        ("analyze", "agent_descriptions_per_member_per_hour"),
    ):
        assert key in policy.ORG_ONLY_KEYS[section]
        assert policy.DEFAULTS_ALLOWLIST[section][key] is True
        assert key not in policy.PUT_ALLOWLIST[section]


@pytest.mark.parametrize("key", ["depth", "max_depth", "org_max_depth"])
def test_depth_keys_not_importable_from_repo(tmp_path: Path, key: str) -> None:
    """A repo's ``whygraph.toml`` cannot set any depth key (plan 62 R28)."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "whygraph.toml").write_text(f'[rationale]\n{key} = "low"\n')
    preview = policy.preview_import(root)
    assert key not in preview.layer.get("rationale", {})
    assert f"rationale.{key}" in {entry["key"] for entry in preview.dropped}
    assert key not in policy.IMPORT_ALLOWLIST["rationale"]


def test_depth_allowlists() -> None:
    """``depth`` / ``max_depth`` are writable by PUT; ``org_max_depth`` only on defaults."""
    for name in ("PUT_ALLOWLIST", "PRODUCTION_PUT_ALLOWLIST", "DEFAULTS_ALLOWLIST"):
        rationale = getattr(policy, name)["rationale"]
        assert rationale["depth"] is True, name
        assert rationale["max_depth"] is True, name
    assert "org_max_depth" in policy.ORG_ONLY_KEYS["rationale"]
    assert policy.DEFAULTS_ALLOWLIST["rationale"]["org_max_depth"] is True
    for name in ("IMPORT_ALLOWLIST", "PUT_ALLOWLIST", "PRODUCTION_PUT_ALLOWLIST"):
        assert "org_max_depth" not in getattr(policy, name)["rationale"], name


def test_org_max_depth_set_on_defaults_not_per_project(v1: V1World) -> None:
    assert (
        set_defaults(v1, {"rationale": {"org_max_depth": "medium"}}).status_code == 200
    )
    for level in ("high", "xhigh"):
        assert (
            set_defaults(v1, {"rationale": {"org_max_depth": level}}).status_code == 422
        )
    assert (
        set_defaults(v1, {"rationale": {"org_max_depth": "low"}}, who="cy").status_code
        == 403
    )
    signed_in(v1.client, v1.ids["ben"])
    response = v1.client.put(
        f"{at(ORG)}/api/projects/{SLUG}/config",
        json={"config": {"rationale": {"org_max_depth": "low"}}},
    )
    assert response.status_code == 422, response.text


def test_force_full_cards_is_project_only(tmp_path: Path, v1: V1World) -> None:
    """Not importable, in the PUT allowlists, not a defaults key (plan 81)."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "whygraph.toml").write_text("[rationale]\nforce_full_cards = true\n")
    preview = policy.preview_import(root)
    assert "force_full_cards" not in preview.layer.get("rationale", {})
    assert "rationale.force_full_cards" in {e["key"] for e in preview.dropped}
    assert "force_full_cards" not in policy.IMPORT_ALLOWLIST["rationale"]
    for name in ("PUT_ALLOWLIST", "PRODUCTION_PUT_ALLOWLIST"):
        assert getattr(policy, name)["rationale"]["force_full_cards"] is True, name
    assert "force_full_cards" not in policy.DEFAULTS_ALLOWLIST["rationale"]
    assert "force_full_cards" not in policy.ORG_ONLY_KEYS["rationale"]
    assert "force_full_cards" not in policy.LINKED_PUT_ALLOWLIST.get("rationale", {})
    # A defaults PUT that sets it gets the dropped-keys 422.
    refused = set_defaults(v1, {"rationale": {"force_full_cards": True}})
    assert refused.status_code == 422, refused.text
    assert refused.json()["keys"] == ["rationale.force_full_cards"]
    # A project PUT stores it, and the merged config reads it.
    signed_in(v1.client, v1.ids["ben"])
    url = f"{at(ORG)}/api/projects/{SLUG}/config"
    ok = v1.client.put(url, json={"config": {"rationale": {"force_full_cards": True}}})
    assert ok.status_code == 200, ok.text
    assert ok.json()["config"]["rationale"] == {"force_full_cards": True}
    bad = v1.client.put(
        url, json={"config": {"rationale": {"force_full_cards": "false"}}}
    )
    assert bad.status_code == 422, bad.text


def test_org_search_defaults_owner_only_and_production_put(v1: V1World) -> None:
    config = {"search": {"mode": "semantic", "provider": "openrouter"}}
    assert set_defaults(v1, config).status_code == 200
    assert set_defaults(v1, config, who="fay").status_code == 403
    assert set_defaults(v1, {"search": {"mode": "fuzzy"}}).status_code == 422
    signed_in(v1.client, v1.ids["ben"])
    response = v1.client.put(
        f"{at(ORG)}/api/projects/{SLUG}/config",
        json={"config": {"search": {"mode": "keyword"}}},
    )
    assert response.status_code == 200, response.text
    assert response.json()["config"]["search"] == {"mode": "keyword"}


def test_project_put_depth_and_ceiling(v1: V1World) -> None:
    """A depth / max_depth PUT works up to the org ceiling, then 422 ``depth_above_ceiling``."""
    url = f"{at(ORG)}/api/projects/{SLUG}/config"
    assert set_defaults(v1, {"rationale": {"org_max_depth": "low"}}).status_code == 200
    signed_in(v1.client, v1.ids["ben"])
    ok = v1.client.put(
        url, json={"config": {"rationale": {"depth": "medium", "max_depth": "low"}}}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["config"]["rationale"] == {"depth": "medium", "max_depth": "low"}

    refused = v1.client.put(
        url, json={"config": {"rationale": {"max_depth": "medium"}}}
    )
    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["code"] == "depth_above_ceiling"
    assert body["ceiling"] == "low"
    # A level that is not offered (R49) is refused as a value.
    not_offered = v1.client.put(url, json={"config": {"rationale": {"depth": "high"}}})
    assert not_offered.status_code == 422, not_offered.text
    stored = v1.client.get(url).json()["config"]["rationale"]
    assert stored["max_depth"] == "low"


# ---------------------------------------------------------------------------
# Team instructions (plan 74 section 5.4)
# ---------------------------------------------------------------------------


def test_v1_instructions_are_every_confirmed_one_oldest_first(
    v1: V1World, counted: list[str]
) -> None:
    from whygraph.api_v1 import InstructionsOut

    cy = _uid(v1, "cy")
    later, earlier, pending, plain, retired = seed_notes(
        v1,
        {
            "kind": "instruction",
            "body": "Call the agent Bote.",
            "confirmed_by": cy,
            "confirmed_at": "2026-11-03T00:00:00+00:00",
        },
        {
            "kind": "instruction",
            "body": "Write your reports in STE.",
            # Self-confirmed by a member: still delivered, an admin rule decides.
            "proposed_by": cy,
            "confirmed_by": cy,
            "confirmed_at": "2026-11-02T00:00:00+00:00",
        },
        {"kind": "instruction", "status": "proposed", "confirmed_at": None},
        {"kind": "decision", "confirmed_by": cy},
        {
            "kind": "instruction",
            "status": "retired",
            "confirmed_by": cy,
            "retired_by": cy,
            "retire_reason": "outdated",
        },
    )
    response = call(v1, "GET", "/notes/instructions")
    assert response.status_code == 200, response.text
    body = response.json()
    InstructionsOut.model_validate(body)
    assert [i["id"] for i in body["instructions"]] == [earlier, later]
    assert set(body["instructions"][0]) == {"id", "body", "confirmed_at"}
    assert StatusOut.model_validate(body["project"]).slug == SLUG
    _no_wire_identity(body, cy)
    assert counted == []  # a poll is not agent activity
    # The kind never reaches the older routes.
    listed = call(v1, "GET", "/notes/project").json()["notes"]
    assert {n["id"] for n in listed} <= {plain}
    assert call(v1, "GET", f"/notes/{later}").json()["code"] == "not_found"
    assert pending and retired


def test_v1_instructions_poll_never_touches_the_token(v1: V1World) -> None:
    with portal_db.get_session() as session:
        row = session.exec(select(ConnectionToken)).first()
        assert row is not None
        row.last_used_at = None
        session.add(row)
    assert call(v1, "GET", "/notes/instructions").status_code == 200
    with portal_db.get_session() as session:
        assert session.exec(select(ConnectionToken)).first().last_used_at is None
    assert call(v1, "GET", "/notes/project").status_code == 200
    with portal_db.get_session() as session:
        assert session.exec(select(ConnectionToken)).first().last_used_at is not None


# ---------------------------------------------------------------------------
# History search (plan 76)
# ---------------------------------------------------------------------------


def test_v1_search(v1: V1World) -> None:
    response = call(v1, "POST", "/search", json={"query": "second commit"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == "second commit"
    assert body["count"] >= 1 and body["ranking"] == "relevance"
    assert body["search"] == {"mode": "keyword"}
    assert {"sha", "match", "subject"} <= set(body["commits"][0])
    assert StatusOut.model_validate(body["project"]).slug == SLUG


@pytest.mark.parametrize(
    "payload",
    [
        {"query": ""},
        {"query": "  "},
        {"query": '""'},
        {"query": "x" * 501},
        {"query": "commit", "limit": "5"},
        {"query": "commit", "limit": True},
        {"query": "commit", "limit": 0},
        {"query": "commit", "limit": 21},
        {"query": 5},
        {"query": "commit", "area": "x"},
        {"query": "commit", "path": "../etc"},
        {},
    ],
)
def test_v1_search_refuses_a_bad_body(v1: V1World, payload: dict) -> None:
    response = call(v1, "POST", "/search", json=payload)
    assert response.status_code in (400, 422), response.text
    assert response.json()["code"] == "bad_request"


def test_v1_search_refuses_a_token_without_echoing_it(v1: V1World) -> None:
    token = "ghp_" + "b" * 36
    response = call(v1, "POST", "/search", json={"query": f"why {token}"})
    assert (response.status_code, response.json()["code"]) == (422, "bad_request")
    assert token not in response.text
    assert "search query" in response.json()["error"]


def test_v1_search_has_its_own_rate_limit(v1: V1World) -> None:
    state = v1.state
    assert (state.v1_search.limit, state.v1_search.window) == (60, 60)
    for _ in range(state.v1_search.limit):
        state.v1_search.record(_token_id(v1.token))
    response = call(v1, "POST", "/search", json={"query": "commit"})
    assert response.status_code == 429, response.text
    assert response.json()["code"] == "throttled"
    assert call(v1, "GET", "/history", params={"path": "sample.py"}).status_code == 200


def test_v1_search_never_logs_the_query(
    v1: V1World, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    response = call(v1, "POST", "/search", json={"query": "commit zanzibarword"})
    assert response.status_code == 200, response.text
    assert "zanzibarword" not in caplog.text


def test_v1_search_by_a_viewer_never_spends(
    v1: V1World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Semantic mode: a viewer's search makes no provider call and starts no sync."""
    from whygraph.mcp import search as search_mod

    embedded: list[str] = []
    monkeypatch.setattr(
        search_mod, "_embed_query", lambda text: embedded.append(text) or []
    )
    with portal_db.get_session() as session:
        save_layer(
            session,
            v1.project_id,
            {"search": {"mode": "semantic", "provider": "openai"}},
            org_id=v1.org_id,
        )
        session.get(Organization, v1.org_id).default_project_role = "viewer"
        session.commit()
    v1.state.contexts.invalidate(v1.project_id)
    viewer = _mint(v1.ids["cy"], v1.project_id)
    response = call(v1, "POST", "/search", token=viewer, json={"query": "commit"})
    assert response.status_code == 200, response.text
    assert response.json()["search"] == {"mode": "keyword", "fallback": "not_permitted"}
    assert embedded == []
