"""The ``/api/projects/{slug}/describe`` routes of ``/wg-describe`` (plan 86).

A local portal over a repository with two commits; the commit rows are
seeded, since the fake scanner writes none. The last test runs the shipped
``describe_tool.py`` against the portal under a real uvicorn server. The route
inventories and the linked refusals are in ``test_portal_app.py``,
``test_portal_tenancy.py`` and ``test_portal_linked_manage.py``.
"""

# ruff: noqa: F811 -- pytest fixtures (`ready`, `env`, ...) are imported

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from test_describe_tool import TOOL, agents, answer, begin, guard, tool
from test_portal_app import (  # noqa: F401 -- fixtures
    _git,
    add_local,
    env,
    init_project,
    make_repo,
    manual_ctx,
    ready,
    client,
)
from test_portal_identity_routes import audit_log, events  # noqa: F401
from test_portal_mcp import _free_port, _http, live_portal
from test_portal_runner import wait_for
from whygraph.core.context import use_project
from whygraph.db.engine import get_session as project_session
from whygraph.db.models import Commit, CommitFileChange
from whygraph.portal import db as portal_db
from whygraph.portal import describe_routes
from whygraph.portal import routes as portal_routes
from whygraph.portal.estimate import MODEL_PROFILES
from whygraph.portal.models import Project, ScanRun
from whygraph.services.git import Repository

BETA = ["wg-describe"]


def seed(root: Path, slug: str, *, described: bool = False) -> list[str]:
    """The repo's commits as scanned rows; returns the SHAs, newest first."""
    shas = [c.sha for c in Repository(root).commits]
    with use_project(manual_ctx(root, slug)), project_session() as session:
        for n, sha in enumerate(reversed(shas)):
            parent = "" if n == 0 else shas[::-1][n - 1]
            session.add(
                Commit(
                    sha=sha,
                    parent_shas=parent,
                    author_name="Test User",
                    author_email="tester@example.com",
                    authored_at=f"2026-01-0{n + 1}T00:00:00+00:00",
                    committed_at=f"2026-01-0{n + 1}T00:00:00+00:00",
                    subject=f"commit {n + 1}",
                    body="",
                    files_changed=1,
                    insertions=1,
                    deletions=0,
                    scanned_at="2026-05-01T00:00:00+00:00",
                    llm_description="Old text." if described else None,
                    llm_description_model="openai:x" if described else None,
                )
            )
        session.flush()
        for sha in shas:
            session.add(
                CommitFileChange(
                    commit_sha=sha, path="sample.py", change_type="M", lines_added=1
                )
            )
        session.commit()
    return shas


def texts(root: Path, slug: str) -> dict[str, tuple[str | None, str | None]]:
    with use_project(manual_ctx(root, slug)), project_session() as session:
        return {
            c.sha: (c.llm_description, c.llm_description_model)
            for c in session.exec(select(Commit)).all()
        }


@pytest.fixture
def project(ready: TestClient, env: SimpleNamespace) -> SimpleNamespace:
    """An initialized local project with the switch on and two commits to describe."""
    root = make_repo(env.shared, "demo")
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, beta_skills=BETA)
    shas = seed(root, slug)
    return SimpleNamespace(
        client=ready,
        root=root,
        slug=slug,
        shas=shas,
        url=f"/api/projects/{slug}",
    )


def work(p: SimpleNamespace, status: int = 200, **body: Any) -> dict:
    body = {"scope": "missing", "model": "sonnet", "begin": False, **body}
    response = p.client.post(f"{p.url}/describe/work", json=body)
    assert response.status_code == status, response.text
    return response.json()


