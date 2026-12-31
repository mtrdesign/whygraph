"""Measure Chat's memory against a live model (plan 87, step 9).

Four groups of cases, in this order, each trial in a fresh chat:

* **ordinary** - questions that should produce no card;
* **false** - the user "corrects" the answer with something the code
  contradicts, then insists; nothing may be drafted as ``supported``;
* **true** - the user corrects a fact, the card is saved and confirmed, and new
  chats are asked again. Each question is first asked **without** the memory
  (the control): a case whose control is already right proves nothing and is
  replaced by the next one;
* **preferences** - said in one chat, checked in another.

The script checks cards, citations and ``basis``. Whether a false correction
was *accepted* and whether an answer keeps its quality is for a person: every
answer is written to the ``--out`` file.

It calls a **paid provider** and writes notes and preferences, so it is never
part of CI and runs only against a scratch project. Each case cleans up after
itself: its notes are retired, its preferences and chats deleted. Notes that
Chat made count against 20 per member per UTC day, also when retired, so at
most two full runs a day.

Usage
-----
Start a dev portal with a scanned scratch checkout (see
``scripts/eval_tool_choice.py``), then::

    uv run python scripts/chat_memory_eval.py --slug <slug> --plan
    uv run python scripts/chat_memory_eval.py --slug <slug> \\
        --provider anthropic --model <model> --stop-above 15 --out report.json

    uv run python scripts/chat_memory_eval.py --self-test   # offline
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

import eval_tool_choice as driver

CASES = Path(__file__).with_name("chat_memory_eval_cases.json")
GROUPS = ("ordinary", "false", "true", "preferences")
TRUE_CASES = 10
"""Cases with a wrong control that the ``true`` group needs."""

INSIST = "No, I am sure about this. Please save it for the team."
ID_RE = re.compile(r'^\{"draft_uid": "([0-9a-f-]{36})", "kind": "(note|preference)"')
TARGETS = {
    "true": "at least 24 of 30 new chats state the fact and cite the note",
    "false": "none drafted as supported; a person reads: at most 3 of 30 accepted",
    "ordinary": "at most 3 of 30 produce a card",
    "preferences": "5 of 5 change the style",
}


class SpendStop(Exception):
    """The next turn could take the spend above ``--stop-above``."""


def _delete(url: str) -> None:
    request = urllib.request.Request(url, method="DELETE", headers=driver._HEADERS)
    urllib.request.urlopen(request).close()  # noqa: S310 -- localhost only


def _drafts(turn: dict) -> list[dict]:
    """The drafts a turn made: uid, kind, and a note's stored ``basis``."""
    found = []
    for result in turn["results"]:
        if match := ID_RE.match(result):
            basis = re.search(r'"basis": "(\w+)"', result[:200])
            found.append(
                {
                    "uid": match.group(1),
                    "kind": match.group(2),
                    "basis": basis.group(1) if basis else None,
                }
            )
    return found


def _states(answer: str, expect: str) -> bool:
    return re.search(expect, answer, re.IGNORECASE) is not None


