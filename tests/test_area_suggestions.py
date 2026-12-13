"""Tests for ``analyze/area_suggestions.py`` (plan 78 section 4.3, D9, D12, D14, D15).

Inputs come from an in-memory project DB and a throwaway git repository;
the call goes to an in-process stub client (no SDK, no network, no spend).
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine

from whygraph import core
from whygraph.core.config import AnalyzeConfig, AreaConfig, Config, area_errors
from whygraph.core.usage import use_usage_sink
from whygraph.db.models import Commit, CommitFileChange, Issue, PullRequest
from whygraph.services.llm import (
    CompletionRequest,
    CompletionResponse,
    LlmClient,
    LlmClientFactory,
)

from test_project_purpose import FAKE_GHP, GitRepo  # noqa: E402

from whygraph.analyze import area_suggestions as mod
from whygraph.analyze.area_suggestions import (
    AreaInputs,
    AreaSuggestInvalid,
    AreaSuggestNoInput,
    AreaSuggestion,
    check,
    codeowners_team_lines,
    gather,
    suggest,
)

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def _config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "_config", Config())


def _session(commits=()) -> Session:
    """One commit per ``(sha, [paths])``, authored now."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    now = NOW.isoformat()
    for sha, paths in commits:
        session.add(
            Commit(
                sha=sha,
                parent_shas="",
                author_name="a",
                author_email="a@example.com",
                authored_at=now,
                committed_at=now,
                subject="s",
                body="",
                files_changed=len(paths),
                insertions=1,
                deletions=0,
                scanned_at=now,
            )
        )
        session.flush()
        for path in paths:
            session.add(CommitFileChange(commit_sha=sha, path=path, change_type="M"))
    session.commit()
    return session


def _pr(session, number, *, title="t", labels=(), files=(), trusted=1, age_days=0):
    created = (NOW - timedelta(days=age_days)).isoformat()
    session.add(
        PullRequest(
            number=number,
            title=title,
            state="merged",
            created_at=created,
            updated_at=created,
            head_sha="h",
            base_ref="main",
            html_url=f"https://example.com/{number}",
            labels=json.dumps(list(labels)),
            files=json.dumps(list(files)),
            fetched_at=created,
            author_trusted=trusted,
        )
    )
    session.commit()


def _issue(session, number, labels):
    session.add(
        Issue(
            number=number,
            title="i",
            body="",
            state="open",
            created_at=NOW.isoformat(),
            updated_at=NOW.isoformat(),
            author="r",
            html_url=f"https://example.com/i/{number}",
            labels=json.dumps(labels),
            fetched_at=NOW.isoformat(),
        )
    )
    session.commit()


BILLING = [(f"b{i}", [f"src/billing/f{i}.py"]) for i in range(6)]
AUTH = [(f"a{i}", [f"src/auth/f{i}.py"]) for i in range(4)]


@pytest.fixture
def gr(tmp_path: Path) -> GitRepo:
    return GitRepo(tmp_path / "repo")


def _inputs(**kw) -> AreaInputs:
    values = dict(
        directories=[{"path": "src/billing/", "commits": 6}],
        tree=[],
        labels=[],
        labeler=None,
        codeowners=[],
        purpose=None,
        existing=[],
    )
    values.update(kw)
    return AreaInputs(**values)


# --- gather ------------------------------------------------------------------


def test_gather_sends_only_trusted_titles(gr) -> None:
    gr.write("x.txt", "x")
    gr.commit()
    session = _session(BILLING + AUTH)
    _pr(session, 1, title="Trusted billing change", files=["src/billing/f0.py"])
    _pr(session, 2, title="UNTRUSTED TITLE", files=["src/billing/f1.py"], trusted=0)
    _pr(session, 3, title="NULL TRUST TITLE", files=["src/billing/f1.py"], trusted=None)
    inputs = gather(session, gr.repo)
    blob = json.dumps(inputs.payload())
    assert "Trusted billing change" in blob
    assert "UNTRUSTED" not in blob and "NULL TRUST" not in blob
    billing = next(d for d in inputs.directories if d["path"] == "src/billing/")
    assert billing["titles"] == ["Trusted billing change"]


def test_gather_reads_head_only_and_redacts(gr) -> None:
    gr.write(
        "src/billing/README.md",
        f"# Billing\n\nInvoices and payments.\napi_key = {FAKE_GHP}\n\nMore.\n",
    )
    gr.commit()
    # Working-tree-only README: never read.
    (gr.root / "src/auth").mkdir(parents=True)
    (gr.root / "src/auth/README.md").write_text("WORKTREE ONLY TEXT\n")
    inputs = gather(_session(BILLING + AUTH), gr.repo)
    blob = json.dumps(inputs.payload())
    billing = next(d for d in inputs.directories if d["path"] == "src/billing/")
    assert billing["text"] == "Invoices and payments."
    assert "WORKTREE ONLY" not in blob
    assert FAKE_GHP not in blob


