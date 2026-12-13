"""Plan 81 section 4.6: stale and shallow serving for fast intents (D4, D11).

A fast-intent read whose row was rejected only because its Ring 0 grew by
1 to 3 commits (grown), or only on depth or context (shallow), gets that
row at once and one background regeneration. The generator is gated by an
``Event`` (:func:`test_mcp_rationale_jobs._gated_generator`), and every
wait has a timeout.
"""

from __future__ import annotations

import dataclasses
import time
from pathlib import Path

import pytest
from sqlalchemy import update

from test_mcp_rationale import (
    _BlockedSink,
    _add_commit_on_line_two,
    _cache_card,
    _evidence,
    _FakeGenerator,
    _ring_evidence,
    _row,
    _seed_two_commits,
    _store_row,
    _viewer_ctx,
)
from test_mcp_rationale_jobs import (
    _ARGS,
    _FAST_WAIT,
    _COMMIT_KEYS,
    _described,
    _fast,
    _finished,
    _force_full_cards,
    _gated_generator,
    _key,
    _only_job,
    _recorded,
    _seed_ring,
    _validate,
)
from whygraph.core import get_config
from whygraph.db import get_session
from whygraph.db.models import Commit, RationaleCache
from whygraph.mcp.targets import Target
from whygraph.services.git import Repository

SYM = Target("sample.py", 1, 3, "sample.f")
LINES = Target("sample.py", 1, 3, None)


def _store(target: Target, evidence, *, depth: int, purpose: str, **kwargs):  # noqa: ANN001, ANN003, ANN202
    """Store a card of ``target`` as if built on 2026-02-15 (``ring0_shas`` written)."""
    from unittest import mock

    from whygraph.mcp.rationale_cache import store_cached

    rationale = dataclasses.replace(_FakeGenerator().generate([]), purpose=purpose)
    with mock.patch(
        "whygraph.mcp.rationale_cache._now_iso", lambda: "2026-02-15T00:00:00+00:00"
    ):
        return store_cached(
            target,
            evidence,
            rationale,
            *get_config().cache_identity("rationale"),
            depth=depth,
            **kwargs,
        )


def _read(target: Target, evidence, **kwargs: object) -> dict:  # noqa: ANN001
    from whygraph.mcp.rationale import rationale_card

    return rationale_card(target, evidence, mark_generated=True, **kwargs)


def _fast_read(evidence, target: Target = LINES, **kwargs: object) -> dict:  # noqa: ANN001
    return _read(target, evidence, wait_sec=_FAST_WAIT, **kwargs)


def _exact(target: Target):  # noqa: ANN202
    from whygraph.mcp.rationale_cache import lookup_exact

    return lookup_exact(target, *get_config().cache_identity("rationale"))


def _tool(**kwargs: object) -> dict:
    from whygraph.mcp.rationale import _rationale_brief_tool

    return dict(_rationale_brief_tool(**{**_ARGS, **kwargs}))  # type: ignore[arg-type]


def _card_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "card read" in r.getMessage()]


def _grown_repo(temp_git_repo: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
    """A medium card of ``sample.py:1-3`` (two commits), then a third commit on line 2.

    Returns the gated generator (closed) and the new commit's SHA.
    """
    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch)
    gated = _gated_generator(monkeypatch, open_gate=True)
    built = _tool(intent="plan")
    assert built["generated"] is True and built["depth"]["resolved"] == "medium"
    gated.gate.clear()
    _add_commit_on_line_two(temp_git_repo)
    return gated, list(Repository(temp_git_repo).commits)[0].sha


# ---- grown (D4) -----------------------------------------------------------