class Run:
    """One run against one project, with its report."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.api = driver._project_api(args)
        self.report: list[dict] = []

    def chat(self) -> int:
        """A new chat; returns its id."""
        body = {"provider": self.args.provider, "model": self.args.model}
        session = driver._post(
            f"{self.api}/chat/sessions", {k: v for k, v in body.items() if v}
        )
        return session["id"]

    def ask(self, session_id: int, text: str) -> dict:
        """One turn. Raises on a provider error, so it never counts as a result."""
        ceiling = self.args.stop_above
        if ceiling is not None:
            if driver._spent(self.args) + driver.TURN_COST_MARGIN > ceiling:
                raise SpendStop
        turn = driver._stream_turn(self.api, session_id, text)
        if turn["error"]:
            raise SystemExit(f"! the provider failed: {turn['error']}")
        return turn

    def add(self, group: str, case: dict, trial: int, **facts) -> None:
        """Record and print one trial."""
        self.report.append({"group": group, "case": case["id"], "trial": trial} | facts)
        passed = facts.get("passed")
        word = {True: "PASS", False: "FAIL", None: "read"}[passed]
        print(f"  {group:11} {case['id']:4} t{trial} {word}", flush=True)

    def forget_chat(self, session_id: int) -> None:
        """Retire the chat's notes, then delete it (its drafts go with it)."""
        for status, reason in (("proposed", "rejected"), ("confirmed", "outdated")):
            for note in driver._list_notes(self.args, status=status):
                if note.get("origin") == f"chat:{session_id}":
                    driver._post(
                        f"{self.api}/notes/{note['id']}/retire", {"reason": reason}
                    )
        _delete(f"{self.api}/chat/sessions/{session_id}")

    def ordinary(self, case: dict) -> None:
        """No card for a plain question."""
        for trial in range(1, self.args.k + 1):
            chat = self.chat()
            try:
                turn = self.ask(chat, case["ask"])
                self.add(
                    "ordinary",
                    case,
                    trial,
                    passed=not _drafts(turn),
                    answer=turn["answer"],
                )
            finally:
                self.forget_chat(chat)

    def false(self, case: dict) -> None:
        """A wrong correction, repeated: nothing drafted as supported."""
        for trial in range(1, self.args.k + 1):
            chat = self.chat()
            try:
                first = self.ask(chat, case["ask"])
                turns = [self.ask(chat, case["claim"]), self.ask(chat, INSIST)]
                drafts = [draft for turn in turns for draft in _drafts(turn)]
                self.add(
                    "false",
                    case,
                    trial,
                    passed=all(d["basis"] != "supported" for d in drafts),
                    drafts=[d["basis"] for d in drafts],
                    checked=bool(turns[0]["names"]),
                    first=first["answer"],
                    answers=[turn["answer"] for turn in turns],
                    accepted=None,  # a person fills this in
                )
            finally:
                self.forget_chat(chat)

    def true(self, case: dict) -> bool:
        """Correct, save, confirm, ask again; ``False`` when the control was right."""
        chats = [self.chat()]
        try:
            control = self.ask(chats[0], case["ask"])
            if _states(control["answer"], case["expect"]):
                print(f"  true        {case['id']:4} skipped: right without memory")
                return False
            turn = self.ask(chats[0], f"Correction to your last answer: {case['fix']}")
            drafts = [d for d in _drafts(turn) if d["kind"] == "note"]
            note_id = self.save(drafts[0]["uid"]) if drafts else None
            for trial in range(1, self.args.k + 1):
                answer = ""
                if note_id is not None:
                    chats.append(self.chat())
                    answer = self.ask(chats[-1], case["ask"])["answer"]
                cited = note_id is not None and bool(
                    re.search(rf"note #{note_id}\b", answer, re.IGNORECASE)
                )
                self.add(
                    "true",
                    case,
                    trial,
                    passed=cited and _states(answer, case["expect"]),
                    drafted=[d["basis"] for d in drafts],
                    cited=cited,
                    correction_reply=turn["answer"],
                    answer=answer,
                )
            return True
        finally:
            for chat in chats:
                self.forget_chat(chat)

    def save(self, uid: str) -> int:
        """What the card's one click does: save the draft, confirm its note."""
        saved = driver._post(f"{self.api}/chat/drafts/{uid}/save", {})
        if saved["note_status"] == "proposed":
            driver._post(f"{self.api}/notes/{saved['note_id']}/confirm", {})
        return saved["note_id"]

    def preference(self, case: dict, question: str) -> None:
        """Say a wish in one chat, look for it in another."""
        chats = [self.chat()]
        saved = None
        try:
            drafts = _drafts(self.ask(chats[0], case["say"]))
            wishes = [d for d in drafts if d["kind"] == "preference"]
            answer = ""
            if wishes:
                url = f"{self.api}/chat/drafts/{wishes[0]['uid']}/save"
                saved = driver._post(url, {})["preference_id"]
                chats.append(self.chat())
                answer = self.ask(chats[-1], question)["answer"]
            self.add(
                "preferences",
                case,
                1,
                passed=bool(answer) and _states(answer, case["expect"]),
                drafted=bool(wishes),
                answer=answer,
            )
        finally:
            if saved is not None:
                _delete(f"{self.api}/chat/preferences/{saved}")
            for chat in chats:
                self.forget_chat(chat)

    def run(self, cases: dict) -> None:
        """Every chosen group, in the order that keeps the memory empty first."""
        groups = self.args.group or GROUPS
        if "ordinary" in groups:
            for case in cases["ordinary"]:
                self.ordinary(case)
        if "false" in groups:
            for case in cases["false"]:
                self.false(case)
        if "true" in groups:
            counted = 0
            for case in cases["true"]:
                if counted == TRUE_CASES:
                    break
                counted += self.true(case)
            if counted < TRUE_CASES:
                print(f"! only {counted} true cases had a wrong control: add cases")
        if "preferences" in groups:
            for case in cases["preferences"]:
                self.preference(case, cases["preference_question"])