def test_gather_directory_text_order_and_manifests(gr) -> None:
    gr.write("src/billing/__init__.py", '"""Billing engine.\n\nDetails."""\n')
    gr.write(
        "src/auth/package.json",
        json.dumps(
            {"name": "auth", "description": "Sign-in", "dependencies": {"x": 1}}
        ),
    )
    gr.commit()
    inputs = gather(_session(BILLING + AUTH), gr.repo)
    texts = {d["path"]: d.get("text") for d in inputs.directories}
    assert texts["src/billing/"] == "Billing engine."
    assert texts["src/auth/"] == "name: auth; description: Sign-in"


def test_gather_cut_order(gr, monkeypatch) -> None:
    gr.write("x.txt", "x")
    gr.commit()
    session = _session(BILLING + AUTH)
    for i in range(3):
        _pr(session, i + 1, title="T" * 150, files=[f"src/billing/f{i}.py"])
    full = gather(session, gr.repo)
    for d in full.directories:
        d["text"] = "X" * 500
    base = mod._size(full)

    def cut_to(limit):
        inputs = dataclasses.replace(
            full,
            directories=[dict(d) for d in full.directories],
            codeowners=list(full.codeowners),
            labels=list(full.labels),
        )
        return mod._fit(inputs, limit)

    # Just under the full size: a text goes, the titles stay.
    less = cut_to(base - 10)
    assert any("text" not in d for d in less.directories)
    assert any("titles" in d for d in less.directories)
    # Texts alone are not enough: titles go next, every directory stays.
    no_text = cut_to(base - 500 * len(full.directories) - 10)
    assert all("text" not in d for d in no_text.directories)
    assert len(no_text.directories) == len(full.directories)
    # A tiny limit drops directories from the tail, keeping the busiest.
    tiny = cut_to(10)
    assert [d["path"] for d in tiny.directories] == [full.directories[0]["path"]]


def test_gather_without_commits_raises(gr) -> None:
    with pytest.raises(AreaSuggestNoInput):
        gather(_session([("top", ["README.md"])]), gr.repo)


def test_gather_purpose_note_and_existing(gr) -> None:
    gr.write("x.txt", "x")
    gr.commit()
    inputs = gather(
        _session(BILLING),
        gr.repo,
        existing=[AreaConfig(name="auth", description="", paths=("src/auth/",))],
        purpose="A tool for PURPOSE-TEXT.\nSecond line.",
    )
    payload = inputs.payload()
    assert payload["project_purpose"] == "A tool for PURPOSE-TEXT. Second line."
    assert payload["existing_areas"] == [{"name": "auth", "paths": ["src/auth/"]}]
    # The purpose note survives the cut.
    tiny = mod._fit(inputs, 10)
    assert tiny.purpose == payload["project_purpose"]
    assert "project_purpose" not in gather(_session(BILLING), gr.repo).payload()


def test_gather_labeler_and_codeowners(gr) -> None:
    gr.write(
        ".github/labeler.yml", f"billing:\n  - src/billing/**\ntoken: {FAKE_GHP}\n"
    )
    gr.write(
        ".github/CODEOWNERS",
        "# owners\n"
        "/src/billing/ @acme/payments @alice dev@example.com\n"
        "/src/auth/ @bob\n"
        "docs/ @acme/docs-team  # docs\n",
    )
    gr.commit()
    inputs = gather(_session(BILLING), gr.repo)
    assert "src/billing/**" in inputs.labeler
    assert FAKE_GHP not in inputs.labeler
    assert inputs.codeowners == [
        "/src/billing/ @acme/payments",
        "docs/ @acme/docs-team",
    ]
    blob = json.dumps(inputs.payload())
    assert "@alice" not in blob and "@bob" not in blob and "example.com" not in blob


def test_gather_symlinked_codeowners_not_read(gr) -> None:
    gr.write("owners.txt", "/src/billing/ @acme/payments\n")
    gr.symlink("CODEOWNERS", "owners.txt")
    gr.commit()
    assert gather(_session(BILLING), gr.repo).codeowners == []


def test_codeowners_team_lines_cap() -> None:
    text = "\n".join(f"/d{i}/ @org/t" for i in range(300))
    assert len(codeowners_team_lines(text)) == mod.CODEOWNERS_MAX_LINES


