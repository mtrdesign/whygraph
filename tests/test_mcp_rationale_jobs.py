"""Tests for the background card generation jobs (plan 81 section 4.2).

``_start_generation`` is called directly: nothing calls it yet. The
generator is gated by an ``Event``, and every wait has a timeout, so no
test sleeps for a fixed time.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from whygraph.analyze import AnalyzeError, CommitEvidence, Rationale
from whygraph.db import get_session

from test_mcp_rationale import (
    _BlockedSink,
    _db_commit,
    _evidence,
    _fake_describes,
    _FakeGenerator,
    _ring_evidence,
    _row,
    _seed_undescribed,
    _store_row,
    _target,
)

_WAIT = 10.0


class _Gated:
    """What :func:`_gated_generator` records, and how its ``generate`` behaves.

    ``gate`` holds each ``generate`` until it is set; ``started`` is set when
    one is inside; ``calls`` lists the level of each bundle rendered and
    ``shas`` the sorted SHAs of each call's evidence; ``raises`` is raised
    once the gate opens. ``hold(level, shas)``, when set, decides which
    calls the gate holds (the others pass at once). ``name_purpose`` makes
    each card's ``purpose`` the space-joined sorted SHAs it was built from.
    """

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.started = threading.Event()
        self.calls: list[str] = []
        self.shas: list[tuple[str, ...]] = []
        self.lock = threading.Lock()
        self.raises: BaseException | None = None
        self.hold = None
        self.name_purpose = False


def _gated_generator(
    monkeypatch: pytest.MonkeyPatch,
    *,
    open_gate: bool = False,
    raises: BaseException | None = None,
) -> _Gated:
    """Patch the generator with a gated :class:`_FakeGenerator`; return its state."""
    gated = _Gated()
    gated.raises = raises
    if open_gate:
        gated.gate.set()

    class _GatedGenerator(_FakeGenerator):
        def generate(
            self,
            evidence: Sequence[CommitEvidence],
            *,
            bundle: object = None,
            **_: object,
        ) -> Rationale:
            level = getattr(bundle, "level", "")
            shas = tuple(sorted(item.commit.sha for item in evidence))
            with gated.lock:
                gated.calls.append(level)
                gated.shas.append(shas)
            gated.started.set()
            if gated.hold is None or gated.hold(level, shas):
                gated.gate.wait(30)
            if gated.raises is not None:
                raise gated.raises
            card = super().generate(evidence)
            if gated.name_purpose:
                card = dataclasses.replace(card, purpose=" ".join(shas))
            return card

    monkeypatch.setattr("whygraph.mcp.rationale.RationaleGenerator", _GatedGenerator)
    return gated


def _described(count: int, *, start: int = 1) -> list[str]:
    """``count`` described commit rows; their SHAs, newest first."""
    shas = [f"{n + start:040x}" for n in range(count)]
    with get_session() as session:
        for n, sha in enumerate(shas):
            session.add(
                _db_commit(sha, committed_at=f"2026-01-{28 - n:02d}T00:00:00+00:00")
            )
    return shas


def _other_target():  # noqa: ANN202
    from whygraph.mcp.targets import Target

    return Target(path="sample.py", line_start=1, line_end=2, qualified_name=None)


def _row_of(target):  # noqa: ANN001, ANN202
    from whygraph.core import get_config
    from whygraph.mcp.rationale_cache import lookup_exact

    return lookup_exact(target, *get_config().cache_identity("rationale"))


def _identity() -> tuple[str, str | None]:
    from whygraph.core import get_config

    return get_config().cache_identity("rationale")


def _start(
    evidence: list[CommitEvidence],
    *,
    target=None,  # noqa: ANN001
    level: str = "medium",
    seen=None,  # noqa: ANN001
    min_depth: str | None = None,
    before_generate=None,  # noqa: ANN001
    owner: int | None = None,
    owner_max: int | None = None,
):  # noqa: ANN202
    from whygraph.mcp.rationale import _start_generation

    return _start_generation(
        target if target is not None else _target(),
        evidence,
        *_identity(),
        level,
        seen,
        before_generate=before_generate,
        min_depth=min_depth or level,
        allow_description=None,
        review_scope=None,
        target_range=None,
        owner=owner,
        owner_max=owner_max,
    )


def _key(target=None, level: str = "medium"):  # noqa: ANN001, ANN202
    from whygraph.mcp.rationale import _generation_key

    return _generation_key(
        target if target is not None else _target(), *_identity(), level
    )


def _finished(job):  # noqa: ANN001, ANN202
    assert job.done.wait(_WAIT)
    return job.outcome


def test_a_job_generates_stores_and_leaves_the_registry_and_a_second_start_joins(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    evidence = _evidence(_described(2))
    charged: list[str] = []

    job, started = _start(evidence, before_generate=lambda: charged.append("a"))
    assert started is True
    assert gated.started.wait(_WAIT)
    assert job.phase == 3 and job.running is True
    assert list(rationale._generations) == [(job.key, job.fingerprint)]

    joined = _start(evidence, before_generate=lambda: charged.append("b"))
    shallower = _start(
        evidence, level="low", before_generate=lambda: charged.append("c")
    )
    gated.gate.set()
    outcome = _finished(job)

    assert joined == (job, False) and shallower == (job, False)
    assert charged == ["a"]  # a joiner is charged nothing
    assert isinstance(outcome, rationale.Generated)
    assert (outcome.level, outcome.waiting, outcome.completing, outcome.lifted) == (
        "medium",
        (),
        False,
        False,
    )
    row = _row()
    assert row is not None and row.cached_at == outcome.cached_at
    assert row.depth == 1 and row.deferred_shas == ""
    assert gated.calls == ["medium"]
    assert rationale._generations == {}
    assert rationale._running_generation(job.key, job.fingerprint) is None


def test_a_refused_starter_releases_its_joiner_at_once(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    evidence = _evidence(_described(2))
    entered, go = threading.Event(), threading.Event()
    raised: list[BaseException] = []

    def refuse() -> None:
        entered.set()
        go.wait(_WAIT)
        raise RuntimeError("hourly card limit reached")

    def starter() -> None:
        try:
            _start(evidence, before_generate=refuse)
        except RuntimeError as exc:
            raised.append(exc)

    thread = threading.Thread(target=starter)
    thread.start()
    assert entered.wait(_WAIT)
    job, started = _start(evidence, before_generate=lambda: None)
    go.set()
    thread.join(_WAIT)

    assert started is False
    assert _finished(job) == rationale.REFUSED
    assert [str(exc) for exc in raised] == ["hourly card limit reached"]
    assert rationale._generations == {}
    assert gated.calls == []

    # The joiner then starts its own job under its own budget.
    own, started = _start(evidence, before_generate=lambda: None)
    assert started is True and own is not job
    assert isinstance(_finished(own), rationale.Generated)
    assert gated.calls == ["medium"]


def test_a_spawn_that_raises_leaves_no_registry_entry(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.mcp import rationale

    evidence = _evidence(_described(1))

    def no_thread(fn: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(rationale, "_spawn", no_thread)

    with pytest.raises(RuntimeError, match="new thread"):
        _start(evidence)
    assert rationale._generations == {}


def test_a_full_registry_or_an_owner_at_its_cap_is_busy(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    evidence = _evidence(_described(2))
    monkeypatch.setattr(rationale, "GENERATIONS_PENDING_MAX", 2)
    try:
        first, _ = _start(evidence, owner=1, owner_max=1)
        assert _start(evidence, target=_other_target(), owner=1, owner_max=1) is None
        second, started = _start(evidence, target=_other_target(), owner=2, owner_max=1)
        assert started is True
        assert _start(evidence, level="low", target=_other_target()) == (
            second,
            False,
        )
        # Two registered: a start of new lines is busy.
        from whygraph.mcp.targets import Target

        assert (
            _start(
                evidence,
                target=Target(
                    path="sample.py", line_start=2, line_end=3, qualified_name=None
                ),
            )
            is None
        )
    finally:
        gated.gate.set()
    assert isinstance(_finished(first), rationale.Generated)
    assert isinstance(_finished(second), rationale.Generated)
    assert rationale._generation_failures == {}


def test_a_queued_job_ends_on_its_own_lookup_and_is_not_a_running_one(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    monkeypatch.setattr(rationale, "GENERATIONS_MAX", 1)
    rationale._reset_completions()
    gated = _gated_generator(monkeypatch)
    evidence = _evidence(_described(2))
    try:
        running, _ = _start(evidence, target=_other_target())
        assert gated.started.wait(_WAIT)
        queued, started = _start(evidence)
        assert started is True
        fp = running.fingerprint
        assert rationale._running_generation(queued.key, fp) is None
        assert rationale._running_generation(running.key, fp) is running
        # A shallower blocking caller of the running job's lines joins it,
        # and only with the same Ring 0.
        low = _key(_other_target(), level="low")
        assert rationale._running_generation(low, fp) is running
        assert rationale._running_generation(low, "0" * 64) is None
        # The queued job's card is stored meanwhile (an inline caller).
        _store_row(evidence, depth=1, purpose="stored meanwhile")
    finally:
        gated.gate.set()

    assert isinstance(_finished(running), rationale.Generated)
    outcome = _finished(queued)
    assert isinstance(outcome, rationale.Hit)
    assert outcome.row.rationale.purpose == "stored meanwhile"
    assert gated.calls == ["medium"]  # the running job's call only
    assert rationale._generations == {}


def test_a_provider_error_is_remembered_and_a_success_forgets_it(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_cache import ring0_fingerprint

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(
        monkeypatch, open_gate=True, raises=AnalyzeError("model unavailable")
    )
    evidence = _evidence(_described(2))
    fingerprint = ring0_fingerprint(evidence)

    job, _ = _start(evidence)
    outcome = _finished(job)

    assert isinstance(outcome, AnalyzeError)
    assert rationale._recent_failure(job.key, fingerprint) == "provider_error"
    assert rationale._recent_failure(job.key, "0" * 64) is None
    assert _row() is None
    assert rationale._generations == {}
    error = rationale._waiter_error(outcome)
    assert isinstance(error, rationale.RationaleGenerationError)
    assert error.code == "provider_error" and error.__cause__ is outcome

    gated.raises = None
    again, started = _start(evidence)
    assert started is True
    assert isinstance(_finished(again), rationale.Generated)
    assert rationale._recent_failure(job.key, fingerprint) is None
    assert rationale._generation_failures == {}

    # An entry past the cooldown is ignored and pruned.
    old = time.monotonic() - rationale.CARD_RETRY_COOLDOWN_SEC - 1
    rationale._generation_failures[(job.key, fingerprint)] = (old, "provider_error")
    assert rationale._recent_failure(job.key, fingerprint) is None
    assert rationale._generation_failures == {}


def test_a_non_provider_error_is_the_outcome_and_records_no_failure(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale
    from whygraph.services.git import GitError

    monkeypatch.chdir(temp_git_repo)
    _gated_generator(monkeypatch, open_gate=True, raises=GitError("bad object"))
    evidence = _evidence(_described(2))

    job, _ = _start(evidence)
    outcome = _finished(job)

    assert isinstance(outcome, GitError)
    assert rationale._generation_failures == {}
    assert rationale._generations == {}
    assert _row() is None
    error = rationale._waiter_error(outcome)
    assert isinstance(error, rationale.RationaleGenerationError)
    assert error.__cause__ is outcome


def test_a_budget_blocked_before_the_generate_stores_nothing(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.core.usage import use_usage_sink
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    evidence = _evidence(_described(2))

    with use_usage_sink(_BlockedSink("org")):
        job, _ = _start(evidence)
    outcome = _finished(job)

    assert isinstance(outcome, rationale.GenerationNotPermitted)
    assert (outcome.reason, outcome.scope) == ("budget_exceeded", "org")
    assert gated.calls == []
    assert _row() is None
    assert rationale._generations == {}
    first, second = rationale._waiter_error(outcome), rationale._waiter_error(outcome)
    assert first is not outcome and second is not outcome and first is not second
    for error in (first, second):
        assert isinstance(error, rationale.GenerationNotPermitted)
        assert (error.reason, error.scope, error.code) == (
            "budget_exceeded",
            "org",
            "budget_exceeded",
        )
        assert str(error) == str(outcome)


def test_a_jobs_partial_card_starts_its_completion(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale
    from whygraph.mcp.evidence import drain_describes

    monkeypatch.chdir(temp_git_repo)
    fake = _fake_describes(monkeypatch)
    fake.unavailable = True
    gated = _gated_generator(monkeypatch, open_gate=True)
    shas = _seed_undescribed(2)
    completed: list[int | None] = []

    def complete(*args: object, depth: int | None = None, **kwargs: object) -> None:
        completed.append(depth)

    monkeypatch.setattr(rationale, "_complete_partial", complete)

    job, _ = _start(_evidence(shas))
    outcome = _finished(job)
    assert drain_describes(timeout=30)

    assert isinstance(outcome, rationale.Generated)
    assert outcome.waiting == tuple(sorted(shas))
    assert outcome.completing is True
    assert completed == [1]
    assert _row().deferred_shas == " ".join(sorted(shas))
    assert gated.calls == ["medium"]


def test_a_generation_runs_while_a_completion_of_the_key_is_running(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    evidence = _evidence(_described(2))
    key = _key()
    with rationale._completions_lock:
        rationale._completions_running.add(key)
        rationale._completion_attempts[key] = time.monotonic()

    job, started = _start(evidence)

    assert started is True
    assert isinstance(_finished(job), rationale.Generated)
    assert gated.calls == ["medium"]
    assert _row() is not None


def _seed_ring(evidence: list[CommitEvidence]) -> None:
    """Store a DB row for each commit of ``evidence`` (the job reads fresh rows)."""
    with get_session() as session:
        for item in evidence:
            session.add(
                _db_commit(item.commit.sha, committed_at=item.commit.committed_at)
            )


@pytest.mark.parametrize("pass_seen", [True, False])
def test_a_low_job_for_an_unchanged_medium_row_runs_at_medium(
    pass_seen: bool,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lift at the start, and again after the job's own lookup."""
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_cache import lookup_card

    gated = _gated_generator(monkeypatch, open_gate=True)
    _store_row(_ring_evidence(), depth=1, purpose="medium card")
    evidence = _ring_evidence([3, 2, 1])  # context-stale: a miss at any depth
    _seed_ring(evidence)
    seen = lookup_card(_target(), evidence, *_identity(), min_depth="low").seen
    assert seen is not None and seen.depth == 1

    job, _ = _start(evidence, level="low", seen=seen if pass_seen else None)
    outcome = _finished(job)

    assert isinstance(outcome, rationale.Generated)
    assert (outcome.level, outcome.lifted) == ("medium", True)
    assert gated.calls == ["medium"]
    row = _row()
    assert row.depth == 1 and row.rationale.purpose != "medium card"