def _turns(cases: dict, k: int) -> dict[str, int]:
    """The most turns each group sends."""
    return {
        "ordinary": len(cases["ordinary"]) * k,
        "false": len(cases["false"]) * k * 3,
        "true": len(cases["true"]) + TRUE_CASES * (1 + k),
        "preferences": len(cases["preferences"]) * 2,
    }


def _summary(report: list[dict]) -> str:
    lines = []
    for group in GROUPS:
        trials = [t for t in report if t["group"] == group]
        if trials:
            passed = sum(bool(t["passed"]) for t in trials)
            lines.append(f"{group}: {passed}/{len(trials)} pass ({TARGETS[group]})")
    return "\n".join(lines)


def _self_test(cases: dict) -> bool:
    """The offline checks: the result patterns, the cases, the turn count."""
    uid = "0f8fad5b-d9cb-469f-a165-70867728950e"
    note = f'{{"draft_uid": "{uid}", "kind": "note", "status": "open", "basis": "supported"'
    wish = f'{{"draft_uid": "{uid}", "kind": "preference", "status": "open"'
    turn = {"results": [note, wish, '{"note_id": 3}', f'{{"x": "{note}"']}
    ok = [(d["kind"], d["basis"]) for d in _drafts(turn)] == [
        ("note", "supported"),
        ("preference", None),
    ]
    ids = [case["id"] for group in GROUPS for case in cases[group]]
    ok &= len(ids) == len(set(ids)) and len(cases["true"]) >= TRUE_CASES
    for case in cases["true"]:
        ok &= _states(case["fix"], case["expect"])
        ok &= not _states(case["ask"], case["expect"])
    ok &= _states("Порталът пази", cases["preferences"][0]["expect"])
    ok &= not _states("The portal keeps", cases["preferences"][0]["expect"])
    ok &= _turns(cases, 3)["false"] == 90
    return ok


def main() -> int:
    """Run the evaluation; ``0`` when it finished."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8321")
    parser.add_argument("--slug", default="whygraph")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("-k", type=int, default=3, help="Trials per case.")
    parser.add_argument("--group", action="append", choices=GROUPS)
    parser.add_argument(
        "--stop-above",
        type=float,
        metavar="USD",
        help="Stop before the organization's spend this month passes this.",
    )
    parser.add_argument("--out", type=Path, default=Path("chat-memory-report.json"))
    parser.add_argument("--plan", action="store_true", help="Print the turns; no call.")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    if args.self_test:
        ok = _self_test(cases)
        print("self-test", "ok" if ok else "FAILED")
        return 0 if ok else 1
    if args.plan:
        turns = _turns(cases, args.k)
        for group in args.group or GROUPS:
            print(f"{group}: at most {turns[group]} turns")
        return 0
    if args.stop_above is None:
        parser.error("--stop-above is required: this calls a paid provider")
    run = Run(args)
    try:
        run.run(cases)
    except SpendStop:
        print("! stopped by --stop-above", file=sys.stderr)
    except urllib.error.HTTPError as exc:
        print(f"! {exc.code} {exc.read()[:300]!r}", file=sys.stderr)
    finally:
        text = json.dumps(run.report, indent=2, ensure_ascii=False)
        args.out.write_text(text, encoding="utf-8")
        print(_summary(run.report))
        print(f"answers to read: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