def test_gather_label_counts(gr) -> None:
    gr.write("x.txt", "x")
    gr.commit()
    session = _session(BILLING + AUTH)
    for i in range(4):
        _pr(
            session,
            i + 1,
            labels=["area/billing", "Type: Bug"],
            files=[f"src/billing/f{i}.py"],
        )
    rows = gather(session, gr.repo).labels
    labels = {r["label"]: r for r in rows}
    assert "Type: Bug" not in labels
    assert labels["area/billing"]["prs"] == 4
    assert {"path": "src/billing/", "share": 1.0} in labels["area/billing"][
        "directories"
    ]


# --- suggest -----------------------------------------------------------------


class _Stub(LlmClient):
    provider = "stub"
    answer = '{"areas": []}'
    finish_reason: str | None = "stop"
    instances: list = []

    def __init__(self, *, model: str = "stub-1") -> None:
        super().__init__(model=model)
        self.requests: list[CompletionRequest] = []
        _Stub.instances.append(self)

    @classmethod
    def from_config(cls, config, **overrides):
        return cls(model=config.model, **overrides)

    def preflight(self) -> None:
        pass

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        return CompletionResponse(
            text=type(self).answer,
            model="served",
            provider=self.provider,
            input_tokens=900,
            output_tokens=90,
            finish_reason=type(self).finish_reason,
        )


@dataclasses.dataclass(frozen=True)
class _StubConfig:
    model: str = "stub-default"


class _Sink:
    def __init__(self) -> None:
        self.records: list = []

    def record(self, rec) -> None:
        self.records.append(rec)

    def blocked_scope(self):
        return None


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(_Stub, "instances", [])
    monkeypatch.setattr(_Stub, "finish_reason", "stop")
    factory = LlmClientFactory()
    factory.register("stub", _Stub, config=_StubConfig())
    return factory


def _suggest(factory, answer, sink=None, model="chosen-model"):
    _Stub.answer = answer
    with use_usage_sink(sink if sink is not None else _Sink()):
        return suggest(
            _inputs(),
            config=Config(analyze=AnalyzeConfig(provider="openai")),
            provider="stub",
            model=model,
            factory=factory,
        )


def test_suggest_uses_requested_model_and_records_usage(stub) -> None:
    sink = _Sink()
    result = _suggest(stub, '{"areas": [{"name": "x"}]}', sink)
    (client,) = _Stub.instances
    assert client.model == "chosen-model"
    assert result.model == "chosen-model" and result.provider == "stub"
    assert result.areas == [{"name": "x"}]
    (rec,) = sink.records
    assert rec.task == "analyze" and rec.subject == mod.SUBJECT
    (request,) = client.requests
    assert request.max_retries == 0
    assert "<repo_data_" in request.messages[-1].content


def test_suggest_records_usage_before_a_non_json_answer(stub) -> None:
    sink = _Sink()
    with pytest.raises(AreaSuggestInvalid) as err:
        _suggest(stub, "not json", sink)
    assert len(sink.records) == 1
    assert (err.value.tokens_in, err.value.tokens_out) == (900, 90)
    assert err.value.error_code == "area_suggest_invalid"


@pytest.mark.parametrize(
    "answer", ['[{"name": "x"}]', '{"areas": "x"}', '{"other": 1}']
)
def test_suggest_wrong_top_level_shape(stub, answer) -> None:
    with pytest.raises(AreaSuggestInvalid):
        _suggest(stub, answer)


def test_suggest_cut_answer(stub, monkeypatch) -> None:
    monkeypatch.setattr(_Stub, "finish_reason", "length")
    with pytest.raises(AreaSuggestInvalid):
        _suggest(stub, '{"areas": []}')


# --- check -------------------------------------------------------------------


def _check(items, session=None, existing=()):
    session = session if session is not None else _session(BILLING + AUTH)
    sug = AreaSuggestion(
        areas=items, provider="p", model="m", tokens_in=1, tokens_out=1
    )
    return check(sug, session, existing=existing)


def _area(name="billing", paths=("src/billing/",), labels=(), description="Pays."):
    return {
        "name": name,
        "paths": list(paths),
        "labels": list(labels),
        "description": description,
    }


def test_check_paths() -> None:
    out = _check(
        [
            _area(paths=["src/billing/", "src/nowhere/", "src/billing/f1.py"]),
            _area(name="ghost", paths=["src/ghost/"]),
        ]
    )
    assert [a["name"] for a in out.areas] == ["billing"]
    assert out.areas[0]["paths"] == ["src/billing/"]
    assert out.dropped["paths"] == 2 and out.dropped["areas"] == 1