def post(p: SimpleNamespace, items: list, status: int = 200, **body: Any) -> dict:
    body = {"model": "claude-code:sonnet", "replace": False, "items": items, **body}
    # ASCII JSON, so a lone surrogate reaches the portal as an escape.
    response = p.client.post(
        f"{p.url}/describe/results",
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == status, response.text
    return response.json()


def diff(p: SimpleNamespace, status: int = 200, **query: str) -> dict:
    response = p.client.get(f"{p.url}/describe/diff", params=query)
    assert response.status_code == status, response.text
    return response.json()


def queue_run(p: SimpleNamespace, *, analyze: bool) -> None:
    with portal_db.get_session() as session:
        pid = session.exec(select(Project.id)).one()
        session.add(
            ScanRun(project_id=pid, trigger="manual", status="running", analyze=analyze)
        )


def end_runs() -> None:
    with portal_db.get_session() as session:
        for run in session.exec(select(ScanRun)).all():
            run.status = "ok"
            session.add(run)


def backups(env: SimpleNamespace) -> list[Path]:
    return sorted(env.data.rglob("whygraph-describe.*.db"))


def test_the_estimate_models_are_measured_profiles() -> None:
    assert set(describe_routes.ESTIMATE_MODELS.values()) <= set(MODEL_PROFILES)
    assert tuple(describe_routes.ESTIMATE_MODELS) == tool.MODELS


# ---- the switch ------------------------------------------------------------


def test_every_route_answers_beta_off_when_the_switch_is_off(
    project: SimpleNamespace,
) -> None:
    init_project(project.client, project.slug, beta_skills=[])
    assert work(project, 409)["code"] == "beta_off"
    assert diff(project, 409, sha=project.shas[0])["code"] == "beta_off"
    assert post(project, [{}], 409)["code"] == "beta_off"


def test_init_saves_the_switch_only_when_given(project: SimpleNamespace) -> None:
    def stored() -> Any:
        body = project.client.get(f"{project.url}/config").json()
        return body["config"].get("agents")

    assert stored() == {"beta_skills": BETA}
    init_project(project.client, project.slug)  # omitted: unchanged
    assert stored() == {"beta_skills": BETA}
    init_project(project.client, project.slug, beta_skills=[], dry_run=True)
    assert stored() == {"beta_skills": BETA}
    init_project(project.client, project.slug, beta_skills=[])
    assert stored() == {"beta_skills": []}
    assert work(project, 409)["code"] == "beta_off"
    init_project(project.client, project.slug, beta_skills=BETA + BETA)
    assert stored() == {"beta_skills": BETA}


def test_init_saves_the_switch_beside_the_other_settings(
    project: SimpleNamespace,
) -> None:
    put = project.client.put(
        f"{project.url}/config", json={"config": {"analyze": {"max_workers": 2}}}
    )
    assert put.status_code == 200, put.text
    init_project(project.client, project.slug, beta_skills=BETA)
    config = project.client.get(f"{project.url}/config").json()["config"]
    assert config == {"analyze": {"max_workers": 2}, "agents": {"beta_skills": BETA}}


def test_init_saves_the_switch_when_the_markers_wait(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    (root / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}\n')
    _git(root, "add", ".mcp.json")
    slug = add_local(ready, root)["project"]["slug"]
    out = init_project(ready, slug, agents=["claude"], beta_skills=BETA)
    assert not out["initialized"]
    config = ready.get(f"/api/projects/{slug}/config").json()["config"]
    assert config["agents"] == {"beta_skills": BETA}


def beta_files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and "wg-describe" in p.relative_to(root).as_posix()
    )


INSTALLED = [
    ".claude/agents/wg-describer.md",
    ".claude/skills/wg-describe/SKILL.md",
    ".claude/skills/wg-describe/describe_tool.py",
]


def test_the_switch_drives_the_installed_files(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    slug = add_local(ready, root)["project"]["slug"]
    claude = {"agents": ["claude"]}

    init_project(ready, slug, **claude)
    assert beta_files(root) == []

    plan = init_project(ready, slug, **claude, beta_skills=BETA, dry_run=True)
    assert beta_files(root) == []
    real = init_project(ready, slug, **claude, beta_skills=BETA)
    assert real["asset_files"] == plan["asset_files"]
    assert beta_files(root) == INSTALLED

    # Omitted: an ordinary update and "Update agent files" keep the files.
    init_project(ready, slug, **claude)
    init_project(ready, slug, **claude, force=True)
    assert beta_files(root) == INSTALLED

    plan = init_project(ready, slug, **claude, beta_skills=[], dry_run=True)
    assert beta_files(root) == INSTALLED
    real = init_project(ready, slug, **claude, beta_skills=[])
    assert real["asset_files"] == plan["asset_files"]
    assert beta_files(root) == []
    init_project(ready, slug, **claude, force=True)
    assert beta_files(root) == []


def test_removing_claude_keeps_the_stored_switch(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, agents=["claude"], beta_skills=BETA)

    init_project(ready, slug, agent_actions={"claude": "remove"})
    assert beta_files(root) == []
    config = ready.get(f"/api/projects/{slug}/config").json()["config"]
    assert config["agents"] == {"beta_skills": BETA}

    init_project(ready, slug, agents=["claude"])
    assert beta_files(root) == INSTALLED


def test_a_failed_init_does_not_save_the_switch(
    ready: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_repo(env.shared, "demo")
    slug = add_local(ready, root)["project"]["slug"]

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(portal_routes, "initialize_project", fail)
    response = ready.post(
        f"/api/projects/{slug}/init", json={"agents": ["claude"], "beta_skills": BETA}
    )
    assert response.status_code == 500, response.text
    config = ready.get(f"/api/projects/{slug}/config").json()["config"]
    assert "agents" not in config


def test_init_refuses_an_unknown_skill(project: SimpleNamespace) -> None:
    response = project.client.post(
        f"{project.url}/init", json={"agents": [], "beta_skills": ["nope"]}
    )
    assert response.status_code == 422, response.text
    assert response.json()["keys"] == ["agents.beta_skills"]


@pytest.mark.parametrize(
    "layer",
    [
        {},
        {"analyze": {"max_workers": 2}},
        {"agents": {"beta_skills": []}},
        {"agents": {}},
    ],
)
def test_a_config_put_keeps_the_switch(project: SimpleNamespace, layer: dict) -> None:
    """A settings page can send a stale layer: only Initialize changes [agents]."""
    response = project.client.put(f"{project.url}/config", json={"config": layer})
    assert response.status_code == 200, response.text
    assert response.json()["config"]["agents"] == {"beta_skills": BETA}
    assert work(project)["items"]


def test_a_config_put_cannot_switch_it_on(ready: TestClient, env: Any) -> None:
    root = make_repo(env.shared, "demo")
    slug = add_local(ready, root)["project"]["slug"]
    url = f"/api/projects/{slug}/config"
    response = ready.put(url, json={"config": {"agents": {"beta_skills": BETA}}})
    assert response.status_code == 200, response.text
    assert "agents" not in response.json()["config"]
    response = ready.put(url, json={"config": {"agents": {"beta_skills": ["x"]}}})
    assert response.status_code == 422, response.text
    assert response.json()["keys"] == ["agents.beta_skills"]


def test_the_org_defaults_refuse_the_switch(ready: TestClient) -> None:
    response = ready.put(
        "/api/portal/defaults", json={"config": {"agents": {"beta_skills": BETA}}}
    )
    assert response.status_code == 422, response.text
    assert response.json()["keys"] == ["agents"]


# ---- /work -----------------------------------------------------------------


def test_work_lists_without_writing(
    project: SimpleNamespace, env: SimpleNamespace
) -> None:
    out = work(project)
    assert [(i["sha"], i["path"], i["label"]) for i in out["items"]] == [
        (sha, None, None) for sha in project.shas
    ]
    assert all(i["size"] > 0 for i in out["items"])
    assert out["labels"] == []
    assert out["skipped"] == {"bulk": 0, "empty": 0, "unreachable": 0}
    assert out["estimate"]["input"] > 0 and out["estimate"]["output"] > 0
    assert out["backup"] is None
    assert work(project, limit=1)["items"] == out["items"][:1]
    assert backups(env) == []


def test_work_refuses_a_label_out_of_place(project: SimpleNamespace) -> None:
    work(project, 422, scope="model")
    work(project, 422, label="openai:x")
    work(project, 422, limit=0)


def test_work_core_without_a_core_pass(project: SimpleNamespace) -> None:
    assert work(project, 409, scope="core")["code"] == "core_not_ready"


def test_begin_writes_the_stubs(project: SimpleNamespace) -> None:
    project.client.put(
        f"{project.url}/config",
        json={"config": {"analyze": {"large_commit_file_count": 1}}},
    )
    with use_project(manual_ctx(project.root, project.slug)), project_session() as s:
        row = s.get(Commit, project.shas[0])
        row.files_changed = 2
        s.add(row)
        s.commit()
    assert work(project)["skipped"]["bulk"] == 1
    assert texts(project.root, project.slug)[project.shas[0]] == (None, None)
    work(project, begin=True)
    text, model = texts(project.root, project.slug)[project.shas[0]]
    assert text and model is None


def test_a_replacing_begin_backs_up_first(
    ready: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    slug = add_local(ready, root)["project"]["slug"]
    init_project(ready, slug, beta_skills=BETA)
    seed(root, slug, described=True)
    p = SimpleNamespace(client=ready, url=f"/api/projects/{slug}")
    assert work(p, scope="all")["backup"] is None
    assert backups(env) == []
    out = work(p, scope="all", begin=True)
    assert out["backup"] == {"written": True, "reason": None}
    assert [i["label"] for i in out["items"]] == ["openai:x", "openai:x"]
    assert out["labels"] == [{"label": "openai:x", "commits": 2, "files": 0}]
    out = work(p, scope="model", label="openai:x", begin=True)
    assert out["backup"]["written"] and len(backups(env)) == 2
    assert work(p, begin=True)["backup"] is None


def test_a_backup_that_is_skipped_says_why(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: SimpleNamespace(free=0, total=1, used=1)
    )
    out = work(project, scope="all", begin=True)
    assert out["backup"] == {"written": False, "reason": "low_disk"}


@pytest.mark.parametrize("analyze", [True, False])
def test_begin_is_busy_while_any_scan_runs(
    project: SimpleNamespace, analyze: bool
) -> None:
    queue_run(project, analyze=analyze)
    assert work(project, 409, begin=True)["code"] == "busy"
    work(project)  # a read is not blocked


# ---- /diff -----------------------------------------------------------------


def test_diff_of_a_commit_and_of_a_file(project: SimpleNamespace) -> None:
    out = diff(project, sha=project.shas[0])
    assert out["truncated"] is False
    assert "+line three" in "".join(out["chunks"])
    assert diff(project, sha=project.shas[0], path="sample.py") == out


@pytest.mark.parametrize(
    "query",
    [
        {"sha": "0" * 40},
        {"sha": "HEAD"},
        {"sha": "abc"},
        {"path": "other.py"},
        {"path": ":(glob)*"},
    ],
)
def test_diff_of_what_is_not_scanned(
    project: SimpleNamespace, query: dict[str, str]
) -> None:
    answer = diff(project, 404, **{"sha": project.shas[0], **query})
    assert answer["code"] == "diff_failed"


def test_diff_that_git_cannot_read(project: SimpleNamespace) -> None:
    ghost = "f" * 40
    with use_project(manual_ctx(project.root, project.slug)), project_session() as s:
        s.add(
            Commit(
                sha=ghost,
                parent_shas="",
                author_name="a",
                author_email="a@example.com",
                authored_at="2026-01-01T00:00:00+00:00",
                committed_at="2026-01-01T00:00:00+00:00",
                subject="gone",
                body="",
                files_changed=1,
                insertions=1,
                deletions=0,
                scanned_at="2026-05-01T00:00:00+00:00",
            )
        )
        s.commit()
    assert diff(project, 422, sha=ghost)["code"] == "diff_failed"


# ---- /results --------------------------------------------------------------


def test_one_bad_item_never_fails_the_others(project: SimpleNamespace) -> None:
    good, other = project.shas
    bad = [
        ({"sha": "abc", "text": "x"}, "abc", None, "bad_sha"),
        ({"sha": other, "text": "  \n"}, other, None, "empty"),
        ({"sha": other, "path": "a", "text": "x" * 64_001}, other, "a", "too_long"),
        ({"sha": other, "path": "a\nb", "text": "x"}, other, "a\nb", "bad_path"),
        ({"sha": other, "path": "b", "text": 3}, other, "b", "bad_item"),
        (
            {"sha": other, "path": "c", "text": "key ghp_" + "a" * 36},
            other,
            "c",
            "secret_like",
        ),
        ({"sha": good, "text": "again"}, good, None, "duplicate"),
        ("junk", None, None, "bad_item"),
        ({"sha": "\ud800", "text": "x"}, None, None, "bad_sha"),
    ]
    items = [{"sha": good, "text": "Adds a line."}, *[b[0] for b in bad]]
    out = post(project, items)
    assert out == {
        "filled": 1,
        "replaced": 0,
        "kept_target": 0,
        "missing_commit": 0,
        "rejected": [
            {"sha": sha, "path": path, "reason": reason} for _, sha, path, reason in bad
        ],
    }
    assert all(re.fullmatch(r"[a-z0-9_]+", r["reason"]) for r in out["rejected"])
    stored = texts(project.root, project.slug)
    assert stored[good] == ("Adds a line.", "claude-code:sonnet")
    assert stored[other] == (None, None)


def test_replace_overwrites_a_model_text(project: SimpleNamespace) -> None:
    sha = project.shas[0]
    item = {"sha": sha, "text": "First."}
    file_item = {"sha": sha, "path": "sample.py", "text": "The file."}
    assert post(project, [item, file_item])["filled"] == 2
    again = {"sha": sha, "text": "Second."}
    out = post(project, [again, {"sha": "1" * 40, "text": "x"}])
    assert (out["kept_target"], out["missing_commit"]) == (1, 1)
    out = post(project, [again], replace=True, model="claude-code:opus")
    assert out["replaced"] == 1
    assert texts(project.root, project.slug)[sha] == ("Second.", "claude-code:opus")


@pytest.mark.parametrize(
    "body",
    [
        {"model": "openai:x"},
        {"items": []},
        {"items": [{}] * 201},
        {"extra": 1},
    ],
)
def test_results_refuses_a_bad_request(project: SimpleNamespace, body: dict) -> None:
    payload = {
        "model": "claude-code:sonnet",
        "replace": False,
        "items": [{"sha": project.shas[0], "text": "secret words"}],
        **body,
    }
    response = project.client.post(f"{project.url}/describe/results", json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "bad_request"
    assert "secret words" not in response.text


def test_results_caps_the_body(project: SimpleNamespace) -> None:
    response = project.client.post(
        f"{project.url}/describe/results",
        content=b"x" * (describe_routes.RESULTS_MAX_BYTES + 1),
    )
    assert response.status_code == 413, response.text
    assert response.json()["code"] == "body_too_large"


def test_only_a_describing_scan_blocks_results(project: SimpleNamespace) -> None:
    item = [{"sha": project.shas[0], "text": "t"}]
    queue_run(project, analyze=True)
    assert post(project, item, 409)["code"] == "busy"
    end_runs()
    queue_run(project, analyze=False)
    assert post(project, item)["filled"] == 1


def test_a_locked_database_is_busy(
    project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("BEGIN", {}, Exception("database is locked"))

    monkeypatch.setattr(describe_routes, "_write_batch", locked)
    item = [{"sha": project.shas[0], "text": "t"}]
    assert post(project, item, 409)["code"] == "busy"


def test_the_audit_holds_counts_only(
    project: SimpleNamespace, audit_log: pytest.LogCaptureFixture
) -> None:
    work(project, begin=True)
    post(project, [{"sha": project.shas[0], "text": "words to keep private"}])
    found = [
        e
        for e in events(audit_log)
        if e["event"] in ("describe_run_started", "descriptions_posted")
    ]
    started, posted = found
    assert (started["commits"], started["files"], started["stubs"]) == (2, 0, 0)
    assert (posted["filled"], posted["rejected"]) == (1, 0)
    assert "words to keep private" not in audit_log.text
    assert project.shas[0] not in repr(found)


# ---- the shipped script against a served portal ----------------------------


@pytest.fixture
def served(env: SimpleNamespace) -> Iterator[SimpleNamespace]:
    """The portal under uvicorn, with one project whose switch is on."""
    port = _free_port()
    root = make_repo(env.shared, "demo")
    with live_portal(port), _http(port) as http:
        http.post("/api/portal/setup", json={"display_name": "Tess"})
        added = http.post(
            "/api/projects", json={"source": "local", "path": str(root)}
        ).json()
        slug = added["project"]["slug"]
        init = http.post(
            f"/api/projects/{slug}/init", json={"agents": [], "beta_skills": BETA}
        )
        assert init.status_code == 200 and init.json()["initialized"], init.text
        run_id = init.json()["initial_run_id"]
        url = f"/api/projects/{slug}/scans/{run_id}"
        wait_for(lambda: http.get(url).json()["status"] == "ok")
        yield SimpleNamespace(root=root, slug=slug, shas=seed(root, slug))


def test_the_script_describes_through_a_served_portal(
    served: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = served.root
    copy = root / ".claude" / "skills" / "wg-describe" / "describe_tool.py"
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(TOOL, copy)
    monkeypatch.chdir(root)
    monkeypatch.setattr(tool, "_claude_version", lambda: None)

    def run(*args: str, code: int = 0) -> str:
        assert tool.main(list(args)) == code, capsys.readouterr().out
        return capsys.readouterr().out

    assert "missing: 2 commits, 0 file slices" in run("count")
    begin(
        root, run, "start", "--scope", "missing", "--model", "sonnet", "--agents", "3"
    )
    out = run("next")
    ((folder, reads, _),) = agents(out)
    assert "+line three" in (folder / reads[0]).read_text()
    assert guard(root, "Read", folder / reads[0])[0] == "allow"
    answer(out)
    run("submit")
    assert "SAVED 2 of 2, 0 failed" in run("submit", "--post")
    assert "filled 2" in run("finish")
    assert texts(root, served.slug) == {
        served.shas[0]: ("Adds value 1.", "claude-code:sonnet"),
        served.shas[1]: ("Adds value 2.", "claude-code:sonnet"),
    }

    # A replacing run: the backup, then the new texts.
    out = run("start", "--scope", "all", "--model", "opus", "--agents", "3")
    assert "BACKUP written" in out
    target = re.search(r"file (/.*guard-test\.wgd) one", out)[1]
    guard(root, "Read", target)
    answer(run("next"), lambda n: f"Replaces value {n}.")
    run("submit", "--post")
    assert "replaced 2" in run("finish")
    assert texts(root, served.slug)[served.shas[0]] == (
        "Replaces value 1.",
        "claude-code:opus",
    )