@pytest.mark.parametrize("grown", [1, 2, 3])
def test_one_to_three_new_commits_serve_the_old_card_and_regenerate_once(
    grown: int,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(grown + 2)
    new, old = shas[:grown], shas[grown:]
    _store_row(_evidence(old), depth=1, purpose="old card")
    notes: list[str] = []
    try:
        card = _fast_read(_evidence(shas), note=notes.append)
        job = _only_job()
    finally:
        gated.gate.set()

    assert card["purpose"] == "old card"
    assert card["stale"] is True and card["completing"] is True
    assert card["generated"] is False and card["partial"] is False
    assert [c["sha"] for c in card["changed_since"]] == new
    assert all(set(c) == _COMMIT_KEYS for c in card["changed_since"])
    assert "status" not in card and "commits" not in card
    assert notes == ["rationale cache hit (stale)"]
    assert [started for _job, started in starts] == [True]

    assert isinstance(_finished(job), rationale.Generated)
    assert rationale._generations == {}
    again = _fast_read(_evidence(shas))
    assert "stale" not in again and again["generated"] is False
    assert again["purpose"] == "Holds two sample lines."
    assert gated.calls == ["medium"]


def test_four_new_commits_take_the_bounded_wait(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    shas = _described(6)
    _store_row(_evidence(shas[4:]), depth=1, purpose="old card")
    try:
        answer = _fast_read(_evidence(shas))
        job = _only_job()
    finally:
        gated.gate.set()

    assert answer["status"] == "generating" and answer["completing"] is True
    assert "purpose" not in answer and "changed_since" not in answer
    _finished(job)
    card = _fast_read(_evidence(shas))
    assert card["purpose"] == "Holds two sample lines."


def test_a_removed_sha_that_is_not_reachable_is_not_served(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    new, kept, gone = _described(3)  # ``gone`` is no commit of this repo
    _store(SYM, _evidence([kept, gone]), depth=1, purpose="old card")
    try:
        answer = _fast_read(_evidence([new, kept]), target=SYM)
        job = _only_job()
    finally:
        gated.gate.set()

    assert answer["status"] == "generating"
    assert "purpose" not in answer
    _finished(job)


def test_removed_shas_need_a_symbol_target_and_pure_growth_does_not(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    newest, oldest = (c.sha for c in Repository(temp_git_repo).commits)
    (new,) = _described(1, start=500)
    gated = _gated_generator(monkeypatch)
    try:
        # Lost ``newest`` (an ancestor of HEAD), gained ``new``.
        _store(SYM, _evidence([newest, oldest]), depth=1, purpose="sym card")
        evidence = _evidence([new, oldest])
        served = _fast_read(evidence, target=SYM)
        job = _only_job()
        assert served["purpose"] == "sym card" and served["stale"] is True
        assert [c["sha"] for c in served["changed_since"]] == [new]

        # The same row and evidence on a ``path:lines`` target: not served.
        answer = _fast_read(evidence, target=LINES)
        assert answer["status"] == "generating"
    finally:
        gated.gate.set()
    _finished(job)

    # Pure growth on a ``path:lines`` target is served.
    gated.gate.clear()
    (newer,) = _described(1, start=600)
    _store(LINES, _evidence([new, oldest]), depth=1, purpose="lines card")
    try:
        grown = _fast_read(_evidence([newer, new, oldest]), target=LINES)
        job = _only_job()
    finally:
        gated.gate.set()
    assert grown["purpose"] == "lines card" and grown["stale"] is True
    assert [c["sha"] for c in grown["changed_since"]] == [newer]
    _finished(job)


def test_a_legacy_row_and_a_forged_ring0_are_never_served(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    shas = _described(3)
    _cache_card(1, 3, "legacy card", fingerprint="0" * 64)
    try:
        legacy = _fast_read(_evidence(shas))
        job = _only_job()
    finally:
        gated.gate.set()
    assert legacy["status"] == "generating"
    _finished(job)

    gated.gate.clear()
    more = _described(1, start=700)
    _store_row(_evidence(shas), depth=1, purpose="forged card")
    with get_session() as session:
        session.exec(  # type: ignore[call-overload]
            update(RationaleCache).values(ring0_shas=" ".join(sorted(shas[1:])))
        )
    try:
        forged = _fast_read(_evidence(more + shas))
        job = _only_job()
    finally:
        gated.gate.set()
    assert forged["status"] == "generating"
    _finished(job)


def test_a_followed_row_is_never_grown_served(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_cache import CacheLookup

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    shas = _described(3)
    _store(SYM, _evidence(shas[1:]), depth=1, purpose="grown card")
    grown_row = _exact(SYM)
    # The lookup says it moved the row here (following the symbol).
    monkeypatch.setattr(
        rationale,
        "lookup_card",
        lambda *a, **k: CacheLookup(None, grown_row, followed=True),
    )
    try:
        answer = _fast_read(_evidence(shas), target=SYM)
        job = _only_job()
    finally:
        gated.gate.set()

    assert answer["status"] == "generating"
    _finished(job)


def test_a_grown_row_of_other_lines_is_not_followed_nor_served(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    shas = _described(3)
    _store(
        Target("sample.py", 1, 2, "sample.f"),
        _evidence(shas[1:]),
        depth=1,
        purpose="other lines",
    )
    try:
        answer = _fast_read(_evidence(shas), target=SYM)
        job = _only_job()
    finally:
        gated.gate.set()

    assert answer["status"] == "generating"
    _finished(job)
    assert _exact(Target("sample.py", 1, 2, "sample.f")) is not None


def test_a_partial_grown_row_keeps_its_fields_and_starts_no_completion(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    completions = _recorded(monkeypatch, "_start_completion")
    shas = _described(3)
    _store_row(_evidence(shas[1:]), depth=1, purpose="partial", deferred_shas=shas[2])
    try:
        card = _fast_read(_evidence(shas))
        job = _only_job()
    finally:
        gated.gate.set()

    assert card["purpose"] == "partial" and card["stale"] is True
    assert (card["partial"], card["describing"], card["completing"]) == (
        True,
        1,
        True,
    )
    assert isinstance(_finished(job), rationale.Generated)
    assert completions == []


def test_two_fast_readers_of_a_grown_row_make_one_job(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(3)
    _store_row(_evidence(shas[1:]), depth=1, purpose="old card")
    try:
        first = _fast_read(_evidence(shas))
        second = _fast_read(_evidence(shas))
        job = _only_job()
    finally:
        gated.gate.set()

    assert first["completing"] is True and second["completing"] is True
    assert first["purpose"] == second["purpose"] == "old card"
    assert [started for _job, started in starts] == [True, False]
    assert starts[0][0] is starts[1][0] is job
    _finished(job)
    assert gated.calls == ["medium"]
    assert rationale._generations == {}


# ---- shallow and context-stale (D11) --------------------------------------


def test_a_low_row_is_shallow_served_to_a_medium_request_and_regenerated(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    shas = _described(2)
    _store_row(_evidence(shas), depth=0, purpose="low card")
    notes: list[str] = []
    try:
        card = _fast_read(_evidence(shas), note=notes.append)
        job = _only_job()
    finally:
        gated.gate.set()

    assert card["purpose"] == "low card"
    assert card["stale"] is False and card["completing"] is True
    assert card["context_stale"] is False and "changed_since" not in card
    assert notes == ["rationale cache hit (shallow)"]
    assert isinstance(_finished(job), rationale.Generated)
    assert _row().depth == 1
    assert gated.calls == ["medium"]


def test_a_context_stale_medium_row_serves_a_low_request_and_stays_medium(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    _store_row(_ring_evidence(), depth=1, purpose="medium card")
    evidence = _ring_evidence([3, 2, 1])  # three newer context commits
    _seed_ring(evidence)
    try:
        card = _fast_read(evidence, level="low")
        job = _only_job()
    finally:
        gated.gate.set()

    assert card["purpose"] == "medium card"
    assert card["stale"] is False and card["context_stale"] is True
    assert card["completing"] is True
    outcome = _finished(job)
    assert isinstance(outcome, rationale.Generated)
    assert (outcome.level, outcome.lifted) == ("medium", True)
    row = _row()
    assert row.depth == 1 and row.rationale.purpose != "medium card"
    assert gated.calls == ["medium"]


def test_a_followed_low_row_is_shallow_served(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch)
    shas = _described(2)
    _store(
        Target("sample.py", 1, 2, "sample.f"),
        _evidence(shas),
        depth=0,
        purpose="moved low card",
    )
    try:
        card = _fast_read(_evidence(shas), target=SYM)
        job = _only_job()
    finally:
        gated.gate.set()

    assert card["purpose"] == "moved low card"
    assert card["stale"] is False and card["completing"] is True
    _finished(job)
    assert _exact(SYM).depth == 1
    assert gated.calls == ["medium"]


# ---- completing: false ------------------------------------------------------


def test_a_before_generate_refusal_serves_the_card_without_a_job(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    shas = _described(3)
    _store_row(_evidence(shas[1:]), depth=1, purpose="old card")

    def refuse() -> None:
        raise RuntimeError("hourly card limit reached")

    card = _fast_read(_evidence(shas), before_generate=refuse)

    assert card["purpose"] == "old card" and card["stale"] is True
    assert card["completing"] is False
    assert rationale._generations == {}
    assert gated.calls == []


@pytest.mark.parametrize("who", ["viewer", "budget", "sink"])
def test_a_caller_that_may_not_spend_gets_the_card_without_a_job(
    who: str,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import ExitStack

    from whygraph.core.context import use_project
    from whygraph.core.usage import use_usage_sink
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(3)
    _store_row(_evidence(shas[1:]), depth=1, purpose="old card")
    viewer = _viewer_ctx(temp_git_repo, whygraph_db_initialized)
    with ExitStack() as stack:
        if who == "viewer":
            stack.enter_context(use_project(viewer))
        elif who == "budget":
            stack.enter_context(
                use_project(
                    dataclasses.replace(
                        viewer, llm_block="budget_exceeded", llm_block_scope="project"
                    )
                )
            )
        else:
            stack.enter_context(use_usage_sink(_BlockedSink("org")))
        grown = _fast_read(_evidence(shas))

    # Where a miss raises GenerationNotPermitted, the row is served.
    assert grown["purpose"] == "old card" and grown["stale"] is True
    assert grown["completing"] is False
    assert starts == [] and rationale._generations == {}
    assert gated.calls == []


def test_a_shallow_row_for_a_viewer_is_served_without_a_job(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.core.context import use_project
    from whygraph.mcp import rationale

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    shas = _described(2)
    _store_row(_evidence(shas), depth=0, purpose="low card")
    with use_project(_viewer_ctx(temp_git_repo, whygraph_db_initialized)):
        card = _fast_read(_evidence(shas))

    assert card["purpose"] == "low card" and card["stale"] is False
    assert card["completing"] is False
    assert rationale._generations == {} and gated.calls == []


def test_a_key_in_the_cooldown_or_a_full_registry_gives_completing_false(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale
    from whygraph.mcp.rationale_cache import ring0_fingerprint

    monkeypatch.chdir(temp_git_repo)
    gated = _gated_generator(monkeypatch, open_gate=True)
    starts = _recorded(monkeypatch, "_start_generation")
    shas = _described(3)
    _store_row(_evidence(shas[1:]), depth=1, purpose="old card")
    evidence = _evidence(shas)
    rationale._generation_failures[(_key(), ring0_fingerprint(evidence))] = (
        time.monotonic(),
        "provider_error",
    )

    cooled = _fast_read(evidence)
    assert cooled["purpose"] == "old card" and cooled["completing"] is False
    assert starts == []

    rationale._generation_failures.clear()
    monkeypatch.setattr(rationale, "GENERATIONS_PENDING_MAX", 0)
    busy = _fast_read(_evidence(shas))
    assert busy["purpose"] == "old card" and busy["completing"] is False
    assert starts == [None]
    assert rationale._generation_failures == {} and gated.calls == []


# ---- the registered tool ---------------------------------------------------


def test_the_tool_serves_a_grown_card_with_notes_plans_and_a_valid_schema(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from whygraph.mcp import rationale

    gated, new = _grown_repo(temp_git_repo, monkeypatch)
    note = {"id": 7, "kind": "constraint", "body": "keep it small"}
    plan = {"stem": "p1", "title": "a plan"}
    monkeypatch.setattr(rationale, "notes_for_target", lambda target: [note])
    monkeypatch.setattr(rationale, "guarded_plans_for", lambda *a, **k: [plan])
    caplog.set_level("INFO", logger="whygraph.mcp.rationale")
    try:
        answer = _tool(intent="edit")
        job = _only_job()
    finally:
        gated.gate.set()

    assert answer["stale"] is True and answer["completing"] is True
    assert answer["generated"] is False
    assert [c["sha"] for c in answer["changed_since"]] == [new]
    assert answer["depth"]["resolved"] == "medium"
    assert answer["notes"] == [note] and answer["plans"] == [plan]
    _validate(answer)
    assert " outcome=stale_served intent=edit " in _card_lines(caplog)[-1]

    assert isinstance(_finished(job), rationale.Generated)
    again = _tool(intent="edit")
    assert "stale" not in again and again["generated"] is False
    assert " outcome=hit intent=edit " in _card_lines(caplog)[-1]
    assert gated.calls == ["medium", "medium"]


def test_the_tool_shallow_serves_a_low_card_and_logs_it(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from whygraph.mcp import rationale

    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    _fast(monkeypatch)
    gated = _gated_generator(monkeypatch, open_gate=True)
    low = _tool(intent="explain")
    assert low["generated"] is True and low["depth"]["resolved"] == "low"
    gated.gate.clear()
    caplog.set_level("INFO", logger="whygraph.mcp.rationale")
    try:
        answer = _tool(intent="edit")
        job = _only_job()
    finally:
        gated.gate.set()

    assert answer["stale"] is False and answer["completing"] is True
    assert answer["depth"]["resolved"] == "low"
    assert "A cached Low card was served." in answer["depth"]["reason"]
    assert "changed_since" not in answer
    _validate(answer)
    assert " outcome=shallow_served intent=edit " in _card_lines(caplog)[-1]

    _finished(job)
    again = _tool(intent="edit")
    assert again["depth"]["resolved"] == "medium" and "stale" not in again
    assert " outcome=hit intent=edit " in _card_lines(caplog)[-1]
    assert rationale._generations == {}
    assert gated.calls == ["low", "medium"]


@pytest.mark.parametrize("intent", ["plan", "explain", None])
def test_blocking_intents_regenerate_a_grown_row_as_before(
    intent: str | None,
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gated, _new = _grown_repo(temp_git_repo, monkeypatch)
    gated.gate.set()
    starts = _recorded(monkeypatch, "_start_generation")

    card = _tool(intent=intent)

    assert card["generated"] is True
    assert "stale" not in card and "changed_since" not in card
    assert starts == []
    assert len(gated.calls) == 2


def test_force_full_cards_force_refresh_and_cached_only_are_unchanged(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gated, _new = _grown_repo(temp_git_repo, monkeypatch)
    gated.gate.set()
    starts = _recorded(monkeypatch, "_start_generation")

    cached = _tool(intent="edit", cached_only=True)
    assert cached["match"] == "exact" and cached["stale"] is True
    assert "changed_since" not in cached and cached["completing"] is False
    assert len(gated.calls) == 1

    refreshed = _tool(intent="edit", force_refresh=True)
    assert refreshed["generated"] is True and "stale" not in refreshed
    assert len(gated.calls) == 2

    _add_commit_on_line_two_again(temp_git_repo)
    _force_full_cards(monkeypatch)
    full = _tool(intent="edit")
    assert full["generated"] is True and "stale" not in full
    assert starts == []
    assert len(gated.calls) == 3


def _add_commit_on_line_two_again(repo_root: Path) -> None:
    """One more scanned commit on line 2 of ``sample.py``."""
    import subprocess

    from test_mcp_rationale import _db_commit

    (repo_root / "sample.py").write_text("line one\nline two again\nline three\n")
    for args in (["add", "sample.py"], ["commit", "-m", "fourth commit"]):
        subprocess.run(["git", *args], cwd=repo_root, check=True, capture_output=True)
    newest = list(Repository(repo_root).commits)[0]
    with get_session() as session:
        if session.get(Commit, newest.sha) is None:
            session.add(
                _db_commit(newest.sha, committed_at="2026-03-02T00:00:00+00:00")
            )
