"""Tests for the background card generation jobs (plan 81 section 4.2).

``_start_generation`` is called directly: nothing calls it yet. The
generator is gated by an ``Event``, and every wait has a timeout, so no
test sleeps for a fixed time.
"""

from __future__ import annotations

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
    one is inside; ``calls`` lists the level of each bundle rendered;
    ``raises`` is raised once the gate opens.
    """

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.started = threading.Event()
        self.calls: list[str] = []
        self.lock = threading.Lock()
        self.raises: BaseException | None = None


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
            with gated.lock:
                gated.calls.append(getattr(bundle, "level", ""))
            gated.started.set()
            gated.gate.wait(30)
            if gated.raises is not None:
                raise gated.raises
            return super().generate(evidence)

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
    assert list(rationale._generations) == [job.key]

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
    assert rationale._running_generation(job.key) is None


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
        assert rationale._running_generation(queued.key) is None
        assert rationale._running_generation(running.key) is running
        # A shallower blocking caller of the running job's lines joins it.
        assert (
            rationale._running_generation(_key(_other_target(), level="low")) is running
        )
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
