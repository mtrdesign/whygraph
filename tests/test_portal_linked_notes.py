"""``LinkedProject``'s notes calls over the fake platform (plan 63 step 4)."""

from __future__ import annotations

import threading
import time

import httpx
import pytest

from platform_fake import ORG, PLATFORM_ORIGIN, SLUG, TOKEN, FakePlatform
from whygraph.core.remote import RemoteError, RemoteNotFound
from whygraph.portal.linked import HOOK_TIMEOUT, LinkedProject
from whygraph.portal.platform_client import PlatformHttp, api_origin_for

API_ORIGIN = api_origin_for(PLATFORM_ORIGIN, ORG)
PAYLOAD = {"body": "Keep it.", "kind": "decision", "anchor": {"kind": "project"}}


def _make(fake: FakePlatform) -> LinkedProject:
    fake.add_token()
    return LinkedProject(
        PlatformHttp(
            platform_origin=PLATFORM_ORIGIN,
            api_origin=API_ORIGIN,
            token=TOKEN,
            transport=httpx.MockTransport(fake.handle),
        ),
        slug=SLUG,
        org=ORG,
        platform_origin=PLATFORM_ORIGIN,
    )


def _paths(fake: FakePlatform) -> list[str]:
    return [r.url.path for r in fake.requests]


def test_hook_timeout_sums_to_the_budget():
    t = HOOK_TIMEOUT
    assert t.connect + t.read + t.write + t.pool == pytest.approx(1.2)


def test_unsupported_platform_makes_no_notes_request():
    fake = FakePlatform(notes_supported=False)
    remote = _make(fake)
    with pytest.raises(RemoteError) as err:
        remote.propose_note(PAYLOAD)
    assert (err.value.status, err.value.reason) == ("ok", "note_unsupported")
    assert remote.notes_for("a.py") == ([], False)
    assert remote.project_notes() == ([], False)
    with pytest.raises(RemoteNotFound):
        remote.note(1)
    assert _paths(fake) == ["/api/v1/meta"]


def test_unknown_route_on_a_capable_platform_reads_as_unsupported():
    fake = FakePlatform()
    fake.notes_refusal = (401, "login_required")
    remote = _make(fake)
    assert remote.notes_for("a.py") == ([], False)
    assert remote.project_notes() == ([], False)
    with pytest.raises(RemoteNotFound):
        remote.note(1)


def test_propose_builds_the_review_url_locally():
    fake = FakePlatform()
    remote = _make(fake)
    out = remote.propose_note(PAYLOAD)
    assert out["review"] == f"{API_ORIGIN}/p/{SLUG}/notes?id=7"
    assert out["note_id"] == 7 and "project" not in out
    assert fake.proposals[0]["anchor"] == {"kind": "project"}


def test_reads_return_notes_and_supported():
    fake = FakePlatform()
    remote = _make(fake)
    notes, supported = remote.notes_for(
        "a.py", qualified_name="pkg.f", lines=(1, 3), timeout=HOOK_TIMEOUT
    )
    assert supported and notes[0]["id"] == 1
    assert remote.project_notes()[1] is True
    assert remote.note(1)["id"] == 1


def test_note_404_is_not_found_and_non_int_makes_no_request():
    fake = FakePlatform()
    remote = _make(fake)
    with pytest.raises(RemoteNotFound):
        remote.note(99)
    assert remote.status == "ok"
    before = len(fake.requests)
    for bad in (0, -1, True, "1"):
        with pytest.raises(RemoteNotFound):
            remote.note(bad)  # type: ignore[arg-type]
    assert len(fake.requests) == before


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (429, "note_limit"),
        (422, "note_invalid"),
        (409, "note_state"),
        (429, "throttled"),
        (403, "forbidden"),
    ],
)
def test_platform_refusals_keep_their_code_and_the_link_ok(status, code):
    fake = FakePlatform()
    remote = _make(fake)
    fake.notes_refusal = (status, code)
    with pytest.raises(RemoteError) as err:
        remote.propose_note(PAYLOAD)
    assert (err.value.status, err.value.reason) == ("ok", code)
    assert remote.status == "ok" and remote.reason == code


def test_a_slow_read_is_platform_slow_and_the_link_stays_ok():
    fake = FakePlatform()
    remote = _make(fake)
    remote._capabilities = frozenset({"notes"})
    fake.failure = "connect_timeout"
    with pytest.raises(RemoteError) as err:
        remote.notes_for("a.py", timeout=HOOK_TIMEOUT)
    assert (err.value.status, err.value.reason) == ("ok", "platform_slow")


# ---------------------------------------------------------------------------
# Team instructions (plan 74 section 5.5)
# ---------------------------------------------------------------------------

RULE = {"id": 4, "body": "Write each report as a short list.", "confirmed_at": "t"}
INSTRUCTION = {
    "body": "Write each report as a short list.",
    "kind": "instruction",
    "anchor": {"kind": "project"},
    "fallback_to_project": False,
}


def test_instructions_are_items_also_with_access_lost():
    fake = FakePlatform()
    fake.instructions = [RULE]
    remote = _make(fake)
    got = remote.instructions()
    assert (got.outcome, got.items) == ("items", (RULE,))
    fake.projects[SLUG]["access_lost"] = True
    got = remote.instructions()
    assert got.outcome == "items" and remote.status == "access_lost"


def test_a_revoked_link_is_gone_and_a_failure_is_failed():
    fake = FakePlatform()
    remote = _make(fake)
    fake.failure = "unreachable"
    assert remote.instructions().outcome == "failed"
    fake.failure = None
    fake.revoke_token()
    assert remote.instructions().outcome == "gone"