def test_stopping_the_project_ends_queued_and_running_jobs_and_stores_nothing(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale
    from whygraph.mcp.evidence import stop_describes

    monkeypatch.chdir(temp_git_repo)
    monkeypatch.setattr(rationale, "GENERATIONS_MAX", 1)
    rationale._reset_completions()
    gated = _gated_generator(monkeypatch)
    evidence = _evidence(_described(2))
    try:
        running, _ = _start(evidence, target=_other_target())
        assert gated.started.wait(_WAIT)
        queued, _ = _start(evidence)
        stop_describes(whygraph_db_initialized)
        # Queued: it sees the stop within a tick, without the provider call.
        assert queued.done.wait(_WAIT)
        assert queued.outcome == rationale.STOPPED
        assert not running.done.is_set()
    finally:
        gated.gate.set()

    assert _finished(running) == rationale.STOPPED
    assert gated.calls == ["medium"]
    assert _row() is None and _row_of(_other_target()) is None
    assert rationale._generations == {}

    # The project's next job gets a fresh stop event and runs normally.
    after, started = _start(evidence)
    assert started is True
    assert isinstance(_finished(after), rationale.Generated)
    assert _row() is not None


# ---- plan 81 section 4.3: the bounded wait and the fallback answer ---------

_ARGS = {"path": "sample.py", "line_start": 1, "line_end": 3}
_FAST_WAIT = 0.2
_COMMIT_KEYS = {
    "sha",
    "llm_description",
    "subject",
    "author",
    "date",
    "lines",
    "source",
    "pull_requests",
    "issues",
    "body",
}


def _tool(**kwargs: object) -> dict:
    from whygraph.mcp.rationale import _rationale_brief_tool

    return dict(_rationale_brief_tool(**{**_ARGS, **kwargs}))  # type: ignore[arg-type]


def _tool_on_worker_thread(**kwargs: object) -> dict:
    """Call the registered tool the way ``offload`` does: on an anyio worker thread."""
    import functools

    import anyio
    import anyio.to_thread

    async def _main() -> dict:
        return await anyio.to_thread.run_sync(functools.partial(_tool, **kwargs))

    return anyio.run(_main)


def _fast(monkeypatch: pytest.MonkeyPatch, wait: float = _FAST_WAIT) -> None:
    monkeypatch.setattr("whygraph.mcp.rationale.CARD_WAIT_SEC", wait)


def _force_full_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from whygraph import core

    config = core._config
    monkeypatch.setattr(
        core,
        "_config",
        dataclasses.replace(
            config,
            rationale=dataclasses.replace(config.rationale, force_full_cards=True),
        ),
    )


def _only_job():  # noqa: ANN202
    from whygraph.mcp import rationale

    jobs = list(rationale._generations.values())
    assert len(jobs) == 1
    return jobs[0]


def _recorded(monkeypatch: pytest.MonkeyPatch, name: str) -> list:
    """Wrap ``rationale.<name>``; return the list of its results."""
    from whygraph.mcp import rationale

    real = getattr(rationale, name)
    results: list = []

    def wrapper(*args: object, **kwargs: object):  # noqa: ANN202
        result = real(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(rationale, name, wrapper)
    return results


def _until(condition, timeout: float = _WAIT) -> bool:  # noqa: ANN001
    """Poll ``condition`` (a thread's progress, no event to wait on) for at most ``timeout``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


def _in_thread(fn, results: list) -> threading.Thread:  # noqa: ANN001
    def run() -> None:
        try:
            results.append(fn())
        except BaseException as exc:  # noqa: BLE001 - asserted by the test
            results.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _output_schema() -> dict:
    import asyncio

    from whygraph.mcp import server as mcp_server

    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    return tools["whygraph_rationale_brief"].outputSchema


def _validate(answer: dict) -> None:
    import json

    import jsonschema

    jsonschema.validate(json.loads(json.dumps(answer, default=str)), _output_schema())


def test_card_wait_for_names_the_fast_intents_unless_full_cards_are_forced(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_depth import FAST_INTENTS

    assert FAST_INTENTS == ("edit", "refactor", "delete")
    assert rationale.CARD_WAIT_SEC == 10
    for intent in FAST_INTENTS:
        assert rationale.card_wait_for(intent) == 10
    for intent in ("explain", "plan", "review", None, "other"):
        assert rationale.card_wait_for(intent) is None
    _fast(monkeypatch, 0.25)  # read at call time
    assert rationale.card_wait_for("edit") == 0.25
    _force_full_cards(monkeypatch)
    assert rationale.card_wait_for("edit") is None


def test_a_cold_edit_miss_answers_generating_and_the_job_stores_the_card(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from test_mcp_rationale import _seed_two_commits

    from whygraph.mcp import rationale

    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch)
    gated = _gated_generator(monkeypatch)
    note = {"id": 7, "kind": "constraint", "body": "keep it small"}
    plan = {"stem": "p1", "title": "a plan"}
    monkeypatch.setattr(rationale, "notes_for_target", lambda target: [note])
    monkeypatch.setattr(rationale, "guarded_plans_for", lambda *a, **k: [plan])
    caplog.set_level("INFO", logger="whygraph.mcp.rationale")
    try:
        began = time.monotonic()
        answer = _tool(intent="edit")
        elapsed = time.monotonic() - began
        job = _only_job()
    finally:
        gated.gate.set()

    assert elapsed < 5
    assert answer["status"] == "generating"
    assert answer["completing"] is True
    assert answer["target"] == {**_ARGS, "qualified_name": None}
    assert len(answer["commits"]) == 2 and answer["commits_omitted"] == 0
    assert all(set(c) == _COMMIT_KEYS for c in answer["commits"])
    assert answer["commits"][0]["lines"] is not None
    assert not {"evidence", "purpose", "reason", "error_code"} & set(answer)
    assert answer["notes"] == [note] and answer["plans"] == [plan]
    _validate(answer)
    lines = [r.getMessage() for r in caplog.records if "card read" in r.getMessage()]
    assert lines and " outcome=generating intent=edit " in lines[-1]

    assert isinstance(_finished(job), rationale.Generated)
    assert _row() is not None
    assert rationale._generations == {}
    again = _tool(intent="edit")
    assert "status" not in again and again["generated"] is False
    assert gated.calls == ["medium"]


def test_a_fast_job_returns_the_full_card_with_its_progress(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import (
        _fake_ctx,
        _install_stub_descriptor,
        _seed_two_commits_with_nulls,
    )

    _seed_two_commits_with_nulls(temp_git_repo)
    _install_stub_descriptor(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch, _WAIT)
    gated = _gated_generator(monkeypatch, open_gate=True)
    ctx, session, _ = _fake_ctx("tok-1")

    card = _tool_on_worker_thread(intent="edit", ctx=ctx)

    assert "status" not in card
    assert card["purpose"] == "Holds two sample lines."
    assert card["generated"] is True and card["partial"] is False
    assert session.progress == [
        ("tok-1", 1.0, 3.0, "evidence collected (2 commits)", "req-7"),
        ("tok-1", 2.0, 3.0, "describing 2 commits", "req-7"),
        ("tok-1", 3.0, 3.0, "generating card", "req-7"),
    ]
    assert gated.calls == ["medium"]


def test_two_concurrent_cold_reads_make_one_generation(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(2)
    results: list = []
    try:
        first = _in_thread(lambda: _rc(_evidence(shas), wait_sec=_WAIT), results)
        assert gated.started.wait(_WAIT)
        second = _in_thread(lambda: _rc(_evidence(shas), wait_sec=_WAIT), results)
        assert _until(lambda: len(starts) == 2)
    finally:
        gated.gate.set()
    first.join(_WAIT)
    second.join(_WAIT)

    assert [started for _job, started in starts] == [True, False]
    assert starts[0][0] is starts[1][0]
    assert sorted(card["generated"] for card in results) == [False, True]
    assert gated.calls == ["medium"]


@pytest.mark.parametrize(
    ("intent", "full_cards"),
    [("explain", False), ("plan", False), (None, False), ("edit", True)],
)
def test_blocking_intents_and_forced_full_cards_never_answer_generating(
    intent: str | None,
    full_cards: bool,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _seed_two_commits

    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch, 0)  # a fast read could not wait at all
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")
    if full_cards:
        _force_full_cards(monkeypatch)

    card = _tool(intent=intent)

    assert "status" not in card and card["generated"] is True
    assert starts == []
    assert len(gated.calls) == 1


def test_blocking_reads_join_a_running_fast_job_of_any_shallower_depth(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _seed_two_commits

    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch)
    gated = _gated_generator(monkeypatch)
    joins = _recorded(monkeypatch, "_running_generation")
    results: dict[str, list] = {"plan": [], "explain": []}
    try:
        assert _tool(intent="edit")["status"] == "generating"
        job = _only_job()
        assert gated.started.wait(_WAIT)
        threads = [
            _in_thread(lambda i=intent: _tool(intent=i), results[intent])
            for intent in ("plan", "explain")
        ]
        assert _until(lambda: len(joins) == 2)
    finally:
        gated.gate.set()
    for thread in threads:
        thread.join(_WAIT)

    assert joins == [job, job]
    plan, explain = results["plan"][0], results["explain"][0]
    assert plan["generated"] is False and explain["generated"] is False
    assert plan["depth"]["resolved"] == "medium"
    assert explain["depth"]["resolved"] == "medium"  # the job's medium card
    assert "A cached Medium card was served." in explain["depth"]["reason"]
    assert gated.calls == ["medium"]


def test_a_blocking_read_runs_inline_while_the_job_is_queued(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    monkeypatch.setattr(rationale, "GENERATIONS_MAX", 1)
    rationale._reset_completions()
    gated = _gated_generator(monkeypatch, open_gate=True)
    shas = _described(2)
    permits = rationale._generation_permits()
    assert permits.acquire(timeout=_WAIT)  # every slot is taken: jobs queue
    try:
        fast = _rc(_evidence(shas), wait_sec=_FAST_WAIT)
        job = _only_job()
        assert fast["status"] == "generating" and job.running is False
        card = _rc(_evidence(shas))
        assert card["generated"] is True
    finally:
        permits.release()

    outcome = _finished(job)
    assert isinstance(outcome, rationale.Hit)
    assert gated.calls == ["medium"]  # the inline call only


def test_force_refresh_blocks_and_ignores_the_cooldown_and_cached_only_is_unchanged(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc, _seed_two_commits

    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_cache import ring0_fingerprint

    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch, 0)
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")

    missed = _tool(intent="edit", cached_only=True)
    assert missed == {
        "status": "not_cached",
        "target": {**_ARGS, "qualified_name": None},
    }

    shas = _described(2, start=100)
    evidence = _evidence(shas)
    rationale._generation_failures[(_key(), ring0_fingerprint(evidence))] = (
        time.monotonic(),
        "provider_error",
    )
    card = _rc(evidence, wait_sec=0, force_refresh=True)

    assert "status" not in card and card["generated"] is True
    assert starts == []
    assert gated.calls == ["medium"]


def test_refusals_raise_as_today_and_start_no_job(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    from test_mcp_rationale import _rc, _viewer_ctx

    from whygraph.core.context import use_project
    from whygraph.core.usage import use_usage_sink
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(2)
    charged: list[bool] = []

    viewer = _viewer_ctx(temp_git_repo, whygraph_db_initialized)
    with use_project(viewer):
        with pytest.raises(rationale.GenerationNotPermitted) as role:
            _rc(
                _evidence(shas),
                wait_sec=_WAIT,
                before_generate=lambda: charged.append(True),
            )
    assert role.value.reason == "role"
    budget = dataclasses.replace(
        viewer, llm_block="budget_exceeded", llm_block_scope="project"
    )
    with use_project(budget):
        with pytest.raises(rationale.GenerationNotPermitted) as blocked:
            _rc(_evidence(shas), wait_sec=_WAIT)
    assert (blocked.value.reason, blocked.value.scope) == ("budget_exceeded", "project")
    with use_usage_sink(_BlockedSink("org")):
        with pytest.raises(rationale.GenerationNotPermitted) as spent:
            _rc(_evidence(shas), wait_sec=_WAIT)
    assert (spent.value.reason, spent.value.scope) == ("budget_exceeded", "org")

    assert starts == [] and charged == []
    assert rationale._generations == {}
    assert gated.calls == []


def test_a_refused_starter_releases_a_fast_joiner_that_then_starts_its_own_job(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(2)
    entered, go = threading.Event(), threading.Event()
    charged: list[str] = []

    def refuse() -> None:
        entered.set()
        go.wait(_WAIT)
        raise RuntimeError("hourly card limit reached")

    starter: list = []
    joiner: list = []
    first = _in_thread(
        lambda: _rc(_evidence(shas), wait_sec=_WAIT, before_generate=refuse), starter
    )
    assert entered.wait(_WAIT)
    second = _in_thread(
        lambda: _rc(
            _evidence(shas),
            wait_sec=_WAIT,
            before_generate=lambda: charged.append("joiner"),
        ),
        joiner,
    )
    assert _until(lambda: len(starts) == 1)  # the joiner is inside, waiting
    go.set()
    first.join(_WAIT)
    second.join(_WAIT)

    assert [str(exc) for exc in starter] == ["hourly card limit reached"]
    assert len(joiner) == 1 and joiner[0]["generated"] is True
    assert [started for _job, started in starts] == [False, True]
    assert charged == ["joiner"]
    assert gated.calls == ["medium"]
    assert rationale._generations == {}


def test_a_failed_job_answers_failed_recently_until_the_cooldown_ends(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(
        monkeypatch, open_gate=True, raises=AnalyzeError("model unavailable")
    )
    shas = _described(2)

    with pytest.raises(rationale.RationaleGenerationError) as failed:
        _rc(_evidence(shas), wait_sec=_WAIT)
    assert failed.value.code == "provider_error"

    gated.raises = None
    answer = _rc(_evidence(shas), wait_sec=_WAIT)
    assert answer["status"] == "not_generated"
    assert (answer["reason"], answer["error_code"]) == (
        "failed_recently",
        "provider_error",
    )
    assert answer["completing"] is False and len(answer["commits"]) == 2
    _validate(answer)
    assert gated.calls == ["medium"]
    assert rationale._generations == {}

    # After the cooldown a fast read generates.
    monkeypatch.setattr(rationale, "CARD_RETRY_COOLDOWN_SEC", 0)
    card = _rc(_evidence(shas), wait_sec=_WAIT)
    assert "status" not in card and card["generated"] is True
    assert gated.calls == ["medium", "medium"]


def test_a_blocking_read_generates_inside_the_cooldown(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(
        monkeypatch, open_gate=True, raises=AnalyzeError("model unavailable")
    )
    shas = _described(2)
    with pytest.raises(rationale.RationaleGenerationError):
        _rc(_evidence(shas), wait_sec=_WAIT)
    assert rationale._generation_failures

    gated.raises = None
    card = _rc(_evidence(shas))
    assert "status" not in card and card["generated"] is True


def test_a_full_registry_answers_busy_and_records_no_failure(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from test_mcp_rationale import _seed_two_commits

    from whygraph.mcp import rationale

    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch)
    gated = _gated_generator(monkeypatch, open_gate=True)
    monkeypatch.setattr(rationale, "GENERATIONS_PENDING_MAX", 0)
    caplog.set_level("INFO", logger="whygraph.mcp.rationale")

    answer = _tool(intent="refactor")

    assert answer["status"] == "not_generated"
    assert answer["reason"] == "busy" and "error_code" not in answer
    assert answer["completing"] is False and len(answer["commits"]) == 2
    _validate(answer)
    assert rationale._generation_failures == {}
    assert gated.calls == []
    lines = [r.getMessage() for r in caplog.records if "card read" in r.getMessage()]
    assert " outcome=not_generated intent=refactor " in lines[-1]


def test_removing_the_project_releases_the_waiters_at_once(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale
    from whygraph.mcp.errors import WhyGraphError
    from whygraph.mcp.evidence import stop_describes

    monkeypatch.chdir(temp_git_repo)
    monkeypatch.setattr(rationale, "_GENERATION_TICK_SEC", 0.02)
    gated = _gated_generator(monkeypatch)
    joins = _recorded(monkeypatch, "_running_generation")
    shas = _described(2)
    fast: list = []
    blocking: list = []
    try:
        waiter = _in_thread(lambda: _rc(_evidence(shas), wait_sec=_WAIT), fast)
        assert gated.started.wait(_WAIT)
        job = _only_job()
        joiner = _in_thread(lambda: _rc(_evidence(shas)), blocking)
        assert _until(lambda: joins == [job])
        stop_describes(whygraph_db_initialized)
        # Both return while the provider call is still held.
        waiter.join(_WAIT)
        joiner.join(_WAIT)
        assert not waiter.is_alive() and not joiner.is_alive()
        assert not job.done.is_set()
    finally:
        gated.gate.set()

    assert fast[0]["status"] == "generating" and fast[0]["completing"] is False
    assert isinstance(blocking[0], WhyGraphError)
    assert "the project was removed" in str(blocking[0])
    assert _finished(job) == rationale.STOPPED
    assert _row() is None
    assert gated.calls == ["medium"]


def _long_commits(count: int, *, size: int) -> list[str]:
    """``count`` described commit rows with long descriptions, bodies and subjects.

    The subject is never cut in the compact shape, so a long one makes the
    payload budget, not the item cap, end the list.
    """
    shas = [f"{n + 1:040x}" for n in range(count)]
    with get_session() as session:
        for n, sha in enumerate(shas):
            row = _db_commit(
                sha,
                committed_at=f"2026-01-{28 - n:02d}T00:00:00+00:00",
                llm_description="d" * size,
            )
            row.body = "b" * size
            row.subject = "s" * (size // 5)
            session.add(row)
    return shas


@pytest.mark.parametrize("size", [40, 5000])
def test_the_fallback_commits_keep_the_cap_and_the_budget(
    size: int,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale
    from whygraph.mcp.history_search import (
        SEARCH_BODY_CHARS,
        SEARCH_DESCRIPTION_CHARS,
        SEARCH_PAYLOAD_BUDGET,
    )

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    evidence = _evidence(_long_commits(12, size=size))
    total = len(rationale._card_items(evidence, "medium"))
    try:
        answer = _rc(evidence, wait_sec=_FAST_WAIT)
    finally:
        gated.gate.set()

    assert answer["status"] == "generating"
    commits = answer["commits"]
    assert 1 <= len(commits) <= 8
    assert len(json.dumps(commits, separators=(",", ":"))) <= SEARCH_PAYLOAD_BUDGET
    assert answer["commits_omitted"] == total - len(commits)
    for commit in commits:
        assert set(commit) == _COMMIT_KEYS
        assert len(commit["llm_description"]) <= SEARCH_DESCRIPTION_CHARS + 3
        assert len(commit["body"]) <= SEARCH_BODY_CHARS + 3
    if size == 5000:
        assert len(commits) < 8 and commits[0]["llm_description"].endswith("...")
    else:
        assert len(commits) == min(8, total)
    _validate(answer)


# ---- plan 81 review: a job is joined only by a caller with the same Ring 0 ----


def test_a_caller_with_another_ring0_starts_its_own_job(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit on the lines scanned while a job runs: same key, other Ring 0."""
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_cache import ring0_fingerprint

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    gated.name_purpose = True
    shas = _described(3)
    older, newer = _evidence(shas[1:]), _evidence(shas)
    try:
        first, _ = _start(older)
        assert gated.started.wait(_WAIT)
        second, started = _start(newer)
        assert started is True and second is not first
        assert second.key == first.key
        assert second.fingerprint == ring0_fingerprint(newer) != first.fingerprint
        assert len(rationale._generations) == 2
    finally:
        gated.gate.set()

    one, two = _finished(first), _finished(second)
    assert one.rationale.purpose == " ".join(sorted(shas[1:]))
    assert two.rationale.purpose == " ".join(sorted(shas))
    assert sorted(gated.shas) == sorted([tuple(sorted(shas[1:])), tuple(sorted(shas))])
    assert rationale._generations == {}


def test_a_caller_with_the_same_ring0_and_other_area_commits_joins(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.mcp import rationale

    gated = _gated_generator(monkeypatch)
    starter, other = _ring_evidence(), _ring_evidence([2])
    _seed_ring(other)
    try:
        job, _ = _start(starter)
        assert gated.started.wait(_WAIT)
        assert _start(other) == (job, False)
        assert rationale._running_generation(job.key, job.fingerprint) is job
    finally:
        gated.gate.set()
    assert isinstance(_finished(job), rationale.Generated)
    assert len(gated.calls) == 1


@pytest.mark.parametrize("fast", [True, False])
def test_a_rationale_card_with_another_ring0_never_joins_the_running_job(
    fast: bool,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    gated.name_purpose = True
    shas = _described(3)
    held = shas[2]
    gated.hold = lambda level, used: held in used  # only the first job waits
    first_shas, own_shas = [shas[1], shas[2]], [shas[0], shas[1]]
    results: list = []
    try:
        first, _ = _start(_evidence(first_shas))
        assert gated.started.wait(_WAIT)
        assert first.running is True
        kwargs = {"wait_sec": 5.0} if fast else {}
        caller = _in_thread(lambda: _rc(_evidence(own_shas), **kwargs), results)
        caller.join(_WAIT)
        assert not caller.is_alive()
        assert not first.done.is_set()
    finally:
        gated.gate.set()

    card = results[0]
    assert "status" not in card and card["generated"] is True
    assert card["purpose"] == " ".join(sorted(own_shas))
    outcome = _finished(first)
    assert outcome.rationale.purpose == " ".join(sorted(first_shas))
    assert len(gated.calls) == 2
    assert rationale._generations == {}


@pytest.mark.parametrize("hook", ["store_cached", "_may_spend"])
def test_a_stop_after_the_store_starts_no_completion(
    hook: str,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The project is removed between the job's store and its completion."""
    from whygraph.mcp import rationale
    from whygraph.mcp.evidence import drain_describes, stop_describes

    monkeypatch.chdir(temp_git_repo)
    fake = _fake_describes(monkeypatch)
    fake.unavailable = True  # the job's card is partial
    gated = _gated_generator(monkeypatch, open_gate=True)
    monkeypatch.setattr(rationale, "CARD_RETRY_COOLDOWN_SEC", 0)
    shas = _seed_undescribed(2)
    real = getattr(rationale, hook)

    def stop_then(*args: object, **kwargs: object):  # noqa: ANN202
        result = real(*args, **kwargs)
        stop_describes(whygraph_db_initialized)
        fake.unavailable = False  # a completion could describe now
        return result

    monkeypatch.setattr(rationale, hook, stop_then)

    job, _ = _start(_evidence(shas))
    outcome = _finished(job)
    assert drain_describes(timeout=30)

    assert isinstance(outcome, rationale.Generated)
    assert outcome.waiting == tuple(sorted(shas))
    if hook == "store_cached":
        assert outcome.completing is False
    assert fake.described == []
    assert gated.calls == ["medium"]
    assert _row().deferred_shas == " ".join(sorted(shas))


def test_a_non_llm_error_reaches_waiting_callers_as_new_errors(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale
    from whygraph.services.git import GitError

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, raises=GitError("bad object"))
    joins = _recorded(monkeypatch, "_running_generation")
    shas = _described(2)
    fast: list = []
    blocking: list = []
    try:
        starter = _in_thread(lambda: _rc(_evidence(shas), wait_sec=_WAIT), fast)
        assert gated.started.wait(_WAIT)
        job = _only_job()
        joiner = _in_thread(lambda: _rc(_evidence(shas)), blocking)
        assert _until(lambda: joins == [job])
    finally:
        gated.gate.set()
    starter.join(_WAIT)
    joiner.join(_WAIT)

    stored = _finished(job)
    assert isinstance(stored, GitError)
    errors = [fast[0], blocking[0]]
    for error in errors:
        assert isinstance(error, rationale.RationaleGenerationError)
        assert error is not stored and error.__cause__ is stored
    assert errors[0] is not errors[1]
    assert rationale._generation_failures == {}
    assert gated.calls == ["medium"]
    assert _row() is None


def test_a_shallower_fast_job_started_first_never_replaces_the_deeper_card(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_mcp_rationale import _rc

    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    gated.hold = lambda level, used: level == "low"  # the low job stores last
    shas = _described(2)
    try:
        shallow = _rc(_evidence(shas), wait_sec=_FAST_WAIT, level="low")
        assert shallow["status"] == "generating"
        low_job = _only_job()
        assert gated.started.wait(_WAIT)
        deep = _rc(_evidence(shas), wait_sec=_WAIT, level="medium")
        assert "status" not in deep and deep["generated"] is True
        assert not low_job.done.is_set()
    finally:
        gated.gate.set()

    low = _finished(low_job)
    assert isinstance(low, rationale.Generated) and low.level == "low"
    row = _row()
    assert row.depth == 1 and row.cached_at == deep["cached_at"]
    assert sorted(gated.calls) == ["low", "medium"]
    assert rationale._generations == {}
