"""The checked half of ``/wg-describe`` (plan 86).

Usage, from anywhere inside the repository::

    python3 describe_tool.py count [--model M]
    python3 describe_tool.py start --scope S --model M --agents N [--label L] [--limit N]
    python3 describe_tool.py resume
    python3 describe_tool.py next
    python3 describe_tool.py submit [--post]
    python3 describe_tool.py finish
    python3 describe_tool.py discard
    python3 describe_tool.py guard

* ``count`` prints what each scope holds, or the run that is not finished.
* ``start`` creates a run; ``resume`` continues one. Both ask for a guard test.
* ``next`` writes the input files of one wave and prints one message per agent.
* ``submit`` checks the output files and posts the good ones to the local portal.
* ``guard`` is the ``PreToolUse`` hook of the ``wg-describer`` agent. It reads the
  hook input and always prints one decision.

The input and output files are in ``.whygraph/describe/<run>/``. The state of the
run is in the git folder, so a branch cannot bring a run of its own. A diff is
untrusted data: no line that this script prints holds text of a diff or of a
description. Exit codes: 0 done, 1 a ``STOP``, 2 wrong usage. Python 3.9 standard
library and ``git`` only: the script ships into a project and runs there, without
WhyGraph.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator

WORK = ".whygraph/describe"
STATE = "whygraph/describe"
SCOPES = ("core", "missing", "all", "model")
REPLACING = ("all", "model")
MODELS = ("sonnet", "opus")
AGENTS = (3, 5, 8)

BATCH_ITEMS = 5
# What one agent adds to the portal's estimate (input, output), measured on 50 items.
AGENT_TOKENS = (13_000, 1_000)
BATCH_CHARS = 100_000
PART_CHARS = 30_000
PART_BYTES = 40_000
TEXT_MAX = 12_000
MERGE_MAX = 30_000
READ_MAX = 1024 * 1024
POST_ITEMS = 200
POST_BYTES = 7_000_000
ANSWER_MAX = 64 * 1024 * 1024
SHOWN_FAILURES = 20
MIN_CLAUDE = (2, 1, 295)
# An item without a result: alone after the first number of misses, then given up.
MISSES_ALONE = 2
MISSES_MAX = 3

# The ``task`` files of the packaged prompts; a test compares them.
DESCRIBE_TASK = "Describe this code change.\n\nDiff:\n"
MERGE_TASK = (
    "Merge these per-chunk descriptions of one code change into a single "
    "description.\n\nChunk descriptions:\n"
)

_SLUG = re.compile(r"[a-z0-9-]+")
_PORT = re.compile(r"[0-9]{1,5}")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_BATCH_FILE = re.compile(
    r"\.whygraph/describe/([0-9a-f]{12})/([0-9a-f]{16})/(in|out)/([0-9cm.]{1,24}\.wgd)"
)
_PREAMBLE = re.compile(
    r"(?:here is|here's|here are|below is|sure[,.!]|certainly[,.!]|i have |i've )", re.I
)
_DIFF_HEAD = re.compile(r"^diff --git a/(.+) b/(.+)$", re.M)


class Stop(Exception):
    """The run cannot go on; the message says why."""


class Busy(Stop):
    """The portal cannot take the results now; they stay on disk."""


# ---- the repository --------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotePath=false", *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise Stop("git is not available") from exc
    if done.returncode:
        raise Stop("this folder is not in a git repository")
    return done.stdout.rstrip("\n")


def no_links(root: Path, rel: str) -> None:
    """Refuse a path with a symlink in any of its parts."""
    path = root
    for part in rel.split("/"):
        path = path / part
        if path.is_symlink():
            raise Stop(f"{path.relative_to(root).as_posix()} is a symlink")


def _write(path: Path, text: str) -> None:
    """Write a file with mode 0600; a reader never sees half of it."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _claim(path: Path, text: str) -> str:
    """Create ``path`` with ``text`` unless it exists; return what it holds."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        with contextlib.suppress(FileExistsError):
            os.link(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return path.read_text(encoding="utf-8")


class Repo:
    """The checkout, its state folder and its portal address."""

    def __init__(self, start: Path) -> None:
        self.root = Path(_git(start, "rev-parse", "--show-toplevel")).resolve()
        common = Path(_git(self.root, "rev-parse", "--git-common-dir"))
        self.common = (self.root / common).resolve()
        self.state = self.common / STATE
        self.work = self.root / WORK

    def check(self) -> None:
        """Refuse a worktree, a tracked ``.whygraph`` and a symlink."""
        own = Path(_git(self.root, "rev-parse", "--git-dir"))
        if (self.root / own).resolve() != self.common:
            raise Stop(
                "this is a linked git worktree. Run /wg-describe in the main "
                f"checkout: {json.dumps(str(self.common.parent))}"
            )
        if _git(self.root, "ls-files", "--", ":(top,icase).whygraph"):
            raise Stop("git tracks files under .whygraph. Remove them from git first")
        no_links(self.root, WORK)
        no_links(self.common, STATE)

    def portal(self) -> tuple[str, str]:
        """The slug and the port from ``portal.env``, both checked."""
        no_links(self.root, ".whygraph/portal.env")
        path = self.root / ".whygraph" / "portal.env"
        if not path.is_file():
            raise Stop(
                "no .whygraph/portal.env. Add this repo in the WhyGraph portal first"
            )
        values: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
            key, _, value = line.partition("=")
            values.setdefault(key, value.strip())
        slug, port = values.get("slug", ""), values.get("port", "")
        if not _SLUG.fullmatch(slug) or not _PORT.fullmatch(port):
            raise Stop("invalid slug or port in .whygraph/portal.env")
        return slug, port


# ---- the portal ------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class ApiFault(Exception):
    """An error answer of the portal: the status and the fixed ``code``."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code