@pytest.mark.parametrize(("status", "code"), [(429, "throttled"), (503, "busy")])
def test_a_busy_platform_is_failed_and_keeps_the_capabilities(status, code):
    fake = FakePlatform()
    remote = _make(fake)
    remote.instructions()
    fake.responses["notes_instructions"] = (status, {"error": code, "code": code})
    assert remote.instructions().outcome == "failed"
    assert remote._capabilities is not None
    assert remote.status == "ok" or status == 503


def test_a_bad_reply_is_failed():
    fake = FakePlatform()
    remote = _make(fake)
    fake.instructions = [{"id": 0, "body": "x"}]
    assert remote.instructions().outcome == "failed"


def test_an_older_platform_is_unsupported_and_meta_is_read_again_later(
    monkeypatch: pytest.MonkeyPatch,
):
    from whygraph.portal import linked

    clock = [1000.0]
    monkeypatch.setattr(linked.time, "monotonic", lambda: clock[0])
    fake = FakePlatform(instructions_supported=False)
    fake.instructions = [RULE]
    remote = _make(fake)
    assert remote.instructions().outcome == "unsupported"
    assert remote.instructions().outcome == "unsupported"
    assert _paths(fake).count("/api/v1/meta") == 1
    assert "/notes/instructions" not in " ".join(_paths(fake))
    fake.instructions_supported = True  # the platform was updated
    clock[0] += linked.META_REFRESH_SECONDS + 1
    assert remote.instructions().outcome == "items"
    assert _paths(fake).count("/api/v1/meta") == 2


def test_a_refused_route_forgets_the_capabilities():
    """A rolled-back platform: meta was cached with the capability."""
    fake = FakePlatform()
    remote = _make(fake)
    remote.instructions()
    fake.instructions_supported = False  # the route answers 422 now
    got = remote.instructions()
    assert got.outcome == "failed" and remote._capabilities is None
    # The next call reads meta, which no longer lists it: unsupported.
    assert remote.instructions().outcome == "unsupported"


def test_an_instruction_proposal_to_an_older_platform_is_refused_locally():
    fake = FakePlatform(instructions_supported=False)
    remote = _make(fake)
    with pytest.raises(RemoteError) as err:
        remote.propose_note(INSTRUCTION)
    assert err.value.reason == "note_unsupported"
    assert "cannot take team instructions yet" in str(err.value)
    assert fake.proposals == []
    # Any other kind still goes through.
    assert remote.propose_note(PAYLOAD)["note_id"] == 7


# ---------------------------------------------------------------------------
# ``meta`` is one request, also for two threads at once
# ---------------------------------------------------------------------------


def _hold_meta(fake: FakePlatform, remote: LinkedProject):
    """Start a ``meta`` read that hangs on the platform; return its release."""
    entered, release = threading.Event(), threading.Event()
    answer = fake._meta

    def slow():
        entered.set()
        assert release.wait(5)
        return answer()

    fake._meta = slow
    outcome: list[object] = []

    def ask() -> None:
        try:
            outcome.append(remote.prime_capabilities(HOOK_TIMEOUT))
        except RemoteError as exc:
            outcome.append(exc.reason)

    first = threading.Thread(target=ask)
    first.start()
    assert entered.wait(5)

    def finish() -> object:
        release.set()
        first.join(5)
        return outcome[0]

    return finish


def _metas(fake: FakePlatform) -> int:
    return sum(r.url.path == "/api/v1/meta" for r in fake.requests)


class _LockSpy:
    """A lock that tells when a caller starts to wait for it."""

    def __init__(self, lock) -> None:
        self._lock = lock
        self.waiting = threading.Event()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking:
            self.waiting.set()
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()


@pytest.mark.parametrize("refused", [False, True])
def test_two_threads_share_one_meta_read(refused: bool) -> None:
    fake = FakePlatform(instructions_supported=False)
    remote = _make(fake)
    if refused:
        fake.responses["meta"] = (503, {"error": {"code": "unavailable"}})
    remote._meta_lock = spy = _LockSpy(remote._meta_lock)
    finish = _hold_meta(fake, remote)
    got: list[str] = []
    second = threading.Thread(
        target=lambda: got.append(remote.instructions(timeout=5).outcome)
    )
    second.start()
    assert spy.waiting.wait(5)
    finish()
    second.join(5)
    # The second thread takes the first one's answer, a failure included.
    assert got == ["failed" if refused else "unsupported"]
    assert _metas(fake) == 1


def test_a_hook_waits_no_longer_than_its_budget_for_meta() -> None:
    fake = FakePlatform()
    remote = _make(fake)
    finish = _hold_meta(fake, remote)
    started = time.monotonic()
    with pytest.raises(RemoteError) as err:
        remote.prime_capabilities(0.05)
    assert time.monotonic() - started < 2
    assert (err.value.status, err.value.reason) == ("ok", "platform_slow")
    assert finish() is True
    assert _metas(fake) == 1


def test_a_failed_meta_read_is_asked_again_by_the_next_call() -> None:
    fake = FakePlatform()
    remote = _make(fake)
    fake.failure = "unreachable"
    with pytest.raises(RemoteError):
        remote.prime_capabilities(HOOK_TIMEOUT)
    fake.failure = None
    assert remote.prime_capabilities(HOOK_TIMEOUT) is True
    assert _metas(fake) == 2