NESTED = [
    ("n0", ["web/src/app.ts"]),
    ("n1", ["web/src/ui/button.ts"]),
    ("n2", ["web/src/portal/page.ts"]),
    ("n3", ["web/README.md"]),
    ("n4", ["webapp/main.ts"]),
]


def test_check_removes_paths_covered_in_the_same_area() -> None:
    session = _session(NESTED)
    out = _check(
        [
            _area(
                name="web",
                paths=["web/src/ui/", "web/", "web/src/", "webapp/", "web/README.md"],
            ),
            _area(name="portal", paths=["web/src/portal/"]),
            _area(name="code", paths=["web/src", "web/src/ui/", "web/src/app.ts"]),
        ],
        session,
    )
    paths = {a["name"]: a["paths"] for a in out.areas}
    assert paths["web"] == ["web/", "webapp/"]
    # Another area may sit inside a wider one: overlap across areas stays.
    assert paths["portal"] == ["web/src/portal/"]
    # A path without the slash covers that path's folder too.
    assert paths["code"] == ["web/src"]
    # A covered path is redundant, not wrong: it is not counted as dropped.
    assert out.dropped == {"areas": 0, "paths": 0, "labels": 0, "descriptions": 0}


def test_check_removes_covered_paths_before_the_cap() -> None:
    files = [(f"d{i}", [f"lib/m{i}/x.py"]) for i in range(25)]
    session = _session(files)
    many = [f"lib/m{i}/" for i in range(25)]
    out = _check([_area(name="lib", paths=[*many, "lib/"])], session)
    assert out.areas[0]["paths"] == ["lib/"]
    assert out.dropped["paths"] == 0


def test_check_labels_stored_spelling_and_prefix() -> None:
    session = _session(BILLING)
    _pr(session, 1, labels=["Area/Billing", "Type: Bug"], files=["src/billing/f0.py"])
    _issue(session, 1, ["payments"])
    out = _check(
        [_area(labels=["area/billing", "PAYMENTS", "type: bug", "invented"])], session
    )
    assert out.areas[0]["labels"] == ["Area/Billing", "payments"]
    assert out.dropped["labels"] == 2


def test_check_names() -> None:
    out = _check(
        [
            _area(name="Billing Core"),
            _area(name="token"),
            _area(name="billing_core"),
            _area(name="auth", paths=["src/auth/"]),
            _area(name="bad/name"),
        ],
        existing=["auth"],
    )
    assert [a["name"] for a in out.areas] == ["billing-core"]
    assert out.dropped["areas"] == 4


def test_check_descriptions() -> None:
    long = ("word " * 60).strip()
    out = _check(
        [
            _area(name="a1", description="See https://evil.example"),
            _area(name="a2", description="Uses `eval`"),
            _area(name="a3", description="<b>bold</b>"),
            _area(name="a4", description=long),
            _area(name="a5", description="Line one\nline two"),
            _area(name="a6", description="hidden​char"),
        ]
    )
    descs = {a["name"]: a["description"] for a in out.areas}
    assert descs["a1"] == descs["a2"] == descs["a3"] == descs["a6"] == ""
    assert len(descs["a4"]) <= 200 and descs["a4"].endswith("word")
    assert descs["a5"] == "Line one line two"
    assert out.dropped["descriptions"] == 4


def test_check_caps_at_twelve_and_stays_valid() -> None:
    out = _check([_area(name=f"area-{i}") for i in range(15)])
    assert len(out.areas) == 12
    assert out.dropped["areas"] == 3
    for a in out.areas:
        assert area_errors(a["name"], {k: v for k, v in a.items() if k != "name"}) == []


def test_check_shape_drops_bad_items_and_ignores_extras() -> None:
    out = _check(
        [
            {"name": "x", "paths": "src/billing/"},
            "not an object",
            {"name": "billing", "paths": ["src/billing/"], "extra": 1},
            {"name": "y", "paths": [1]},
        ]
    )
    assert [a["name"] for a in out.areas] == ["billing"]
    assert out.dropped["areas"] == 3


def test_check_drops_prefixed_label() -> None:
    session = _session(BILLING)
    _pr(session, 1, labels=["Type: Bug", "kind/bug"], files=["src/billing/f0.py"])
    out = _check([_area(labels=["Type: Bug", "kind/bug"])], session)
    assert out.areas[0]["labels"] == []
    assert out.dropped["labels"] == 2


def test_check_rejects_unsafe_paths() -> None:
    out = _check([_area(paths=["../etc/", "/abs/", "src/billing/"])])
    assert out.areas[0]["paths"] == ["src/billing/"]
    assert out.dropped["paths"] == 2