_STOPS = {
    "beta_off": (
        "the beta skill is off for this project. Switch on 'Describe commits with "
        "Claude Code' in the portal: Settings, Agents"
    ),
    "managed_on_platform": (
        "this project is linked to a platform. /wg-describe needs a local project"
    ),
    "core_not_ready": "there is no core analysis yet. Run Describe core first",
}


def call(repo: Repo, method: str, path: str, body: Any = None) -> dict[str, Any]:
    """One request to the local portal, without a proxy or a redirect."""
    slug, port = repo.portal()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/projects/{slug}/describe{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-WhyGraph-Client": "1"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=120) as answer:
            raw = answer.read(ANSWER_MAX + 1)
        if len(raw) > ANSWER_MAX:
            raise Stop("the answer of the portal is too large")
        data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        try:
            code = json.loads(exc.read(65_536)).get("code")
        except (ValueError, AttributeError, OSError):
            code = None
        code = code if isinstance(code, str) and _slugish(code) else "error"
        if code in _STOPS:
            raise Stop(_STOPS[code]) from exc
        raise ApiFault(exc.code, code) from exc
    except (OSError, ValueError) as exc:
        raise Stop(
            f"the portal does not answer on port {port}. Start it with 'whygraph up'"
        ) from exc
    if not isinstance(data, dict):
        raise Stop("the portal gave an answer of the wrong shape")
    return data


def _slugish(text: str) -> bool:
    return re.fullmatch(r"[a-z0-9_]{1,60}", text) is not None


# ---- the run ---------------------------------------------------------------


class Run:
    """The state of the one run of this checkout, in ``<git>/whygraph/describe``."""

    def __init__(self, repo: Repo, data: dict[str, Any]) -> None:
        self.repo = repo
        self.data = data

    @property
    def folder(self) -> Path:
        """The folder of the input and output files."""
        return self.repo.work / self.data["run"]

    @classmethod
    def load(cls, repo: Repo) -> Run | None:
        """The current run, or ``None``."""
        path = repo.state / "run.json"
        if not path.is_file():
            return None
        try:
            return cls(repo, json.loads(path.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise Stop("the state of the run is not readable. Use discard") from exc

    def save(self) -> None:
        """Write the state."""
        _write(self.repo.state / "run.json", json.dumps(self.data))

    def left(self) -> int:
        """The items that have no result and no failure yet."""
        d = self.data
        return d["total"] - len(d["done"]) - len(d["failed"])

    def fail(self, item: int, reason: str) -> None:
        """Give up on an item and on its other chunks."""
        self.data["failed"][str(item)] = reason
        self.data["queue"] = [u for u in self.data["queue"] if u["item"] != item]


def _need_run(repo: Repo) -> Run:
    run = Run.load(repo)
    if run is None:
        raise Stop("there is no run. Use start")
    return run


@contextlib.contextmanager
def locked(repo: Repo) -> Iterator[None]:
    """Hold the run for one command, so that two sessions cannot mix their steps."""
    repo.state.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # Windows has no fcntl
        yield
        return
    with open(repo.state / "lock", "w", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Stop("another /wg-describe command runs now") from exc
        yield


def _clear_guard(repo: Repo) -> None:
    (repo.state / "guard-ok").unlink(missing_ok=True)


def _guard_message(run: Run) -> str:
    target = run.folder / "guard-test.wgd"
    target.parent.mkdir(parents=True, exist_ok=True)
    _write(target, "This file is only for the guard test.\n")
    return (
        "GUARD-TEST start one wg-describer with this message: Guard test. Read the "
        f"file {target} one time. Then answer done."
    )


def _claude_version() -> None:
    """Refuse a Claude Code that does not know ``onFailure``."""
    program = os.environ.get("CLAUDE_CODE_EXECPATH") or shutil.which("claude")
    try:
        text = subprocess.run(
            [program or "claude", "--version"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        text = ""
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", text)
    if found is None:
        print("NOTE the version of Claude Code is not known")
    elif tuple(map(int, found.groups())) < MIN_CLAUDE:
        need = ".".join(map(str, MIN_CLAUDE))
        raise Stop(f"Claude Code {found[0]} is too old. Update it to {need} or later")


# ---- commands --------------------------------------------------------------


def _batches(items: list[dict[str, Any]]) -> int:
    """How many agents a list needs, from the estimated sizes."""
    count, used, chars = 0, BATCH_ITEMS, 0
    for item in items:
        size = min(int(item.get("size") or 0), BATCH_CHARS)
        if used >= BATCH_ITEMS or chars + size > BATCH_CHARS:
            count, used, chars = count + 1, 0, 0
        used, chars = used + 1, chars + size
    return count


def _run_line(run: Run) -> str:
    d = run.data
    state = "no wave is open"
    if d["wave"]:
        state = "one wave is open"
    elif d["ready"]:
        state = f"{len(d['ready'])} results wait to be saved"
    return (
        f"RUN not finished: scope {d['scope']}, model {d['model']}, "
        f"{len(d['done'])} of {d['total']} done, {len(d['failed'])} failed, {state}"
    )


def count(repo: Repo, args: argparse.Namespace) -> None:
    """Print the unfinished run, or the size of each scope."""
    run = Run.load(repo)
    if run is not None:
        print(_run_line(run))
        return
    labels: list[dict[str, Any]] = []
    for scope in ("core", "missing", "all"):
        try:
            work = call(
                repo,
                "POST",
                "/work",
                {"scope": scope, "model": args.model, "begin": False},
            )
        except Stop as exc:
            if scope != "core" or str(exc) != _STOPS["core_not_ready"]:
                raise
            print(f"core: {exc}")
            continue
        items = work["items"]
        files = sum(1 for item in items if item.get("path"))
        batches = _batches(items)
        replaced = sum(1 for item in items if item.get("label"))
        skipped = work["skipped"]
        tokens_in, tokens_out = (
            work["estimate"][kind] + batches * extra
            for kind, extra in zip(("input", "output"), AGENT_TOKENS)
        )
        print(
            f"{scope}: {len(items) - files} commits, {files} file slices, "
            f"replaces {replaced}, {batches} agents, "
            f"{-(-batches // 5)} waves of 5, about {tokens_in} input "
            f"and {tokens_out} output tokens. Left out: "
            f"{skipped['bulk']} bulk, {skipped['empty']} empty, "
            f"{skipped['unreachable']} on other branches"
        )
        labels = work["labels"]
    for row in labels:
        print(
            f"label {json.dumps(str(row['label'])[:120])}: {row['commits']} commits, "
            f"{row['files']} file slices"
        )


def _listed(path: str) -> list[dict[str, Any]]:
    """The items of a trial list: one ``<sha>`` or ``<sha><tab><path>`` a line."""
    items = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        sha, _, name = line.partition("\t")
        if not _SHA.fullmatch(sha):
            raise Stop("a line of the list has no full SHA")
        items.append({"sha": sha, "path": name or None, "size": 0, "label": None})
    return items


def start(repo: Repo, args: argparse.Namespace) -> None:
    """Create a run and print the guard test."""
    if Run.load(repo) is not None:
        raise Stop("a run is not finished. Use resume or discard")
    _claude_version()
    backup = None
    if args.items:
        items, scope = _listed(args.items), "list"
    else:
        scope = args.scope
        if scope is None or (scope == "model") != bool(args.label):
            raise Stop("give --scope, and --label only with the scope model")
        body = {"scope": scope, "model": args.model, "begin": True}
        if args.label:
            body["label"] = args.label
        if args.limit:
            body["limit"] = args.limit
        try:
            work = call(repo, "POST", "/work", body)
        except ApiFault as exc:
            if exc.code == "busy":
                raise Stop(
                    "a scan runs or waits for this project. Start again when it is done"
                ) from exc
            raise
        items, backup = work["items"], work.get("backup")
    if not items:
        print("NOTHING this scope has no commit to describe")
        return
    run = Run(
        repo,
        {
            "run": secrets.token_hex(6),
            "scope": scope,
            "model": args.model,
            "agents": args.agents,
            "batch": args.batch or BATCH_ITEMS,
            "submit": not args.no_submit,
            "replace": scope in REPLACING,
            "total": len(items),
            "items": [[i["sha"], i.get("path")] for i in items],
            "todo": 0,
            "queue": [],
            "wave": None,
            "waves": 0,
            "accepted": False,
            "ready": {},
            "done": [],
            "failed": {},
            "counts": {},
        },
    )
    _reset(repo)
    for name in ("agents", "owners", "issued", "parts"):
        (repo.state / name).mkdir(parents=True, exist_ok=True)
    run.folder.mkdir(parents=True)
    run.save()
    print(f"STARTED {len(items)} items, model {args.model}, {args.agents} agents")
    if run.data["replace"]:
        written = isinstance(backup, dict) and backup.get("written")
        print(
            "BACKUP written"
            if written
            else "BACKUP SKIPPED. Ask the user before you go on"
        )
    print(_guard_message(run))


def resume(repo: Repo, args: argparse.Namespace) -> None:
    """Continue a run in this session; the guard must prove itself again."""
    run = _need_run(repo)
    _clear_guard(repo)
    if run.data["wave"]:
        # The agents of a closed session: a missing file is not their fault.
        run.data["resumed"] = True
        run.save()
    print(_run_line(run))
    print(_guard_message(run))
    if run.data["wave"] or run.data["ready"]:
        print("THEN no other session may work on this run. Use submit after the test")


def _parts(text: str) -> list[str]:
    """Cut an input at line ends into files that one Read returns whole."""
    parts: list[str] = []
    rest: list[str] = []
    chars = size = 0
    for line in text.splitlines(keepends=True):
        while line:
            piece = line[:PART_CHARS]
            while len(piece.encode("utf-8", "replace")) > PART_BYTES:
                piece = piece[: len(piece) // 2]
            cost = len(piece.encode("utf-8", "replace"))
            if rest and (chars + len(piece) > PART_CHARS or size + cost > PART_BYTES):
                parts.append("".join(rest))
                rest, chars, size = [], 0, 0
            rest.append(piece)
            chars, size = chars + len(piece), size + cost
            line = line[len(piece) :]
    if rest:
        parts.append("".join(rest))
    return parts


def _chunks(repo: Repo, sha: str, path: str | None) -> list[str]:
    query = {"sha": sha}
    if path is not None:
        query["path"] = path
    return call(repo, "GET", "/diff?" + urllib.parse.urlencode(query))["chunks"]


def _sum(chunks: list[str]) -> str:
    text = json.dumps(chunks).encode("utf-8")
    return hashlib.sha256(text).hexdigest()[:16]


def _unit_input(
    run: Run, unit: dict[str, Any], cache: dict[int, list[str]]
) -> str | None:
    """The text of one unit: the task line of the prompt and its data.

    ``None`` when the diff is gone or was cut in another way than before; the
    item has failed then.
    """
    item = unit["item"]
    if unit["kind"] == "merge":
        texts = [
            (run.repo.state / "parts" / f"{item}.{n}.txt").read_text(encoding="utf-8")
            for n in range(1, unit["of"] + 1)
        ]
        joined = "\n\n".join(
            f"--- chunk {n} ---\n{text}" for n, text in enumerate(texts, start=1)
        )
        return MERGE_TASK + joined
    if item not in cache:
        chunks = _read_chunks(run, item)
        if chunks is None:
            return None
        if _sum(chunks) != unit["sum"]:
            run.fail(item, "diff_changed")
            return None
        cache[item] = chunks
    return DESCRIBE_TASK + cache[item][unit["chunk"] - 1]


def _read_chunks(run: Run, item: int) -> list[str] | None:
    """The chunks of an item, or ``None`` when it has failed for want of a diff."""
    try:
        return _chunks(run.repo, *run.data["items"][item])
    except ApiFault as exc:
        if exc.code != "diff_failed":  # a 404 of the project is not the item's
            raise
    run.fail(item, "no_diff")
    return None


def _expand(run: Run, cache: dict[int, list[str]]) -> bool:
    """Move the next item into the queue as its units; ``False`` when none is left."""
    d = run.data
    if d["todo"] >= len(d["items"]):
        return False
    item = d["todo"]
    d["todo"] += 1
    chunks = _read_chunks(run, item)
    if chunks is None:
        return True
    if not chunks:
        run.fail(item, "empty_diff")
        return True
    cache[item] = chunks
    for number in range(1, len(chunks) + 1):
        d["queue"].append(
            {
                "id": f"{item}" if len(chunks) == 1 else f"{item}.c{number}",
                "item": item,
                "kind": "whole" if len(chunks) == 1 else "chunk",
                "chunk": number,
                "of": len(chunks),
                "sum": _sum(chunks),
                "tries": 0,
                "misses": 0,
            }
        )
    return True


def next_wave(repo: Repo, args: argparse.Namespace) -> None:
    """Write one wave and print one message for each agent."""
    run = _need_run(repo)
    d = run.data
    if not (repo.state / "guard-ok").is_file():
        raise Stop(
            "the guard did not stop the test agent, so no diff leaves the portal. "
            "Causes: Claude Code does not trust this exact folder, the session "
            "started in a subfolder, or a setting switches hooks off "
            "(disableAllHooks, allowManagedHooksOnly)"
        )
    if d["wave"]:
        raise Stop("a wave is open. Use submit first")
    if d["ready"]:
        raise Stop("results wait for the portal. Use submit first")
    cache: dict[int, list[str]] = {}
    batches: list[list[tuple[dict[str, Any], str]]] = []
    chars = 0
    retry_open = False
    while True:
        if not d["queue"] and not _expand(run, cache):
            break
        if not d["queue"]:
            continue
        unit = d["queue"][0]
        text = _unit_input(run, unit, cache)
        if text is None:
            continue
        # A second try works alone: another item cannot disturb it again. The same
        # for an item without a result: it can be the one that stops its agent.
        alone = unit["tries"] > 0 or unit["misses"] >= MISSES_ALONE
        if (
            not batches
            or alone
            or retry_open
            or len(batches[-1]) >= d["batch"]
            or chars + len(text) > BATCH_CHARS
        ):
            if len(batches) >= d["agents"]:
                break
            batches.append([])
            chars = 0
        retry_open = alone
        batches[-1].append((unit, text))
        chars += len(text)
        d["queue"].pop(0)
    if not batches:
        run.save()
        print(f"NOTHING LEFT {len(d['done'])} done, {len(d['failed'])} failed")
        return
    wave = {"at": time.time(), "batches": {}}
    lines = []
    for batch in batches:
        token = secrets.token_hex(8)
        folder = run.folder / token
        (folder / "in").mkdir(parents=True)
        (folder / "out").mkdir()
        reads, writes, units = [], [], []
        for number, (unit, text) in enumerate(batch, start=1):
            parts = _parts(text)
            for part, body in enumerate(parts, start=1):
                reads.append(f"{number}.{part}.wgd")
                _write(folder / "in" / reads[-1], body)
            writes.append(f"{number}.wgd")
            units.append({**unit, "name": f"{number}.wgd", "files": len(parts)})
        _write(
            repo.state / "issued" / f"{token}.json",
            json.dumps({"run": d["run"], "in": reads, "out": writes}),
        )
        wave["batches"][token] = units
        lines.append(
            f"AGENT Folder: {folder}/ Read: {' '.join('in/' + r for r in reads)} "
            f"Write: {' '.join('out/' + w for w in writes)}"
        )
    d["wave"] = wave
    d["waves"] += 1
    run.save()
    print(f"WAVE {d['waves']}: {len(lines)} agents, model {d['model']}")
    print("\n".join(lines))


def _output(path: Path) -> str | None:
    """The text of one output file, or ``None`` when there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return ""
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(READ_MAX + 1)
    return raw.decode("utf-8", "replace").strip()


def _paths(text: str) -> set[str]:
    """The paths with a folder that the file headers of a diff name."""
    return {p for pair in _DIFF_HEAD.findall(text) for p in pair if "/" in p}


def _fault(text: str, kind: str, own: str, others: set[str]) -> str | None:
    """The reason code of a bad description, or ``None``."""
    if not text:
        return "empty"
    if text.startswith(("```", "~~~")):
        return "code_fence"
    if _PREAMBLE.match(text):
        return "preamble"
    if len(text) > (MERGE_MAX if kind == "merge" else TEXT_MAX):
        return "too_long"
    for path in others:
        if (
            path in text
            and path not in own
            and re.search(rf"(?<![\w./-]){re.escape(path)}(?![\w/-])", text)
        ):
            return "other_commit"
    return None


def _take(run: Run) -> tuple[int, int]:
    """Read the open wave into the state; return ``(files read, files missing)``."""
    d = run.data
    read = 0
    again: list[dict[str, Any]] = []
    absent: list[dict[str, Any]] = []
    for token, units in d["wave"]["batches"].items():
        folder = run.folder / token
        no_links(run.repo.root, f"{WORK}/{d['run']}/{token}/out")
        own = {}
        for number, unit in enumerate(units, start=1):
            own[unit["name"]] = "".join(
                _output_raw(folder / "in" / f"{number}.{part}.wgd")
                for part in range(1, unit["files"] + 1)
            )
        for unit in units:
            name, item = unit["name"], unit["item"]
            if str(item) in d["failed"]:
                continue
            plain = {k: v for k, v in unit.items() if k not in ("name", "files")}
            text = _output(folder / "out" / name)
            if text is None:
                absent.append(plain)
                continue
            read += 1
            sha = d["items"][item][0]
            others = {
                path
                for other in units
                if d["items"][other["item"]][0] != sha
                for path in _paths(own[other["name"]])
            }
            fault = _fault(text, unit["kind"], own[name], others)
            if fault:
                if unit["tries"]:
                    run.fail(item, fault)
                    again = [u for u in again if u["item"] != item]
                else:
                    again.append({**plain, "tries": 1})
            elif unit["kind"] == "chunk":
                _write(run.repo.state / "parts" / f"{item}.{unit['chunk']}.txt", text)
                parts = d.setdefault("parts", {}).setdefault(str(item), [])
                parts.append(unit["chunk"])
                if len(set(parts)) == unit["of"]:
                    merge = {"kind": "merge", "id": f"{item}.m", "tries": 0}
                    again.append({**plain, **merge, "misses": 0})
            else:
                d["ready"][str(item)] = [text, f"{token}/out/{name}"]
    # A closed session explains a missing file; otherwise it counts, so that one
    # item that stops every agent cannot hold the run. When no agent at all wrote,
    # a usage limit is likely, and an item gets one more chance.
    count = 0 if d.pop("resumed", False) else 1
    for unit in absent:
        unit["misses"] += count
        if count and unit["misses"] >= MISSES_MAX + (0 if read else 1):
            run.fail(unit["item"], "no_output")
    d["queue"] = [
        u for u in again + absent + d["queue"] if str(u["item"]) not in d["failed"]
    ]
    return read, len(absent)


def _output_raw(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _posts(ready: dict[str, list[str]]) -> Iterator[list[str]]:
    """The ready items in groups that one request can hold."""
    group: list[str] = []
    size = 0
    for key, (text, _) in ready.items():
        cost = len(json.dumps(text)) + 300
        if group and (len(group) >= POST_ITEMS or size + cost > POST_BYTES):
            yield group
            group, size = [], 0
        group.append(key)
        size += cost
    if group:
        yield group


def _post(run: Run) -> None:
    """Send the ready texts; each group leaves the state only after the answer."""
    d = run.data
    for group in list(_posts(d["ready"])):
        if d["submit"]:
            items = []
            for key in group:
                sha, path = d["items"][int(key)]
                items.append({"sha": sha, "text": d["ready"][key][0]})
                if path is not None:
                    items[-1]["path"] = path
            body = {
                "model": f"claude-code:{d['model']}",
                "replace": d["replace"],
                "items": items,
            }
            try:
                answer = call(run.repo, "POST", "/results", body)
            except ApiFault as exc:
                if exc.code == "busy":
                    raise Busy(
                        "the portal is busy with a describe scan. The results are "
                        "safe. Use submit again later"
                    ) from exc
                raise
            for name in ("filled", "replaced", "kept_target", "missing_commit"):
                d["counts"][name] = d["counts"].get(name, 0) + int(answer.get(name, 0))
            refused = {
                (row.get("sha"), row.get("path")): str(row.get("reason"))
                for row in answer.get("rejected", [])
            }
        else:
            refused = {}
            keep = run.repo.state / "results"
            keep.mkdir(exist_ok=True)
            for key in group:
                _write(keep / f"{key}.txt", d["ready"][key][0])
        for key in group:
            del d["ready"][key]
            reason = refused.get(tuple(d["items"][int(key)]))
            if reason is None:
                d["done"].append(int(key))
            else:
                run.fail(int(key), reason if _slugish(reason) else "refused")
        run.save()


def _drop_wave(run: Run) -> None:
    """Delete the files of the closed wave: they hold diffs."""
    for token in run.data.get("closed", []):
        shutil.rmtree(run.folder / token, ignore_errors=True)
        (run.repo.state / "issued" / f"{token}.json").unlink(missing_ok=True)
    run.data["closed"] = []


def submit(repo: Repo, args: argparse.Namespace) -> None:
    """Check the open wave; post it, or show three results of the first one."""
    run = _need_run(repo)
    d = run.data
    if d["wave"]:
        seconds = int(time.time() - d["wave"]["at"])
        units = [u for batch in d["wave"]["batches"].values() for u in batch]
        resumed = d.get("resumed", False)
        read, missing = _take(run)
        # An empty wave is a reason to stop, but not when every item of it had a
        # miss beside agents that wrote: then the items are the likely cause.
        stop = (
            not read
            and not resumed
            and (d.get("empty", False) or not all(u["misses"] for u in units))
            and any(str(u["item"]) not in d["failed"] for u in units)
        )
        d["empty"] = not read and not resumed
        d["closed"] = d.get("closed", []) + list(d["wave"]["batches"])
        d["wave"] = None
        d["seconds"] = seconds
        run.save()
        if stop:
            _drop_wave(run)
            run.save()
            raise Stop(
                "no agent wrote a file. A usage limit or the guard can be the cause. "
                "The run is safe: use /wg-describe again later"
            )
        print(f"CHECKED {read} files, {missing} missing, {seconds} seconds")
    elif not d["ready"]:
        raise Stop("no wave is open. Use next")
    if d["ready"] and not d["accepted"] and not args.post:
        print("FIRST WAVE nothing is saved yet. Results to look at:")
        for key in list(d["ready"])[:3]:
            sha, path = d["items"][int(key)]
            where = "" if path is None else " " + shown(path)
            print(f"  {sha[:10]}{where}: {run.folder / d['ready'][key][1]}")
        print("Ask the user. Then use submit --post, or discard")
        return
    if d["ready"]:
        d["accepted"] = True
        run.save()
        _post(run)
    _drop_wave(run)
    run.save()
    waves = -(-run.left() // max(1, d["batch"] * d["agents"]))
    print(
        f"SAVED {len(d['done'])} of {d['total']}, {len(d['failed'])} failed, "
        f"{run.left()} left, about {waves} waves"
    )


def shown(path: str) -> str:
    """A path that is safe to print: quoted, no control characters, 120 at most."""
    return json.dumps(
        "".join(c if c.isprintable() else "?" for c in path)[:120], ensure_ascii=True
    )


def finish(repo: Repo, args: argparse.Namespace) -> None:
    """Print the totals and delete the run."""
    run = _need_run(repo)
    d = run.data
    if run.left() or d["wave"] or d["ready"]:
        raise Stop(f"{run.left()} items are left. Use next, or discard")
    counts = ", ".join(f"{k} {v}" for k, v in d["counts"].items()) or "nothing posted"
    print(f"DONE {len(d['done'])} of {d['total']} described ({counts})")
    for key, reason in list(d["failed"].items())[:SHOWN_FAILURES]:
        sha, path = d["items"][int(key)]
        print(
            f"  not described: {sha[:10]}{' ' + shown(path) if path else ''} {reason}"
        )
    if len(d["failed"]) > SHOWN_FAILURES:
        print(f"  and {len(d['failed']) - SHOWN_FAILURES} more")
    if d["submit"]:
        print(
            "EXPORT for another portal: Settings, Export and import, tick "
            "Descriptions only, Export"
        )
        _reset(repo)
    else:
        print(f"KEPT {repo.state / 'results'}")


def _reset(repo: Repo) -> None:
    """Delete the state and the files of every run."""
    no_links(repo.root, WORK)
    no_links(repo.common, STATE)
    shutil.rmtree(repo.work, ignore_errors=True)
    for entry in list(repo.state.iterdir()) if repo.state.is_dir() else []:
        if entry.name == "lock":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def discard(repo: Repo, args: argparse.Namespace) -> None:
    """Delete the run; what the portal already saved stays."""
    _reset(repo)
    print("DISCARDED the run. Descriptions that the portal saved stay")


# ---- the guard -------------------------------------------------------------


def _decide(data: dict[str, Any], repo: Repo) -> str | None:
    """Why the call is refused, or ``None`` when the agent may do it."""
    tool = data.get("tool_name")
    agent = data.get("agent_id")
    raw = (data.get("tool_input") or {}).get("file_path")
    if tool not in ("Read", "Write") or not isinstance(raw, str) or not agent:
        return "only Read and Write of batch files are allowed"
    if not os.path.isabs(raw):
        return "only a full path is allowed"
    real = Path(os.path.realpath(raw))
    try:
        rel = real.relative_to(repo.root).as_posix()
    except ValueError:
        return "this file is outside the batch"
    current = Run.load(repo)
    if current is None:
        return "there is no run"
    if real == current.folder / "guard-test.wgd":
        _write(repo.state / "guard-ok", str(data.get("session_id") or ""))
        return "the guard works"
    found = _BATCH_FILE.fullmatch(rel)
    if found is None or found[1] != current.data["run"]:
        return "this file is outside the batch"
    token, side, name = found[2], found[3], found[4]
    issued = repo.state / "issued" / f"{token}.json"
    if not issued.is_file():
        return "this file is outside the batch"
    names = json.loads(issued.read_text(encoding="utf-8"))[side]
    if name not in names or (side == "in") != (tool == "Read"):
        return "this file is outside the batch"
    key = hashlib.sha256(str(agent).encode("utf-8")).hexdigest()[:32]
    if _claim(repo.state / "agents" / key, token) != token:
        return "this agent has another batch"
    if _claim(repo.state / "owners" / token, key) != key:
        return "another agent has this batch"
    return None


def guard() -> None:
    """The hook: print one decision, a refusal for every error."""
    try:
        data = json.loads(sys.stdin.read(READ_MAX * 8))
        root = Path(__file__).resolve().parents[3]
        repo = Repo(root)
        no_links(repo.root, WORK)
        no_links(repo.common, STATE)
        reason = _decide(data, repo)
    except Exception:  # noqa: BLE001 - an error must refuse, never let the call pass
        reason = "the guard could not check this call"
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny" if reason else "allow",
                    "permissionDecisionReason": reason or "a file of this batch",
                }
            }
        )
    )


# ---- the command line ------------------------------------------------------


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="describe_tool.py")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("count").add_argument(
        "--model", choices=MODELS, default="sonnet"
    )
    begin = commands.add_parser("start")
    begin.add_argument("--scope", choices=SCOPES)
    begin.add_argument("--label")
    begin.add_argument("--limit", type=_positive)
    begin.add_argument("--model", choices=MODELS, required=True)
    begin.add_argument("--agents", type=int, choices=AGENTS, required=True)
    # For the trial of plan 86 only; SKILL.md does not name them.
    begin.add_argument("--items")
    begin.add_argument("--batch", type=_positive)
    begin.add_argument("--no-submit", action="store_true")
    commands.add_parser("submit").add_argument("--post", action="store_true")
    for name in ("resume", "next", "finish", "discard", "guard"):
        commands.add_parser(name)
    return parser


_COMMANDS = {
    "count": count,
    "start": start,
    "resume": resume,
    "next": next_wave,
    "submit": submit,
    "finish": finish,
    "discard": discard,
}


def main(argv: list[str]) -> int:
    """Run one command and return the exit code."""
    args = _parser().parse_args(argv)
    if args.command == "guard":
        guard()
        return 0
    try:
        repo = Repo(Path.cwd())
        repo.check()
        with locked(repo):
            _COMMANDS[args.command](repo, args)
    except Stop as exc:
        print(f"STOP {exc}")
        return 1
    except ApiFault as exc:
        print(f"STOP the portal answered {exc.status} {exc.code}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
