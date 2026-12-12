"""Plan 72 trial: suggest project notes from what a project's people wrote.

Phase 0 of plan 72 (``plans/72-suggest-notes/plan.md``, sections 5.2 to 5.7,
6.1, 11.2 and 11.3). The script collects candidate texts from a **copy** of a
project's WhyGraph database and from the git objects at ``HEAD`` (stages 1
and 2), renders two model calls through ``claude -p`` on the owner's login
(stages 3 and 5), checks and scores the answers in code (stages 4 and 6),
writes a sheet for the owner to mark, and applies the gate of section 11.3.

Deliberately **not** pytest: ``selftest`` runs plain assertions on invented
text, and ``run`` calls a paid subscription. Output goes to
``plans/72-suggest-notes/trial/`` (gitignored). The approved repository name
is read from ``plans/72-suggest-notes/trial-repo.txt`` (gitignored); no
repository or client name is in this file.

The functions of stages 1, 2, 4 and 6 are pure (a ``Session``, a
``Repository``, no printing, no model) because Phase 1 moves them into
``src/``.

Usage
-----
::

    uv run --no-sync python scripts/note_suggest_trial.py collect --db DB --repo REPO
    uv run --no-sync python scripts/note_suggest_trial.py run --set a --model ID --dry-run
    uv run --no-sync python scripts/note_suggest_trial.py run --set a --model ID
    uv run --no-sync python scripts/note_suggest_trial.py sheet --set a --model ID
    uv run --no-sync python scripts/note_suggest_trial.py gate --set a --model ID
    uv run --no-sync python scripts/note_suggest_trial.py selftest

``run`` never pays twice for the same text: a saved answer is read again, so
a failed parse is repeated for free, and a judge failure keeps the extract
answer. To start a stage over, delete its files under ``trial/calls/``.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, SQLModel, col, create_engine, select

from whygraph.analyze.project_purpose import (
    _denied,
    _unfence,
    read_blob,
    redact_purpose_text,
)
from whygraph.analyze.rationale_generator import (
    _CODE_FENCE_RE,
    _HTML_COMMENT_RE,
    _clean_thread_comment,
    _is_machine_text,
)
from whygraph.core.code_anchor import anchor_positions
from whygraph.core.config import Config
from whygraph.db.models import Commit, CommitFileChange, ProjectNote, PullRequest
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.evidence import _linked_prs
from whygraph.mcp.notes import (
    _clean_body,
    _literal_depth,
    _normalise,
    refuse_secret_text,
)
from whygraph.services.git import Repository

ROOT = Path(__file__).resolve().parent.parent
PLAN_DIR = ROOT / "plans" / "72-suggest-notes"
TRIAL_DIR = PLAN_DIR / "trial"
DRAFTS_DIR = PLAN_DIR / "drafts"
TRIAL_REPO_FILE = PLAN_DIR / "trial-repo.txt"

KB = 1024

# --- limits of plan sections 5.2 to 5.9 -------------------------------------
PROJECT = "(project)"
TEXT_MAX = 1_500  # characters of one candidate (5.2)
THREAD_PART_MAX = 1_000  # one quotable comment of a thread
CONTEXT_PART_MAX = 400  # one context comment of a thread
BOT_PART_MAX = 300
THREAD_MIN = 40  # quotable thread, reply and revert text
COMMENT_MIN = 80
PR_MIN = 80
PR_MAX = 800
FIX_BODY_MIN = 120
FIX_MAX_FILES = 10
DOC_SECTION_MAX = 1_500
DOC_READ_BYTES = 16 * KB
DOC_ADR_NEWEST = 20
DOC_GUIDE_MAX = 6
MAX_FILES = 8  # files offered by a candidate (5.2)
WINDOW_DAYS = 365  # reach window (5.4)
BUDGET_TOTAL = 96 * KB
# Source groups in the order that leftover budget flows (5.4).
GROUPS: tuple[tuple[str, ...], ...] = (
    ("thread", "reply"),
    ("pr",),
    ("revert", "fix"),
    ("doc",),
    ("comment",),
)
GROUP_SHARE_KB = (32, 32, 12, 12, 8)
KIND_ORDER = ("thread", "reply", "comment", "pr", "revert", "fix", "doc")
STRENGTH = {"thread": 2, "reply": 2, "comment": 2, "revert": 3, "fix": 2, "pr": 1}
STRENGTH["doc"] = 1
SOURCE_WORDS = {
    "thread": "review thread",
    "reply": "reply to a review bot",
    "comment": "pull request comment",
    "revert": "revert",
    "fix": "fix commit",
    "pr": "pull request description",
    "doc": "document section",
}
RULE_WORDS = re.compile(
    r"\b(?:must|never|always|only|do not|don['’]t|because|instead of|otherwise"
    r"|so that|by design|on purpose|intentional(?:ly)?)\b",
    re.IGNORECASE,
)
BOT_LOGINS = frozenset({"dependabot", "renovate", "github-actions", "coderabbitai"})
INSTRUCTIONS_MAX = 80 * KB  # judge input: instruction files (5.5)
JUDGE_TOTAL_MAX = 120 * KB
JUDGE_RULES_MAX = 20
EXCERPT_BYTES = 2 * KB
EXCERPT_READ_BYTES = 256 * KB
NOTES_PER_ANCHOR = 5
NOTE_CHARS = 300
EXTRACT_RULES_MAX = 20
QUOTE_MIN, QUOTE_MAX = 20, 300
BODY_MAX = 300
SUGGESTION_KINDS = ("decision", "constraint", "gotcha", "convention")
PROPOSE_MAX = 10
PER_FOLDER_MAX = 2
WIDE_MAX = 2
RECURRENCE_CAP = 2.0
LEDGER_MAX = 8  # real calls (11.2)
CALL_TIMEOUT_S = 600
DOC_ADR_DIRS = (
    "docs/adr/",
    "doc/adr/",
    "docs/decisions/",
    "docs/architecture/decisions/",
    "adr/",
)
DOC_GUIDE_WORDS = ("convention", "guideline", "style", "architecture", "develop")
STATED = ("no", "instructions", "file", "note")
VERDICTS = ("confirm", "edit and confirm", "reject")
REASONS = (
    "wrong",
    "obvious from the code",
    "already documented",
    "a test or linter enforces it",
    "too vague",
    "not a rule",
    "one person's taste",
    "no longer true",
)
MODEL_SIZE = ("haiku", "sonnet", "opus")  # smaller first, for a tie (11.3)


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------


@dataclass
class Part:
    """One text of a candidate: its writer label, the text, and whether it may be quoted."""

    label: str
    text: str
    quotable: bool


@dataclass
class Candidate:
    """A source text that may state a rule (plan 5.2)."""

    kind: str
    parts: list[Part]
    anchors: list[str]
    strength: int
    date: str
    pr: int | None = None
    unit: str = ""
    link: dict[str, Any] = field(default_factory=dict)
    fingerprints: list[str] = field(default_factory=list)
    login: str = "-"
    doc_path: str | None = None
    thread_path: str | None = None
    anchor_lines: list[str] | None = None
    prerank: float = 0.0
    id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready dict."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Candidate:
        """Rebuild a candidate from :meth:`to_dict`."""
        data = dict(data)
        data["parts"] = [Part(**p) for p in data["parts"]]
        return cls(**data)


@dataclass
class Rule:
    """A rule the model returned, checked and scored (plan 5.6)."""

    from_ids: list[str]
    kind: str
    anchor: str
    body: str
    quote: str
    quote_from: str
    strength: int = 0
    recurrence: float = 1.0
    reach: int = 0
    score: float = 0.0
    source_kind: str = ""
    link: dict[str, Any] = field(default_factory=dict)
    login: str = "-"
    id: str = ""
    excerpt_path: str | None = None
    excerpt: str | None = None
    had_excerpt: bool = False
    stated: str | None = None
    contradicted: bool | None = None
    passed: bool = False
    proposed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready dict."""
        return dataclasses.asdict(self)


@dataclass
class HeadTree:
    """The files (with sizes) and folders at ``HEAD``."""

    files: dict[str, int | None]
    dirs: set[str]

    def exists(self, path: str) -> bool:
        """Whether ``path`` is a file or a folder at ``HEAD``."""
        return path in self.files or path in self.dirs


@dataclass
class Stats:
    """Counts of stage 1: what was found and what each filter dropped."""

    found: collections.Counter[str] = field(default_factory=collections.Counter)
    dropped: collections.Counter[str] = field(default_factory=collections.Counter)
    bot_prs: int = 0
    bot_commits: int = 0

    def drop(self, kind: str, reason: str) -> None:
        """Count one candidate of ``kind`` dropped by ``reason``."""
        self.dropped[f"{kind}: {reason}"] += 1


@dataclass
class Index:
    """Lookups built once from the database (renames, reach, pull requests)."""

    renames: dict[str, str]
    reach_file: collections.Counter[str]
    reach_dir: collections.Counter[str]
    reach_project: int
    prs: dict[int, PullRequest]
    prs_by_sha: dict[str, list[PullRequest]]
    logins: set[str]
    large_commit: int

    def linked(self, sha: str) -> list[PullRequest]:
        """Pull requests that contain commit ``sha``, by number."""
        return self.prs_by_sha.get(sha, [])

    def reach(self, anchor: str) -> int:
        """Distinct recent commits that changed ``anchor`` (a file, folder or project)."""
        if anchor == PROJECT:
            return self.reach_project
        return self.reach_file.get(anchor, 0) or self.reach_dir.get(anchor, 0)


class TrialError(Exception):
    """A refusal that ends the command with a message."""


class SuggestInvalid(TrialError):
    """An answer that does not parse as the expected JSON (fail closed)."""


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _jl(text: str | None) -> list[Any]:
    """A stored JSON list, or ``[]`` when it is missing or broken."""
    try:
        value = json.loads(text or "[]")
    except json.JSONDecodeError:
        return []
    return value if isinstance(value, list) else []


def _clip(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, trailing space removed."""
    return text if len(text) <= limit else text[:limit].rstrip()


def _dirname(path: str) -> str:
    """The folder of a path ('' at the root)."""
    return path.rpartition("/")[0]


def _ancestors(path: str) -> list[str]:
    """Every folder above ``path``, nearest first."""
    out = []
    folder = _dirname(path)
    while folder:
        out.append(folder)
        folder = _dirname(folder)
    return out


def is_bot_login(login: object) -> bool:
    """Whether a login names a bot (``[bot]`` or a known bot name)."""
    if not isinstance(login, str):
        return False
    low = login.lower()
    return "[bot]" in low or low in BOT_LOGINS


def is_wide(anchor: str) -> bool:
    """Whether an anchor reaches nearly every session (project or a top folder)."""
    return anchor == PROJECT or ("/" not in anchor and _literal_depth(anchor) < 2)


def log2_reach(reach: int) -> float:
    """``log2(1 + reach)``."""
    return math.log2(1 + reach)


def follow(renames: dict[str, str], path: str) -> str:
    """Follow old-to-new renames to the last path, with a cycle guard."""
    seen = {path}
    while path in renames:
        nxt = renames[path]
        if nxt in seen:
            break
        seen.add(nxt)
        path = nxt
    return path


def build_head_tree(git: Repository) -> HeadTree:
    """List every blob at ``HEAD`` and derive the folders."""
    files: dict[str, int | None] = {}
    dirs: set[str] = set()
    for entry in git.tree_entries("HEAD", recursive=True):
        if entry.type != "blob":
            continue
        files[entry.name] = entry.size
        dirs.update(_ancestors(entry.name))
    return HeadTree(files=files, dirs=dirs)


# ---------------------------------------------------------------------------
# cleaning (plan 5.2, fixed order)
# ---------------------------------------------------------------------------

_TRAILER_RE = re.compile(r"^[A-Za-z-]+-by:.*$", re.MULTILINE)
# The last label is letters only, so a version pin (``react@18.2.0``) stays.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b")
# Only the phrase itself: people write the reason on the same line.
_REVERT_PHRASE_RE = re.compile(
    r"^[ \t]*(?:This reverts commit [0-9a-f]{7,40}"
    r"(?:,?\s+reversing\s+changes made to [0-9a-f]{7,40})?"
    r"|Reverts?[ \t]+(?:[\w.-]+/[\w.-]+)?#\d+)[.,;:]?",
    re.IGNORECASE | re.MULTILINE,
)
_CR_BLOCK_RE = re.compile(
    r"<!--\s*This is an auto-generated comment[^>]*?-->"
    r"(?:.*?<!--\s*end of auto-generated comment[^>]*?-->|.*\Z)",
    re.DOTALL | re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$")
_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_CHECKBOX_RE = re.compile(r"^\s*(?:[-*+]\s+)?\[[ xX]\]")


def logins_regex(logins: Iterable[str]) -> re.Pattern[str] | None:
    """A pattern for ``@login`` of the given logins, or ``None``."""
    names = sorted({x for x in logins if x}, key=len, reverse=True)
    if not names:
        return None
    alt = "|".join(re.escape(n) for n in names)
    return re.compile(rf"(?<![\w.@/-])@(?:{alt})(?![\w-]|\.\w|/)", re.IGNORECASE)


def cut_coderabbit(text: str) -> str:
    """Remove CodeRabbit's auto-generated block and its summary section (step 2)."""
    text = _CR_BLOCK_RE.sub("", text)
    lines = text.split("\n")
    out: list[str] = []
    skip_level: int | None = None
    for line in lines:
        m = _HEADING_RE.match(line.strip())
        if skip_level is not None:
            if m and len(m.group(1)) <= skip_level:
                skip_level = None
            else:
                continue
        if m and re.search(r"summary by coderabbit", m.group(2), re.IGNORECASE):
            skip_level = len(m.group(1))
            continue
        out.append(line)
    return "\n".join(out)


def scrub(text: str, logins: re.Pattern[str] | None) -> str:
    """Steps 3 and 4: invisible characters, redaction, trailers, emails, logins.

    Redaction comes first, with the lines intact, because masking an email
    first would remove the ``@`` that its URL password rule needs.
    """
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = redact_purpose_text(text)
    text = _TRAILER_RE.sub("", text)
    text = _EMAIL_RE.sub("[email]", text)
    if logins is not None:
        text = logins.sub("@someone", text)
    return text


def clean_one(
    raw: object, logins: re.Pattern[str] | None, *, check_machine: bool = True
) -> str:
    """One text as one cleaned line, or ``""`` (machine text, or nothing left)."""
    if not isinstance(raw, str):
        return ""
    if check_machine and _is_machine_text(raw):
        return ""
    return _clean_thread_comment(scrub(raw, logins))


def strip_markup(text: str) -> str:
    """Step 5: remove HTML comments and fenced code blocks."""
    return _CODE_FENCE_RE.sub("", _HTML_COMMENT_RE.sub("", text))


def split_pieces(text: str) -> list[str]:
    """Split Markdown into paragraphs and list items (a wrapped line stays with its item).

    Headings and checkbox items are dropped.
    """
    pieces: list[str] = []
    cur: list[str] = []

    def flush() -> None:
        if cur:
            piece = "\n".join(cur).strip()
            if piece and not _CHECKBOX_RE.match(piece):
                pieces.append(piece)
            cur.clear()

    for line in strip_markup(text).split("\n"):
        stripped = line.strip()
        if not stripped:
            flush()
        elif _HEADING_RE.match(stripped):
            flush()
        elif _ITEM_RE.match(line):
            flush()
            cur.append(line)
        else:
            cur.append(line)
    flush()
    return pieces


def split_sections(text: str) -> list[str]:
    """Split Markdown into sections at headings (the heading stays in its section)."""
    sections: list[list[str]] = [[]]
    for line in strip_markup(text).split("\n"):
        if _HEADING_RE.match(line.strip()) and sections[-1]:
            sections.append([])
        sections[-1].append(line)
    return ["\n".join(s).strip() for s in sections if any(x.strip() for x in s)]


def strip_revert_boilerplate(text: str) -> str:
    """Remove the ``This reverts commit`` and ``Reverts #N`` phrases, not the reason beside them."""
    return _REVERT_PHRASE_RE.sub("", text)


def fit_parts(parts: list[Part], total: int) -> list[Part]:
    """Clip each part (context shorter than quotable text) and the whole to ``total``."""
    out: list[Part] = []
    used = 0
    for part in parts:
        part_max = THREAD_PART_MAX if part.quotable else CONTEXT_PART_MAX
        text = _clip(part.text, min(part_max, total - used))
        if not text:
            break
        out.append(Part(part.label, text, part.quotable))
        used += len(text)
    return out


# ---------------------------------------------------------------------------
# stage 1: index and candidates
# ---------------------------------------------------------------------------


def build_index(
    session: Session, tree: HeadTree | None = None, config: Config | None = None
) -> Index:
    """Build the rename map, the reach counts and the pull request lookups.

    A path that exists at ``HEAD`` (``tree``) keeps its own name; only a path
    that is gone follows the renames.
    """
    at_head = tree.files if tree is not None else {}
    config = config or Config.defaults()
    large = config.analyze.large_commit_file_count
    # old path -> new path, oldest rename first so a later one wins
    renames: dict[str, str] = {}
    rows = session.exec(
        select(CommitFileChange.renamed_from, CommitFileChange.path)
        .join(Commit, col(Commit.sha) == col(CommitFileChange.commit_sha))
        .where(
            col(CommitFileChange.renamed_from).is_not(None),
            col(Commit.on_default_branch) == 1,
        )
        .order_by(col(Commit.authored_at))
    ).all()
    for old, new in rows:
        if old and new:
            renames[old] = new

    newest = session.exec(
        select(func.max(Commit.authored_at)).where(col(Commit.on_default_branch) == 1)
    ).one()
    reach_file: collections.Counter[str] = collections.Counter()
    reach_dir: collections.Counter[str] = collections.Counter()
    reach_project = 0
    if newest:
        cutoff = (_parse_date(newest) - dt.timedelta(days=WINDOW_DAYS)).isoformat()
        stmt = (
            select(Commit.sha, CommitFileChange.path)
            .join(
                CommitFileChange,
                col(CommitFileChange.commit_sha) == col(Commit.sha),
                isouter=True,
            )
            .where(
                col(Commit.on_default_branch) == 1,
                col(Commit.authored_at) >= cutoff,
                col(Commit.files_changed) <= large,
            )
        )
        per_commit: dict[str, set[str]] = collections.defaultdict(set)
        for sha, path in session.exec(stmt).all():
            bucket = per_commit[sha]
            if path:
                bucket.add(path if path in at_head else follow(renames, path))
        reach_project = len(per_commit)
        for paths in per_commit.values():
            reach_file.update(paths)
            folders = {d for p in paths for d in _ancestors(p)}
            reach_dir.update(folders)

    prs: dict[int, PullRequest] = {}
    by_sha: dict[str, dict[int, PullRequest]] = collections.defaultdict(dict)
    logins: set[str] = set()
    for pr in session.exec(select(PullRequest)).all():
        prs[pr.number] = pr
        shas = {pr.merge_commit_sha, pr.head_sha}
        for entry in _jl(pr.commit_titles):
            if isinstance(entry, dict) and entry.get("oid"):
                shas.add(entry["oid"])
        for sha in shas:
            if sha:
                by_sha[sha][pr.number] = pr
        if pr.author:
            logins.add(pr.author)
        for blob in (pr.comments, pr.review_summaries):
            logins.update(
                e["author"]
                for e in _jl(blob)
                if isinstance(e, dict) and e.get("author")
            )
        for thread in _jl(pr.review_threads):
            if isinstance(thread, dict):
                logins.update(
                    c["author"]
                    for c in thread.get("comments") or []
                    if isinstance(c, dict) and c.get("author")
                )
    prs_by_sha = {s: [m[n] for n in sorted(m)] for s, m in by_sha.items()}
    return Index(
        renames=renames,
        reach_file=reach_file,
        reach_dir=reach_dir,
        reach_project=reach_project,
        prs=prs,
        prs_by_sha=prs_by_sha,
        logins=logins,
        large_commit=large,
    )


def _parse_date(value: str) -> dt.datetime:
    """An ISO timestamp as an aware datetime (naive read as UTC)."""
    when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=dt.UTC)


@dataclass
class Ctx:
    """What stage 1 needs besides the session."""

    session: Session
    git: Repository
    tree: HeadTree
    index: Index
    stats: Stats
    logins: re.Pattern[str] | None
    has_pr_rows: bool

    def resolve(self, path: str) -> str | None:
        """The current path of a stored path, when a file exists there at ``HEAD``."""
        if path in self.tree.files:
            return path
        moved = follow(self.index.renames, path)
        return moved if moved in self.tree.files else None


def _folders_of(files: Sequence[str], tree: HeadTree) -> list[str]:
    """Distinct existing folders of ``files`` with two or more literal components."""
    out: list[str] = []
    for f in files:
        folder = _dirname(f)
        if folder and _literal_depth(folder) >= 2 and folder in tree.dirs:
            if folder not in out:
                out.append(folder)
    return out


def file_anchors(paths: Iterable[str], ctx: Ctx) -> list[str]:
    """Offered anchors for a set of files: at most 8 files by reach, then their folders."""
    found: list[str] = []
    for p in paths:
        if not isinstance(p, str):
            continue
        cur = ctx.resolve(p)
        if cur and cur not in found:
            found.append(cur)
    found.sort(key=lambda p: -ctx.index.reach(p))
    files = found[:MAX_FILES]
    return files + _folders_of(files, ctx.tree)


def thread_anchors(path: str, ctx: Ctx) -> list[str]:
    """Offered anchors of a thread: its file and folder, else the nearest folder."""
    cur = ctx.resolve(path)
    if cur:
        return [cur, *_folders_of([cur], ctx.tree)]
    base = follow(ctx.index.renames, path)
    for folder in _ancestors(base):
        if _literal_depth(folder) < 2:
            break
        if folder in ctx.tree.dirs:
            return [folder]
    return []


def _make(
    ctx: Ctx,
    kind: str,
    parts: list[Part],
    anchors: list[str],
    date: str,
    **extra: Any,
) -> Candidate:
    """Build a candidate and count it as found."""
    ctx.stats.found[kind] += 1
    best = max((ctx.index.reach(a) for a in anchors), default=0)
    strength = extra.pop("strength", STRENGTH[kind])
    return Candidate(
        kind=kind,
        parts=parts,
        anchors=anchors,
        strength=strength,
        date=date,
        prerank=strength * log2_reach(best),
        **extra,
    )


def thread_candidates(pr: PullRequest, ctx: Ctx) -> list[Candidate]:
    """``thread`` and ``reply`` candidates of one merged PR."""
    out: list[Candidate] = []
    for t in _jl(pr.review_threads):
        comments = t.get("comments") if isinstance(t, dict) else None
        if not comments or not isinstance(comments[0], dict):
            continue
        opener = comments[0]
        if opener.get("minimized"):
            ctx.stats.drop("thread", "minimized_opener")
            continue
        bot_opener = bool(opener.get("bot")) or is_bot_login(opener.get("author"))
        kind = "reply" if bot_opener else "thread"
        parts: list[Part] = []
        login = "-"
        for i, c in enumerate(comments):
            if not isinstance(c, dict):
                continue
            raw = c.get("body")
            author = c.get("author") or ""
            if i == 0 and bot_opener:
                text = clean_one(raw, ctx.logins, check_machine=False)
                if text:
                    parts.append(Part("bot", _clip(text, BOT_PART_MAX), False))
                continue
            if isinstance(raw, str) and _is_machine_text(raw):
                ctx.stats.drop(kind, "machine_text")
                continue
            text = clean_one(raw, ctx.logins, check_machine=False)
            if not text:
                continue
            by_author = bool(pr.author) and author.lower() == pr.author.lower()
            label = "author" if by_author else "reviewer"
            quotable = len(text) >= THREAD_MIN and (kind == "reply" or not by_author)
            if quotable and login == "-":
                login = author or "-"
            parts.append(Part(label, text, quotable))
        parts = fit_parts(parts, TEXT_MAX)
        if not any(p.quotable for p in parts):
            ctx.stats.drop(kind, "no_quotable_comment")
            continue
        path = t.get("path") or ""
        anchors = thread_anchors(path, ctx)
        if not anchors:
            ctx.stats.drop(kind, "no_anchor")
            continue
        anchor = t.get("anchor") if isinstance(t.get("anchor"), dict) else None
        out.append(
            _make(
                ctx,
                kind,
                parts,
                anchors,
                pr.merged_at or "",
                strength=3
                if kind == "thread" and (t.get("outdated") or t.get("resolved"))
                else 2,
                pr=pr.number,
                unit=f"pr:{pr.number}",
                link={"pr": pr.number, "url": pr.html_url},
                fingerprints=[
                    f"thread:{pr.number}:{path}:{t.get('original_line') or '-'}"
                    f":{opener.get('created_at')}"
                ],
                login=login,
                thread_path=ctx.resolve(path),
                anchor_lines=list(anchor["lines"])
                if anchor and anchor.get("lines")
                else None,
            )
        )
    return out


def comment_candidates(
    pr: PullRequest, anchors: list[str], ctx: Ctx
) -> list[Candidate]:
    """``comment`` candidates: conversation comments and review summaries."""
    out: list[Candidate] = []
    entries = [("comment", e, "created_at") for e in _jl(pr.comments)] + [
        ("review", e, "submitted_at") for e in _jl(pr.review_summaries)
    ]
    for tag, entry, stamp in entries:
        if not isinstance(entry, dict):
            continue
        author = entry.get("author") or ""
        if is_bot_login(author) or (pr.author and author.lower() == pr.author.lower()):
            continue
        raw = entry.get("body")
        if isinstance(raw, str) and _is_machine_text(raw):
            ctx.stats.drop("comment", "machine_text")
            continue
        text = clean_one(raw, ctx.logins, check_machine=False)
        if len(text) < COMMENT_MIN:
            ctx.stats.drop("comment", "too_short")
            continue
        if not anchors:
            ctx.stats.drop("comment", "no_anchor")
            continue
        out.append(
            _make(
                ctx,
                "comment",
                [Part("reviewer", _clip(text, TEXT_MAX), True)],
                anchors,
                pr.merged_at or "",
                pr=pr.number,
                unit=f"pr:{pr.number}",
                link={"pr": pr.number, "url": pr.html_url},
                fingerprints=[f"{tag}:{pr.number}:{entry.get(stamp)}"],
                login=author or "-",
            )
        )
    return out


def pr_candidate(pr: PullRequest, anchors: list[str], ctx: Ctx) -> Candidate | None:
    """The ``pr`` candidate of one merged PR: its rule-word pieces, at most 800 characters."""
    raw = pr.body or ""
    text = scrub(cut_coderabbit(raw), ctx.logins)
    kept = []
    for piece in split_pieces(text):
        one = _clean_thread_comment(piece)
        if one and RULE_WORDS.search(one):
            kept.append(one)
    parts: list[Part] = []
    used = 0
    for one in kept:
        room = PR_MAX - used
        if room <= 0:
            break
        one = _clip(one, room)
        parts.append(Part("text", one, True))
        used += len(one)
    if used < PR_MIN:
        ctx.stats.drop("pr", "no_rule_word" if not kept else "too_short")
        return None
    if not anchors:
        ctx.stats.drop("pr", "no_anchor")
        return None
    fps = [f"pr:{pr.number}"]
    if pr.merge_commit_sha:
        fps.append(f"commit:{pr.merge_commit_sha}")
    return _make(
        ctx,
        "pr",
        parts,
        anchors,
        pr.merged_at or "",
        pr=pr.number,
        unit=f"pr:{pr.number}",
        link={"pr": pr.number, "url": pr.html_url, "sha": pr.merge_commit_sha},
        fingerprints=fps,
        login=pr.author or "-",
    )


def _commit_paths(session: Session, sha: str) -> list[str]:
    """The paths a commit changed (merge commits have none)."""
    return list(
        session.exec(
            select(CommitFileChange.path).where(col(CommitFileChange.commit_sha) == sha)
        ).all()
    )


_REVERT_SUBJECT_RE = re.compile(r'^Revert "')
_REVERT_BODY_RE = re.compile(r"This reverts commit [0-9a-f]{7,40}", re.IGNORECASE)
_FIX_RE = re.compile(r"^(fix|hotfix|bugfix)\b", re.IGNORECASE)
_PR_REF_RE = re.compile(r"\(#(\d+)\)|Merge pull request #(\d+)")


def commit_candidates(
    commits: Sequence[Commit], pr_merge_shas: set[str], ctx: Ctx
) -> list[Candidate]:
    """``revert`` and ``fix`` candidates from default-branch commits."""
    out: list[Candidate] = []
    for c in commits:
        name = (c.author_name or "").lower()
        if "[bot]" in name or name in BOT_LOGINS:
            ctx.stats.bot_commits += 1
            continue
        is_revert = bool(
            _REVERT_SUBJECT_RE.match(c.subject or "")
            or _REVERT_BODY_RE.search(c.body or "")
        )
        is_fix = not is_revert and bool(_FIX_RE.match(c.subject or ""))
        if not (is_revert or is_fix):
            continue
        kind = "revert" if is_revert else "fix"
        linked = ctx.index.linked(c.sha)
        if any(is_bot_login(p.author) for p in linked):
            ctx.stats.drop(kind, "bot_pr")
            continue
        if ctx.has_pr_rows:
            named = {
                int(g)
                for m in _PR_REF_RE.finditer(c.subject or "")
                for g in m.groups()
                if g
            }
            if any(n not in ctx.index.prs for n in named):
                ctx.stats.drop(kind, "unstored_pr")
                continue
        parents = _jl(c.parent_shas)
        if is_fix:
            if len(parents) > 1:
                ctx.stats.drop(kind, "merge_commit")
                continue
            if c.files_changed > FIX_MAX_FILES:
                ctx.stats.drop(kind, "too_many_files")
                continue
            if c.sha in pr_merge_shas:
                ctx.stats.drop(kind, "squash_of_pr_candidate")
                continue
            # No machine-text check: a squash commit repeats the PR template,
            # which often starts with "<!--". Bot authors are skipped above.
            raw = cut_coderabbit(c.body or "")
            body = clean_one(raw, ctx.logins, check_machine=False)
            if len(body) < FIX_BODY_MIN:
                ctx.stats.drop(kind, "body_short")
                continue
            text = clean_one(f"{c.subject}\n{raw}", ctx.logins, check_machine=False)
        else:
            raw = cut_coderabbit(c.body or "")
            text = _revert_text(raw, ctx)
            if len(text) < THREAD_MIN:
                for pr in linked:
                    text = _revert_text(cut_coderabbit(pr.body or ""), ctx)
                    if len(text) >= THREAD_MIN:
                        break
            if len(text) < THREAD_MIN:
                ctx.stats.drop(kind, "no_reason")
                continue
        anchors = file_anchors(_commit_paths(ctx.session, c.sha), ctx)
        if not anchors:
            ctx.stats.drop(kind, "no_anchor")
            continue
        fps = [f"commit:{c.sha}"]
        fps += [f"pr:{p.number}" for p in linked if p.merge_commit_sha == c.sha]
        first = linked[0].number if linked else None
        out.append(
            _make(
                ctx,
                kind,
                [Part("text", _clip(text, TEXT_MAX), True)],
                anchors,
                c.authored_at,
                pr=first,
                unit=f"pr:{first}" if first else f"commit:{c.sha}",
                link={"sha": c.sha},
                fingerprints=fps,
                login=c.author_name or "-",
            )
        )
    return out


def _revert_text(raw: str, ctx: Ctx) -> str:
    """The reason text of a revert: scrubbed, boilerplate phrases removed, one line."""
    text = scrub(raw, ctx.logins)
    return _clean_thread_comment(strip_revert_boilerplate(text))


def doc_paths(session: Session, tree: HeadTree) -> list[str]:
    """The rule documents to read: contributing guide, newest ADRs, up to six guides."""
    stamps: dict[str, str] = {}
    for path, stamp in session.exec(
        select(CommitFileChange.path, func.max(Commit.authored_at))
        .join(Commit, col(Commit.sha) == col(CommitFileChange.commit_sha))
        .where(col(Commit.on_default_branch) == 1)
        .group_by(col(CommitFileChange.path))
    ).all():
        stamps[path] = stamp or ""

    def is_md(p: str) -> bool:
        return p.lower().endswith((".md", ".markdown"))

    def newest(paths: Iterable[str]) -> list[str]:
        return sorted(paths, key=lambda p: (stamps.get(p, ""), p), reverse=True)

    chosen = [p for p in ("CONTRIBUTING.md", "docs/CONTRIBUTING.md") if p in tree.files]
    adr = [p for p in tree.files if p.startswith(DOC_ADR_DIRS) and is_md(p)]
    chosen += newest(adr)[:DOC_ADR_NEWEST]
    guides = [
        p
        for p in tree.files
        if p.startswith("docs/")
        and is_md(p)
        and p not in chosen
        and any(w in p.rsplit("/", 1)[-1].lower() for w in DOC_GUIDE_WORDS)
    ]
    chosen += newest(guides)[:DOC_GUIDE_MAX]
    return list(dict.fromkeys(chosen))


def doc_candidates(ctx: Ctx, paths: Iterable[str]) -> list[Candidate]:
    """``doc`` candidates: sections with a rule word, read through ``read_blob``."""
    out: list[Candidate] = []
    for path in paths:
        text = read_blob(ctx.git, path, DOC_READ_BYTES)
        if text is None:
            ctx.stats.drop("doc", "unreadable")
            continue
        text = scrub(text, ctx.logins)
        for section in split_sections(text):
            one = _clean_thread_comment(section)
            if not one or not RULE_WORDS.search(one):
                continue
            one = _clip(one, DOC_SECTION_MAX)
            digest = hashlib.sha256(one.encode()).hexdigest()[:16]
            out.append(
                _make(
                    ctx,
                    "doc",
                    [Part("text", one, True)],
                    [PROJECT],
                    "",
                    unit=f"doc:{path}",
                    link={"path": path},
                    fingerprints=[f"doc:{path}:{digest}"],
                    doc_path=path,
                )
            )
    return out


def collect_candidates(
    session: Session, git: Repository, tree: HeadTree, index: Index | None = None
) -> tuple[list[Candidate], Stats, Index]:
    """Stage 1: every candidate of the project, ranked within its kind (stage 2 rank).

    Parameters
    ----------
    session : Session
        A session on the project's database (a copy in the trial).
    git : Repository
        The project's repository; only git objects at ``HEAD`` are read.
    tree : HeadTree
        The files at ``HEAD``.
    index : Index, optional
        A prebuilt index; built from the session when omitted.

    Returns
    -------
    tuple
        The candidates, the stage 1 counts and the index.
    """
    index = index or build_index(session, tree)
    stats = Stats()
    ctx = Ctx(
        session=session,
        git=git,
        tree=tree,
        index=index,
        stats=stats,
        logins=logins_regex(index.logins),
        has_pr_rows=bool(index.prs),
    )
    out: list[Candidate] = []
    pr_cands: list[Candidate] = []
    for pr in sorted(index.prs.values(), key=lambda p: p.number):
        if not pr.merged_at:
            continue
        if is_bot_login(pr.author):
            stats.bot_prs += 1
            continue
        out.extend(thread_candidates(pr, ctx))
        anchors = file_anchors(_jl(pr.files), ctx)
        out.extend(comment_candidates(pr, anchors, ctx))
        cand = pr_candidate(pr, anchors, ctx)
        if cand is not None:
            pr_cands.append(cand)
    out.extend(pr_cands)
    merge_shas = {c.link["sha"] for c in pr_cands if c.link.get("sha")}
    commits = session.exec(
        select(Commit)
        .where(col(Commit.on_default_branch) == 1)
        .order_by(col(Commit.authored_at).desc())
    ).all()
    out.extend(commit_candidates(commits, merge_shas, ctx))
    out.extend(doc_candidates(ctx, doc_paths(session, tree)))
    rank_candidates(out)
    return out, stats, index


def rank_candidates(cands: list[Candidate]) -> None:
    """Sort in place: pre-rank high to low, newest first on a tie."""
    cands.sort(key=lambda c: c.date, reverse=True)
    cands.sort(key=lambda c: -c.prerank)


# ---------------------------------------------------------------------------
# stage 2: sets and budget
# ---------------------------------------------------------------------------

_SIZE_TAG = "repo_data_" + "0" * 16


def new_tag() -> str:
    """A fence tag: ``repo_data_`` and sixteen random hexadecimal characters."""
    return "repo_data_" + secrets.token_hex(8)


def render(c: Candidate, tag: str) -> str:
    """One candidate as a block of the extract message (data unfenced for ``tag``)."""
    head = f"### {c.id} | {SOURCE_WORDS[c.kind]}"
    if c.kind == "doc" and c.doc_path:
        head += f" | {_unfence(c.doc_path, tag)}"
    lines = [head, "anchors:"]
    lines += [f"- {_unfence(a, tag)}" for a in c.anchors]
    for p in c.parts:
        label = p.label if p.quotable else f"{p.label} (context)"
        lines.append(f"{label}: {_unfence(p.text, tag)}")
    return "\n".join(lines)


def rendered_size(c: Candidate) -> int:
    """Bytes of a rendered candidate (label, parts and anchors), with a typical id."""
    saved, c.id = c.id, "c0000"
    try:
        return len(render(c, _SIZE_TAG).encode()) + 2
    finally:
        c.id = saved


def split_sets(cands: Sequence[Candidate]) -> dict[str, list[Candidate]]:
    """Split ranked candidates into sets a and b (plan 6.1).

    Within each kind, odd ranks go to ``a`` and even ranks to ``b``; every
    candidate of one pull request lands in the set of the first one placed.
    """
    sets: dict[str, list[Candidate]] = {"a": [], "b": []}
    placed: dict[int, str] = {}
    for kind in KIND_ORDER:
        flip = 0
        for c in (x for x in cands if x.kind == kind):
            if c.pr is not None and c.pr in placed:
                which = placed[c.pr]
            else:
                which = "a" if flip % 2 == 0 else "b"
                flip += 1
                if c.pr is not None:
                    placed[c.pr] = which
            sets[which].append(c)
    return sets


def fit_budget(cands: Sequence[Candidate]) -> list[Candidate]:
    """Fill the 96 KB budget in rank order, source by source (plan 5.4).

    What one source group leaves goes to the next. Documents take turns, one
    section each. Candidates get their ids (``c1``, ``c2``, ...) in the order
    they are kept.
    """
    chosen: list[Candidate] = []
    carry = 0
    for kinds, share in zip(GROUPS, GROUP_SHARE_KB, strict=True):
        pool = sorted((c for c in cands if c.kind in kinds), key=lambda c: -c.prerank)
        if kinds == ("doc",):
            pool = _round_robin(pool)
        room = share * KB + carry
        for c in pool:
            size = rendered_size(c)
            if size <= room:
                chosen.append(c)
                room -= size
        carry = room
    for i, c in enumerate(chosen, start=1):
        c.id = f"c{i}"
    return chosen


def _round_robin(pool: list[Candidate]) -> list[Candidate]:
    """Interleave documents: the best section of each file, then the next."""
    queues: dict[str, list[Candidate]] = {}
    for c in pool:
        queues.setdefault(c.doc_path or "", []).append(c)
    out: list[Candidate] = []
    while queues:
        for key in list(queues):
            out.append(queues[key].pop(0))
            if not queues[key]:
                del queues[key]
    return out


def extract_message(cands: Sequence[Candidate], tag: str) -> str:
    """The user message of stage 3: one instruction line, then the fenced sources."""
    data = "\n\n".join(render(c, tag) for c in cands) or "(no data)"
    return (
        f"Extract the rules that the sources in the {tag} block state.\n\n"
        f"<{tag}>\n{data}\n</{tag}>\n"
    )


# ---------------------------------------------------------------------------
# stage 4: verify and score
# ---------------------------------------------------------------------------


def parse_json_answer(text: str) -> tuple[Any, bool]:
    """Parse a model answer as JSON; a ```json fence is accepted and reported.

    Returns
    -------
    tuple
        The parsed value and whether the answer was fenced.

    Raises
    ------
    SuggestInvalid
        When the text is not JSON.
    """
    body = text.strip()
    fenced = False
    m = re.fullmatch(r"```(?:json)?[ \t]*\n(.*?)\n?```", body, re.DOTALL)
    if m:
        body, fenced = m.group(1), True
    try:
        return json.loads(body), fenced
    except json.JSONDecodeError as exc:
        raise SuggestInvalid("the answer is not JSON") from exc


def verify_rules(
    answer: Any,
    cands: Sequence[Candidate],
    tree: HeadTree,
    index: Index,
    tag: str,
) -> tuple[list[Rule], collections.Counter[str]]:
    """Stage 4: drop every item that fails a check of plan 5.6, then score the rest.

    Parameters
    ----------
    answer : Any
        The parsed extract answer.
    cands : Sequence of Candidate
        The candidates that were sent (with ids).
    tree : HeadTree
        The files at ``HEAD``.
    index : Index
        Reach counts.
    tag : str
        The fence tag of the call (the quote is checked against the text the
        model saw).

    Returns
    -------
    tuple
        The scored rules in score order (ids ``r1`` ...), at most 20, and the
        count of each drop reason.

    Raises
    ------
    SuggestInvalid
        When the answer is not ``{"rules": [...]}`` or holds more than 20 rules.
    """
    if not isinstance(answer, dict) or not isinstance(answer.get("rules"), list):
        raise SuggestInvalid("the answer has no rules list")
    items = answer["rules"]
    if len(items) > EXTRACT_RULES_MAX:
        raise SuggestInvalid("the answer has more than 20 rules")
    by_id = {c.id: c for c in cands}
    drops: collections.Counter[str] = collections.Counter()
    rules: list[Rule] = []
    for item in items:
        rule, reason = _check_item(item, by_id, tree, tag)
        if rule is None:
            drops[reason] += 1
            continue
        group = [by_id[i] for i in rule.from_ids]
        rule.strength = max(c.strength for c in group)
        n = len({c.unit for c in group})
        rule.recurrence = min(RECURRENCE_CAP, 1 + 0.5 * (n - 1))
        rule.reach = index.reach(rule.anchor)
        if rule.reach == 0:
            drops["reach_0"] += 1
            continue
        rule.score = rule.strength * rule.recurrence * log2_reach(rule.reach)
        src = by_id[rule.quote_from]
        rule.source_kind, rule.link, rule.login = src.kind, src.link, src.login
        rules.append(rule)
    rules.sort(key=lambda r: -r.score)
    rules = rules[:JUDGE_RULES_MAX]
    for i, r in enumerate(rules, start=1):
        r.id = f"r{i}"
    return rules, drops


def _check_item(
    item: Any, by_id: dict[str, Candidate], tree: HeadTree, tag: str
) -> tuple[Rule | None, str]:
    """One item of the extract answer: a :class:`Rule`, or ``None`` and the reason."""
    if not isinstance(item, dict):
        return None, "shape"
    src, kind, anchor = item.get("from"), item.get("kind"), item.get("anchor")
    body, quote, qfrom = item.get("body"), item.get("quote"), item.get("quote_from")
    if not (
        isinstance(src, list)
        and src
        and all(isinstance(i, str) for i in src)
        and all(isinstance(x, str) for x in (kind, anchor, body, quote, qfrom))
    ):
        return None, "shape"
    if (
        len(set(src)) != len(src)
        or any(i not in by_id for i in src)
        or qfrom not in src
    ):
        return None, "ids"
    if kind not in SUGGESTION_KINDS:
        return None, "kind"
    group = [by_id[i] for i in src]
    if anchor not in {a for c in group for a in c.anchors}:
        if anchor == PROJECT or not any(c.kind == "doc" for c in group):
            return None, "anchor_not_offered"
    if anchor != PROJECT and (_denied(anchor) or not tree.exists(anchor)):
        return None, "anchor_missing"
    try:
        clean = _clean_body(body)
        refuse_secret_text(clean)
    except WhyGraphError:
        return None, "body"
    if (
        len(clean) > BODY_MAX
        or any(bad in clean for bad in ("://", "www.", "]("))
        or any(unicodedata.category(ch) in ("Cf", "Co", "Cs") for ch in clean)
    ):
        return None, "body"
    needle = _normalise(quote)
    if not QUOTE_MIN <= len(needle) <= QUOTE_MAX:
        return None, "quote_length"
    if not any(
        p.quotable and needle in _normalise(_unfence(p.text, tag))
        for p in by_id[qfrom].parts
    ):
        return None, "quote_not_found"
    return (
        Rule(
            from_ids=list(src),
            kind=kind,
            anchor=anchor,
            body=clean,
            quote=quote,
            quote_from=qfrom,
        ),
        "",
    )


# ---------------------------------------------------------------------------
# stage 5: judge
# ---------------------------------------------------------------------------

_ROOT_INSTRUCTIONS = ("CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md")
_DENIED_INSTRUCTIONS = (".github/copilot-instructions.md",)


def instruction_paths(tree: HeadTree, anchors: Iterable[str] = ()) -> list[str]:
    """Always-on instruction files at ``HEAD``, in the judge's order (plan 5.5).

    Files on the anchors' paths (deepest first), then the root files, then the
    rule files. ``.github/copilot-instructions.md`` is not listed: ``read_blob``
    refuses it (P17).
    """
    out: list[str] = []
    folders: list[str] = []
    for a in anchors:
        if a == PROJECT:
            continue
        base = a if a in tree.dirs else _dirname(a)
        for f in [base, *_ancestors(base)] if base else []:
            if f not in folders:
                folders.append(f)
    folders.sort(key=lambda f: -f.count("/"))
    for f in folders:
        out += [p for p in (f"{f}/CLAUDE.md", f"{f}/AGENTS.md") if p in tree.files]
    out += [p for p in _ROOT_INSTRUCTIONS if p in tree.files]
    rules = sorted(
        p
        for p in tree.files
        if (p.startswith(".claude/rules/") and p.endswith(".md"))
        or p.startswith(".cursor/rules/")
    )
    out += rules
    return list(dict.fromkeys(out))


def read_instructions(
    git: Repository, tree: HeadTree, anchors: Iterable[str] = ()
) -> tuple[list[tuple[str, str]], bool]:
    """Read the instruction files, 80 KB in all; the flag says that something was cut."""
    files: list[tuple[str, str]] = []
    seen: set[str] = set()
    left = INSTRUCTIONS_MAX
    cut = False
    for path in instruction_paths(tree, anchors):
        if left <= 0:
            cut = True
            break
        size = tree.files.get(path)
        text = read_blob(git, path, left)
        if text is None:
            continue
        if size is not None and size > left:
            cut = True
        if text in seen:
            continue
        seen.add(text)
        files.append((path, text))
        left -= len(text.encode())
    return files, cut


def _indent(text: str) -> str:
    """Indent data lines so that a heading inside them cannot pass for ours."""
    return "\n".join("  " + line for line in text.split("\n"))


def make_excerpt(
    rule: Rule,
    by_id: dict[str, Candidate],
    git: Repository,
    tree: HeadTree,
    index: Index,
) -> tuple[str, str] | None:
    """The 2 KB excerpt of plan 5.5 as ``(path, text)``, or ``None`` for "no excerpt"."""
    if rule.anchor == PROJECT:
        return None
    group = [by_id[i] for i in rule.from_ids]
    path = None
    if rule.anchor in tree.files:
        path = rule.anchor
    elif rule.anchor in tree.dirs:
        files = [
            a
            for c in group
            for a in c.anchors
            if a in tree.files and a.startswith(rule.anchor + "/")
        ]
        if files:
            path = max(files, key=index.reach)
    if path is None:
        return None
    text = read_blob(git, path, EXCERPT_READ_BYTES)
    if not text:
        return None
    lines = text.split("\n")
    start = 0
    if path == rule.anchor:
        for c in group:
            if c.thread_path == path and c.anchor_lines:
                found = anchor_positions(c.anchor_lines, lines)
                if len(found) == 1:
                    start = max(0, found[0] - 1 - 12)
                    break
    chunk = "\n".join(lines[start:]).encode()[:EXCERPT_BYTES].decode(errors="ignore")
    return (path, chunk) if chunk.strip() else None


def existing_notes(session: Session, anchor: str) -> list[str]:
    """Bodies of the confirmed notes on an anchor: 5 at most, 300 characters each."""
    stmt = select(ProjectNote).where(col(ProjectNote.status) == "confirmed")
    if anchor == PROJECT:
        stmt = stmt.where(col(ProjectNote.anchor_kind) == "project")
    else:
        stmt = stmt.where(
            col(ProjectNote.anchor_kind) == "path",
            col(ProjectNote.anchor_path) == anchor,
        )
    rows = session.exec(
        stmt.order_by(col(ProjectNote.id)).limit(NOTES_PER_ANCHOR)
    ).all()
    return [_clip(" ".join(n.body.split()), NOTE_CHARS) for n in rows]


def judge_message(
    files: Sequence[tuple[str, str]],
    cut: bool,
    rules: Sequence[Rule],
    notes: dict[str, list[str]],
    tag: str,
) -> str:
    """The user message of stage 5: instruction files, then the numbered rules."""
    out = ["## Instruction files"]
    if not files:
        out.append("(none)")
    for path, text in files:
        out += [f"### {_unfence(path, tag)}", _indent(_unfence(text, tag))]
    if cut:
        out.append(
            "(Some instruction files were cut: they are too long to show in full.)"
        )
    out += ["", "## Rules"]
    for r in rules:
        out += [
            f"### {r.id}",
            f"rule: {_unfence(r.body, tag)}",
            f"anchor: {_unfence(r.anchor, tag)}",
        ]
        mine = notes.get(r.anchor) or []
        if mine:
            out.append("existing notes:")
            out += [f"- {_unfence(n, tag)}" for n in mine]
        else:
            out.append("existing notes: none")
        if r.excerpt:
            out.append(f"excerpt ({_unfence(r.excerpt_path or '', tag)}):")
            out.append(_indent(_unfence(r.excerpt, tag)))
        else:
            out.append("no excerpt")
    data = "\n".join(out)
    return f"Check the rules in the {tag} block.\n\n<{tag}>\n{data}\n</{tag}>\n"


def build_judge_input(
    rules: list[Rule],
    cands: Sequence[Candidate],
    session: Session,
    git: Repository,
    tree: HeadTree,
    index: Index,
    tag: str,
) -> tuple[str, bool, int]:
    """Collect everything stage 5 sends; returns the message, ``instructions_cut`` and the file count.

    Fills each rule's excerpt fields, and cuts excerpts from the lowest score
    up while the message is over 120 KB.
    """
    by_id = {c.id: c for c in cands}
    files, cut = read_instructions(git, tree, [r.anchor for r in rules])
    notes = {r.anchor: existing_notes(session, r.anchor) for r in rules}
    for r in rules:
        got = make_excerpt(r, by_id, git, tree, index)
        r.excerpt_path, r.excerpt = got if got else (None, None)
    message = judge_message(files, cut, rules, notes, tag)
    for r in reversed(rules):
        if len(message.encode()) <= JUDGE_TOTAL_MAX:
            break
        r.excerpt_path = r.excerpt = None
        message = judge_message(files, cut, rules, notes, tag)
    for r in rules:
        r.had_excerpt = bool(r.excerpt)
    return message, cut, len(files)


def apply_verdicts(rules: list[Rule], answer: Any) -> int:
    """Set ``stated``, ``contradicted`` and ``passed`` from the judge's answer.

    A rule with no valid verdict is dropped (not passed). Without an excerpt,
    ``file`` and ``contradicted`` are ignored.

    Returns
    -------
    int
        How many rules had no valid verdict.

    Raises
    ------
    SuggestInvalid
        When the answer is not ``{"verdicts": [...]}``.
    """
    if not isinstance(answer, dict) or not isinstance(answer.get("verdicts"), list):
        raise SuggestInvalid("the answer has no verdicts list")
    got: dict[str, dict[str, Any]] = {}
    for v in answer["verdicts"]:
        if isinstance(v, dict) and isinstance(v.get("id"), str):
            got.setdefault(v["id"], v)
    missing = 0
    for r in rules:
        v = got.get(r.id)
        if (
            v is None
            or v.get("stated") not in STATED
            or not isinstance(v.get("contradicted"), bool)
        ):
            r.passed, missing = False, missing + 1
            continue
        stated, contradicted = v["stated"], v["contradicted"]
        if not r.had_excerpt:
            contradicted = False
            if stated == "file":
                stated = "no"
        r.stated, r.contradicted = stated, contradicted
        r.passed = stated == "no" and not contradicted
    return missing


# ---------------------------------------------------------------------------
# stage 6: cap
# ---------------------------------------------------------------------------


def cap_rules(rules: Sequence[Rule], tree: HeadTree) -> list[Rule]:
    """Stage 6: the passed rules in score order, at most 10, 2 per folder, 2 wide.

    Sets ``proposed`` on the chosen rules and returns them.
    """
    chosen: list[Rule] = []
    per_folder: collections.Counter[str] = collections.Counter()
    wide = 0
    for r in sorted((x for x in rules if x.passed), key=lambda x: -x.score):
        folder = (
            ""
            if r.anchor == PROJECT
            else (r.anchor if r.anchor in tree.dirs else _dirname(r.anchor))
        )
        if per_folder[folder] >= PER_FOLDER_MAX:
            continue
        if is_wide(r.anchor):
            if wide >= WIDE_MAX:
                continue
            wide += 1
        per_folder[folder] += 1
        r.proposed = True
        chosen.append(r)
        if len(chosen) == PROPOSE_MAX:
            break
    return chosen


# ---------------------------------------------------------------------------
# the model call
# ---------------------------------------------------------------------------


def claude_argv(model: str, system_prompt: str) -> list[str]:
    """The isolated ``claude -p`` command of plan 6.1 (no shell; the message is on stdin)."""
    return [
        "env",
        "-u",
        "ANTHROPIC_API_KEY",
        "SSL_CERT_FILE=",
        "claude",
        "-p",
        "--model",
        model,
        "--safe-mode",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--system-prompt",
        system_prompt,
        "--output-format",
        "json",
        "--no-session-persistence",
    ]


def parse_claude_output(stdout: str) -> dict[str, Any]:
    """The result object of ``claude -p --output-format json`` (a dict, or the last result in a list)."""
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return {}
    if isinstance(parsed, list):
        parsed = next(
            (
                x
                for x in reversed(parsed)
                if isinstance(x, dict) and x.get("type") == "result"
            ),
            {},
        )
    return parsed if isinstance(parsed, dict) else {}


def safe_name(text: str) -> str:
    """A model id as a file name part."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", text)


def ledger_path(out: Path) -> Path:
    """The ledger of real calls."""
    return out / "ledger.jsonl"


def _ledger_add(out: Path, entry: dict[str, Any]) -> None:
    """Append one line to the ledger."""
    with ledger_path(out).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def ledger_count(out: Path) -> int:
    """How many real calls were made.

    Every call writes a ``start`` line first, so a killed run still counts. A
    call whose ``end`` line says it never reached the model is taken off.
    """
    path = ledger_path(out)
    if not path.exists():
        return 0
    lines = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    starts = sum(x["event"] == "start" for x in lines)
    unsent = sum(x["event"] == "end" and not x["reached_model"] for x in lines)
    return starts - unsent


def child_env() -> dict[str, str]:
    """The environment of the model call: no API key, nothing of a parent session."""
    keep = {"CLAUDE_CONFIG_DIR"}
    return {
        k: v
        for k, v in os.environ.items()
        if k in keep or not k.startswith(("ANTHROPIC_", "CLAUDE"))
    }


def call_claude(
    out: Path, set_: str, model: str, stage: str, system_prompt: str, message: str
) -> str:
    """One real call: ledger check, run, save the raw output, ledger line.

    Returns
    -------
    str
        The model's answer text.

    Raises
    ------
    TrialError
        When the ledger is full, or the call failed (the raw output is saved).
    """
    if ledger_count(out) >= LEDGER_MAX:
        raise TrialError(f"the ledger already holds {LEDGER_MAX} calls: stop")
    stem = out / "calls" / f"{set_}-{safe_name(model)}-{stage}"
    stem.parent.mkdir(parents=True, exist_ok=True)
    stem.with_suffix(".system.txt").write_text(system_prompt, encoding="utf-8")
    start = {
        "event": "start",
        "time": dt.datetime.now(dt.UTC).isoformat(),
        "set": set_,
        "model": model,
        "stage": stage,
    }
    _ledger_add(out, start)
    with tempfile.TemporaryDirectory() as workdir:
        try:
            proc = subprocess.run(
                claude_argv(model, system_prompt),
                input=message,
                cwd=workdir,
                env=child_env(),
                capture_output=True,
                text=True,
                timeout=CALL_TIMEOUT_S,
                check=False,
            )
            stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired:
            stdout, stderr, code = "", "timeout", -1
    stem.with_suffix(".raw.json").write_text(stdout, encoding="utf-8")
    stem.with_suffix(".err.txt").write_text(stderr, encoding="utf-8")
    data = parse_claude_output(stdout)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens_in = sum(
        int(usage.get(k) or 0)
        for k in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    )
    result = data.get("result")
    ok = (
        code == 0
        and not data.get("is_error")
        and isinstance(result, str)
        and bool(result.strip())
    )
    entry = {
        **start,
        "event": "end",
        "time": dt.datetime.now(dt.UTC).isoformat(),
        "reached_model": tokens_in > 0 or code == -1,
        "models_used": sorted(data.get("modelUsage") or {}),
        "turns": data.get("num_turns"),
        "tokens_in": tokens_in,
        "tokens_out": int(usage.get("output_tokens") or 0),
        "stop_reason": data.get("stop_reason")
        or data.get("subtype")
        or ("timeout" if code == -1 else None),
        "ok": ok,
    }
    _ledger_add(out, entry)
    if not ok:
        raise TrialError(
            f"the {stage} call failed (see {stem.name}.err.txt); it is in the ledger"
        )
    stem.with_suffix(".answer.txt").write_text(result, encoding="utf-8")
    return result


def stage_files(out: Path, set_: str, model: str, stage: str) -> tuple[Path, Path]:
    """The saved user message and the saved answer of a stage."""
    stem = out / "calls" / f"{set_}-{safe_name(model)}-{stage}"
    return stem.with_suffix(".message.txt"), stem.with_suffix(".answer.txt")


# ---------------------------------------------------------------------------
# repository check and database copy
# ---------------------------------------------------------------------------

_REMOTE_RE = re.compile(
    r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.IGNORECASE
)


def remote_name(git: Repository) -> str | None:
    """``owner/name`` of the repository's GitHub remote, lower case, or ``None``."""
    url = git.origin_url
    m = _REMOTE_RE.search(url.strip()) if url else None
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def require_approved(git: Repository) -> str:
    """Refuse a repository that is not the approved one; return its ``owner/name``."""
    if not TRIAL_REPO_FILE.exists():
        raise TrialError("the approved repository file is missing")
    approved = TRIAL_REPO_FILE.read_text().strip().lower()
    name = remote_name(git)
    if not approved or name != approved:
        raise TrialError("the GitHub remote of --repo is not the approved repository")
    return name


def _sqlite_copy(src: Path, dst: Path) -> None:
    """Copy a SQLite DB consistently (the backup API; WAL content included)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        source.execute("select 1 from sqlite_master").fetchone()
    except sqlite3.OperationalError:
        source = sqlite3.connect(src)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()


def open_session(db: Path) -> Session:
    """A session on a database file."""
    return Session(create_engine(f"sqlite:///{db}"))


# ---------------------------------------------------------------------------
# commands: collect
# ---------------------------------------------------------------------------


def cmd_collect(args: argparse.Namespace) -> int:
    """Stages 1 and 2: write the two candidate sets and print counts only."""
    out = Path(args.out)
    if ledger_count(out):
        raise TrialError("the ledger holds calls: do not collect again over their sets")
    repo = Path(args.repo).expanduser().resolve()
    git = Repository(repo)
    name = require_approved(git)
    for old in (out / "calls").glob("*.txt"):
        old.unlink()  # messages of an earlier set that was never sent
    db_copy = out / "whygraph.copy.db"
    _sqlite_copy(Path(args.db).expanduser(), db_copy)
    tree = build_head_tree(git)
    with open_session(db_copy) as session:
        cands, stats, _ = collect_candidates(session, git, tree)
    sets = split_sets(cands)
    kept = {k: fit_budget(v) for k, v in sets.items()}
    out.mkdir(parents=True, exist_ok=True)
    for key, items in kept.items():
        (out / f"candidates-{key}.json").write_text(
            json.dumps([c.to_dict() for c in items], indent=1), encoding="utf-8"
        )
    meta = {
        "repo_root": str(repo),
        "remote": name,
        "head": git.head_commit(),
        "db_copy": str(db_copy),
        "created": dt.datetime.now(dt.UTC).isoformat(),
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")

    print(f"{'kind':8} {'found':>6} {'set a':>6} {'set b':>6}")
    for kind in KIND_ORDER:
        n_a = sum(1 for c in kept["a"] if c.kind == kind)
        n_b = sum(1 for c in kept["b"] if c.kind == kind)
        print(f"{kind:8} {stats.found[kind]:>6} {n_a:>6} {n_b:>6}")
    print(f"bot PRs skipped: {stats.bot_prs}")
    print(f"bot commits skipped: {stats.bot_commits}")
    tag = _SIZE_TAG
    for key, items in kept.items():
        size = len(extract_message(items, tag).encode())
        print(f"set {key}: {len(items)} candidates, {size} bytes rendered")
    print("instruction files:")
    shown = 0
    for path in instruction_paths(tree):
        label = path if path in _ROOT_INSTRUCTIONS else f"rule file {shown + 1}"
        shown += path not in _ROOT_INSTRUCTIONS
        print(f"  {label}: {tree.files.get(path)} bytes")
    for path in _DENIED_INSTRUCTIONS:
        if path in tree.files:
            print(f"  {path}: {tree.files[path]} bytes (not readable, P17)")
    print("candidates dropped by a filter:")
    for key, n in sorted(stats.dropped.items()):
        print(f"  {key}: {n}")
    return 0


# ---------------------------------------------------------------------------
# commands: run
# ---------------------------------------------------------------------------


def _load_set(out: Path, set_: str) -> tuple[dict[str, Any], list[Candidate]]:
    """Read ``meta.json`` and the candidates of one set."""
    try:
        meta = json.loads((out / "meta.json").read_text())
        data = json.loads((out / f"candidates-{set_}.json").read_text())
    except FileNotFoundError as exc:
        raise TrialError("run collect first") from exc
    return meta, [Candidate.from_dict(d) for d in data]


def _show_command(model: str, system_path: Path) -> str:
    """The command as it would run, with the system prompt shown as a file read."""
    argv = claude_argv(model, "\0")
    shown = [shlex.quote(a) for a in argv]
    i = argv.index("\0")
    shown[i] = f'"$(cat {shlex.quote(str(system_path))})"'
    return " ".join(shown) + "  < message.txt   # cwd: a new empty directory"


def _stage(
    out: Path,
    set_: str,
    model: str,
    stage: str,
    system_path: Path,
    message: str,
) -> tuple[str, str]:
    """Answer text and the message used: a saved answer is reused, else one real call."""
    msg_file, ans_file = stage_files(out, set_, model, stage)
    msg_file.parent.mkdir(parents=True, exist_ok=True)
    if msg_file.exists():
        message = msg_file.read_text(encoding="utf-8")
    else:
        msg_file.write_text(message, encoding="utf-8")
    if ans_file.exists():
        print(f"{stage}: saved answer reused, no call")
        return ans_file.read_text(encoding="utf-8"), message
    print(f"{stage}: calling the model ({len(message.encode())} bytes in)")
    answer = call_claude(
        out,
        set_,
        model,
        stage,
        system_path.read_text(encoding="utf-8").strip(),
        message,
    )
    return answer, message


def cmd_run(args: argparse.Namespace) -> int:
    """Stages 3 to 6 on one set with one model (or ``--dry-run``: sizes only)."""
    out = Path(args.out)
    meta, cands = _load_set(out, args.set)
    git = Repository(Path(meta["repo_root"]))
    require_approved(git)
    tree = build_head_tree(git)
    extract_path, judge_path = DRAFTS_DIR / "extract.md", DRAFTS_DIR / "judge.md"
    tag = new_tag()
    message = extract_message(cands, tag)
    n_calls = ledger_count(out)

    if args.dry_run:
        print("DRY RUN: nothing is called and nothing is written")
        print(_show_command(args.model, extract_path))
        print(
            f"extract: system prompt {extract_path.stat().st_size} bytes, "
            f"message {len(message.encode())} bytes "
            f"(about {len(message.encode()) // 4} tokens), {len(cands)} candidates"
        )
        print(f"judge: system prompt {judge_path.stat().st_size} bytes")
        _, ans_file = stage_files(out, args.set, args.model, "extract")
        if ans_file.exists():
            print("extract answer is saved: the judge input can be sized now")
        else:
            print("judge input depends on the extract answer: not built")
        print(f"ledger: {n_calls} of {LEDGER_MAX} real calls used")
        return 0

    result: dict[str, Any] = {
        "set": args.set,
        "model": args.model,
        "candidates": len(cands),
        "fenced": {},
    }
    with open_session(Path(meta["db_copy"])) as session:
        index = build_index(session, tree)
        answer_text, message = _stage(
            out, args.set, args.model, "extract", extract_path, message
        )
        used_tag = re.search(r"repo_data_[0-9a-f]{16}", message)
        tag = used_tag.group(0) if used_tag else tag
        answer, result["fenced"]["extract"] = parse_json_answer(answer_text)
        rules, drops = verify_rules(answer, cands, tree, index, tag)
        result["extracted"] = len(answer["rules"])
        result["verify_drops"] = dict(drops)
        print(f"extract: {result['extracted']} rules, {len(rules)} passed the checks")
        if drops:
            print(
                "  dropped: " + ", ".join(f"{k} {v}" for k, v in sorted(drops.items()))
            )
        result["instructions_cut"] = False
        result["instruction_files"] = 0
        if rules:
            jtag = new_tag()
            jmsg, cut, n_files = build_judge_input(
                rules, cands, session, git, tree, index, jtag
            )
            result["instructions_cut"], result["instruction_files"] = cut, n_files
            judge_text, jmsg = _stage(
                out, args.set, args.model, "judge", judge_path, jmsg
            )
            verdicts, result["fenced"]["judge"] = parse_json_answer(judge_text)
            result["judge_missing"] = apply_verdicts(rules, verdicts)
        else:
            print("no rule left: the judge is not called")
        proposed = cap_rules(rules, tree)
    result["rules"] = [r.to_dict() for r in rules]
    result["passed_judge"] = sum(r.passed for r in rules)
    result["proposed"] = len(proposed)
    result["remote"] = meta["remote"]
    name = out / f"result-{args.set}-{safe_name(args.model)}.json"
    name.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(
        f"judge: {result['passed_judge']} of {len(rules)} passed, "
        f"{len(proposed)} would be proposed; written {name.name}"
    )
    return 0


# ---------------------------------------------------------------------------
# commands: sheet and gate (plan 11.2, 11.3)
# ---------------------------------------------------------------------------


def link_for(rule: dict[str, Any], remote: str) -> str:
    """The source link of a rule: the PR's ``html_url``, a commit URL, or the document path."""
    link = rule.get("link") or {}
    if rule.get("source_kind") in ("revert", "fix") and link.get("sha"):
        return f"https://github.com/{remote}/commit/{link['sha']}"
    if link.get("url"):
        return str(link["url"])
    if link.get("sha"):
        return f"https://github.com/{remote}/commit/{link['sha']}"
    return str(link.get("path") or "-")


def _one_line(text: str) -> str:
    """Whitespace collapsed to single spaces."""
    return " ".join(str(text).split())


def render_sheet(result: dict[str, Any]) -> str:
    """The Markdown sheet of plan 11.2: a head, then one block for each rule that passed."""
    rows = [r for r in result["rules"] if r["passed"]]
    kinds = collections.Counter(r["source_kind"] for r in rows)
    cut = "yes" if result.get("instructions_cut") else "no"
    lines = [
        f"# Trial sheet: set {result['set']}, model {result['model']}",
        "",
        f"- model: {result['model']}",
        f"- set: {result['set']}",
        f"- candidates sent: {result['candidates']}",
        f"- rules extracted: {result.get('extracted', 0)}",
        f"- passed the checks: {len(result['rules'])}",
        f"- passed the judge (rows below): {len(rows)}",
        f"- proposed (the rows the gate counts): {result['proposed']}",
        f"- rows by source: {', '.join(f'{k} {v}' for k, v in sorted(kinds.items())) or 'none'}",
        f"- instruction file cut: {cut}",
        "",
        "Fill in `verdict` and `reason` on every row with `proposed: yes`. Those decide the gate.",
        "Marking the other rows too is optional; it helps to set the weights.",
        f"- allowed verdict: {' | '.join(VERDICTS)}",
        f"- allowed reason (only for reject): {' | '.join(REASONS)}",
        "",
    ]
    for r in rows:
        lines += [
            f"### {r['id']}",
            f"- source: {r['source_kind']}",
            f"- note kind: {r['kind']}",
            f"- anchor: {r['anchor']}",
            f"- body: {_one_line(r['body'])}",
            f"- quote: {_one_line(r['quote'])}",
            f"- link: {link_for(r, result['remote'])}",
            f"- login: {r.get('login') or '-'}",
            f"- score: {r['score']:.2f}",
            f"- excerpt: {'yes' if r['had_excerpt'] else 'no'}",
            f"- proposed: {'yes' if r['proposed'] else 'no'}",
            "- verdict:",
            "- reason:",
            "",
        ]
    return "\n".join(lines)


def cmd_sheet(args: argparse.Namespace) -> int:
    """Write ``sheet-<set>-<model>.md`` from a run's result."""
    out = Path(args.out)
    name = f"{args.set}-{safe_name(args.model)}"
    try:
        result = json.loads((out / f"result-{name}.json").read_text())
    except FileNotFoundError as exc:
        raise TrialError("run this set and model first") from exc
    path = out / f"sheet-{name}.md"
    marked = r"^- verdict:[ \t]*\S"
    if (
        path.exists()
        and re.search(marked, path.read_text(), re.MULTILINE)
        and not args.force
    ):
        raise TrialError(
            f"{path.name} already holds marks: use --force to overwrite it"
        )
    path.write_text(render_sheet(result), encoding="utf-8")
    print(
        f"written {path.name}: {result['passed_judge']} rows, {result['proposed']} proposed"
    )
    return 0


@dataclass
class SheetRow:
    """One marked row of a sheet."""

    id: str
    source: str
    proposed: bool
    excerpt: bool
    verdict: str
    reason: str


def parse_sheet(text: str) -> tuple[bool, list[SheetRow], list[str]]:
    """Read a marked sheet.

    Returns
    -------
    tuple
        Whether an instruction file was cut, the rows, and the error lines
        (each names its row).
    """
    cut = bool(re.search(r"^- instruction file cut:\s*yes\s*$", text, re.MULTILINE))
    rows: list[SheetRow] = []
    errors: list[str] = []
    blocks = re.split(r"^### (r\d+)\s*$", text, flags=re.MULTILINE)
    for rid, block in zip(blocks[1::2], blocks[2::2], strict=True):
        fields = dict(
            re.findall(r"^- ([a-z ]+):[ \t]*(.*)$", block, flags=re.MULTILINE)
        )
        proposed = fields.get("proposed", "").strip().lower() == "yes"
        verdict = fields.get("verdict", "").strip().lower()
        reason = fields.get("reason", "").strip().lower().replace("’", "'")
        if verdict and verdict not in VERDICTS:
            errors.append(
                f"row {rid}: verdict '{verdict}' is not one of {', '.join(VERDICTS)}"
            )
        elif not verdict and proposed:
            errors.append(f"row {rid}: no verdict (a proposed row must be marked)")
        elif verdict == "reject" and reason not in REASONS:
            errors.append(
                f"row {rid}: a reject needs a reason from the list"
                + (f", not '{reason}'" if reason else "")
            )
        rows.append(
            SheetRow(
                id=rid,
                source=fields.get("source", "").strip(),
                proposed=proposed,
                excerpt=fields.get("excerpt", "").strip().lower() == "yes",
                verdict=verdict,
                reason=reason,
            )
        )
    return cut, rows, errors


def gate_numbers(rows: Sequence[SheetRow]) -> tuple[int, int]:
    """``n`` (proposed rows) and ``c`` (those marked confirm or edit and confirm)."""
    mine = [r for r in rows if r.proposed]
    return len(mine), sum(r.verdict in ("confirm", "edit and confirm") for r in mine)


def step_a(n: int, c: int, round_no: int) -> str:
    """Step A of plan 11.3: the first line that fits."""
    if n and c >= 5 and c / n >= 0.5:
        return "PASS: build Phase 1"
    if n == 0 or c / n < 0.3:
        return "STOP: record the numbers in the plan; no Phase 1"
    if round_no == 1:
        return "REVISE once with step B, then round 2 on set B"
    return "STOP: second round, no Phase 1"


def step_b(rows: Sequence[SheetRow], cut: bool, sheets: dict[str, int]) -> list[str]:
    """Step B findings of plan 11.3 for the better model's sheet: every marked row counts."""
    mine = [r for r in rows if r.verdict]
    out: list[str] = []
    ok = ("confirm", "edit and confirm")
    for src in ("thread", "reply", "comment", "revert", "fix", "pr", "doc"):
        marked = [r for r in mine if r.source == src]
        good = sum(r.verdict in ok for r in marked)
        if len(marked) < 3:
            out.append(
                f"{src}: {len(marked)} marked rows - not measured (name it in the docs and the PR)"
            )
        elif good / len(marked) < 0.3:
            out.append(f"{src}: {good} of {len(marked)} confirmable - cut this source")
        else:
            out.append(f"{src}: {good} of {len(marked)} confirmable - keep")
    rejects = collections.Counter(r.reason for r in mine if r.verdict == "reject")
    actions = {
        "a test or linter enforces it": "add that question to the judge prompt",
        "already documented": (
            "an instruction file was cut: raise the 80 KB" if cut else "revise judge.md"
        ),
        "one person's taste": (
            "a rule from a thread, reply or comment needs two or more PRs, unless its thread is resolved or outdated"
        ),
    }
    for reason, n in sorted(rejects.items()):
        if n < 3:
            continue
        if reason == "obvious from the code":
            with_ex = sum(1 for r in mine if r.reason == reason and r.excerpt)
            action = (
                f"{with_ex} rows had an excerpt: revise judge.md; "
                f"{n - with_ex} had none: a prompt cannot repair them, lower the weight of folder anchors"
            )
        else:
            action = actions.get(
                reason, "reason named three times or more: read those rows"
            )
        out.append(f"reason '{reason}' x{n}: {action}")
    good_pos = [i for i, r in enumerate(mine) if r.verdict in ok]
    if good_pos and sum(p >= len(mine) / 2 for p in good_pos) > len(good_pos) / 2:
        out.append(
            "confirmable rows sit low in the score order: change the weights of 5.4"
        )
    ranked = sorted(sheets.items(), key=lambda kv: _model_rank(kv[0]))
    if len(ranked) > 1:
        small, mid = ranked[0], ranked[1]
        if small[1] <= mid[1] - 2:
            out.append(
                f"{small[0]} has {mid[1] - small[1]} confirmable rows fewer than {mid[0]}: recommend a mid model"
            )
    return out


def _model_rank(model: str) -> int:
    """Smaller models first: haiku, sonnet, opus, then anything else."""
    low = model.lower()
    for i, word in enumerate(MODEL_SIZE):
        if word in low:
            return i
    return len(MODEL_SIZE)


def run_gate(texts: dict[str, str], set_: str) -> tuple[list[str], list[str]]:
    """Apply plan 11.3 to one or more marked sheets of the same set.

    Parameters
    ----------
    texts : dict
        Sheet text by model id.
    set_ : str
        ``a`` (round 1) or ``b`` (round 2).

    Returns
    -------
    tuple
        The report lines and the error lines (no report when there are errors).
    """
    parsed: dict[str, tuple[bool, list[SheetRow]]] = {}
    errors: list[str] = []
    for model, text in texts.items():
        cut, rows, errs = parse_sheet(text)
        errors += [f"{model}: {e}" for e in errs]
        parsed[model] = (cut, rows)
    if errors:
        return [], errors
    counts = {m: gate_numbers(rows) for m, (_, rows) in parsed.items()}
    best = min(counts, key=lambda m: (-counts[m][1], _model_rank(m)))
    n, c = counts[best]
    lines = [f"{m}: n={k[0]}, c={k[1]}" for m, k in counts.items()]
    pct = f"{100 * c / n:.0f}%" if n else "n/a"
    lines += [
        f"better model: {best}",
        f"n={n} c={c} c/n={pct}",
        f"step A (round {1 if set_ == 'a' else 2}): {step_a(n, c, 1 if set_ == 'a' else 2)}",
        "step B:",
    ]
    cut, rows = parsed[best]
    lines += ["  " + x for x in step_b(rows, cut, {m: k[1] for m, k in counts.items()})]
    return lines, []


def cmd_gate(args: argparse.Namespace) -> int:
    """Read the marked sheet(s) and print the numbers of plan 11.3."""
    out = Path(args.out)
    texts: dict[str, str] = {}
    for model in args.model:
        path = out / f"sheet-{args.set}-{safe_name(model)}.md"
        if not path.exists():
            raise TrialError(f"no sheet {path.name}")
        texts[model] = path.read_text(encoding="utf-8")
    lines, errors = run_gate(texts, args.set)
    if errors:
        for e in errors:
            print(f"ERROR {e}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


# ---------------------------------------------------------------------------
# selftest (invented text only)
# ---------------------------------------------------------------------------


class _Fx:
    """A tiny git repository, a database and the rows the tests add to it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir()
        files = {
            "app/billing/importer.py": "def run():\n    send()\n    return 1\n",
            "app/billing/sync.py": "def sync():\n    pass\n",
            "app/util/helpers.py": "def helper():\n    pass\n",
            "app/web/c_views.py": "def view():\n    pass\n",
            "app/web/forms.py": "def form():\n    pass\n",
            "lib/keep.py": "x = 1\n",
            "top.py": "y = 2\n",
            "README.md": "# readme\n",
            "CLAUDE.md": "Never push to main because the deploy runs on push.\n",
            ".claude/rules/r.md": "You must run the tests because CI is slow.\n",
            "docs/secret-style.md": "# Style\nYou must never leak keys because it is bad.\n",
            "docs/adr/0001-queue.md": "# Queue\nWe use one queue only because ordering matters.\n",
            "docs/adr/0002-cache.md": "# Cache\nNever cache user pages because they differ.\n",
            "docs/guideline.md": "# Guide\nAlways write a test because bugs return.\n",
            "CONTRIBUTING.md": (
                "# Intro\n" + ("Plain filler words about the weather. " * 300) + "\n"
                "## Generated files\nNever edit generated files by hand because "
                "the build overwrites them.\n"
            ),
        }
        for rel, text in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self._git("init", "-q", "-b", "main")
        self._git("add", "-A")
        self._git(
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        )
        self.git = Repository(self.repo)
        self.tree = build_head_tree(self.git)
        self.engine = create_engine(f"sqlite:///{root / 'x.db'}")
        SQLModel.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self._n = 0

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def sha(self) -> str:
        """A made-up 40-character SHA."""
        self._n += 1
        return f"{self._n:040x}"

    def commit(
        self,
        subject: str,
        body: str = "",
        files: Sequence[str] = (),
        *,
        date: str = "2026-12-01T00:00:00+00:00",
        parents: int = 1,
        default: int = 1,
        author: str = "Dev One",
        total: int | None = None,
        renamed: dict[str, str] | None = None,
    ) -> str:
        """Add a commit with its file rows; ``renamed`` maps new path to old path."""
        sha = self.sha()
        self.session.add(
            Commit(
                sha=sha,
                parent_shas=json.dumps([self.sha() for _ in range(parents)]),
                author_name=author,
                author_email="dev@example.com",
                authored_at=date,
                committed_at=date,
                subject=subject,
                body=body,
                files_changed=len(files) if total is None else total,
                insertions=1,
                deletions=0,
                scanned_at=date,
                on_default_branch=default,
            )
        )
        for path in files:
            self.session.add(
                CommitFileChange(
                    commit_sha=sha,
                    path=path,
                    change_type="R" if renamed and path in renamed else "M",
                    renamed_from=(renamed or {}).get(path),
                )
            )
        self.session.commit()
        return sha

    def pr(
        self,
        number: int,
        body: str = "",
        *,
        author: str = "alice",
        merged: bool = True,
        files: Sequence[str] = ("app/billing/importer.py",),
        threads: Sequence[dict[str, Any]] = (),
        comments: Sequence[dict[str, Any]] = (),
        merge_sha: str | None = None,
        commit_oids: Sequence[str] = (),
    ) -> PullRequest:
        """Add a pull request row."""
        row = PullRequest(
            number=number,
            title=f"PR {number}",
            body=body,
            state="closed",
            created_at="2026-11-01T00:00:00+00:00",
            updated_at="2026-11-02T00:00:00+00:00",
            merged_at="2026-11-02T00:00:00+00:00" if merged else None,
            merge_commit_sha=merge_sha,
            head_sha=self.sha(),
            base_ref="main",
            author=author,
            html_url=f"https://example.com/pull/{number}",
            labels="[]",
            fetched_at="2026-11-03T00:00:00+00:00",
            commit_titles=json.dumps(
                [{"oid": o, "headline": "x"} for o in commit_oids]
            ),
            comments=json.dumps(list(comments)),
            files=json.dumps(list(files)),
            review_threads=json.dumps(list(threads)),
        )
        self.session.add(row)
        self.session.commit()
        return row

    def collect(self) -> tuple[list[Candidate], Stats, Index]:
        """Run stage 1 on what the fixture holds."""
        self.session.expire_all()
        return collect_candidates(self.session, self.git, self.tree)


def _thread(
    comments: Sequence[tuple[str, str]],
    *,
    path: str = "app/billing/importer.py",
    bot_opener: bool = False,
    resolved: bool = False,
) -> dict[str, Any]:
    """A stored thread of ``(author, body)`` comments."""
    stored = []
    for i, (author, body) in enumerate(comments):
        entry: dict[str, Any] = {"author": author, "body": body, "created_at": f"t{i}"}
        if i == 0:
            entry.update(bot=bot_opener, minimized=False)
        stored.append(entry)
    return {
        "path": path,
        "original_line": 3,
        "anchor": {"lines": ["return 1"], "added": True},
        "resolved": resolved,
        "outdated": False,
        "comments": stored,
    }


_LONG_RULE = (
    "please do not retry the courier call here, the courier charges for every request"
)


def _kinds(cands: Iterable[Candidate]) -> list[str]:
    """The kinds of candidates."""
    return [c.kind for c in cands]


def _t_threads(fx: _Fx) -> None:
    """Case 1 and 12: which threads are candidates."""
    fx.pr(1, merged=False, threads=[_thread([("bob", _LONG_RULE)])])
    fx.pr(2, threads=[_thread([("alice", _LONG_RULE)])])
    fx.pr(3, threads=[_thread([("bob", "too short")])])
    fx.pr(4, threads=[_thread([("bob", "<!-- cookie-review --> " + _LONG_RULE)])])
    fx.pr(5, threads=[_thread([("bob", _LONG_RULE)])])
    fx.pr(
        6,
        threads=[
            _thread(
                [
                    ("coderabbitai", "Consider a retry here, the call may fail."),
                    ("alice", _LONG_RULE),
                ],
                bot_opener=True,
            )
        ],
    )
    fx.pr(
        7,
        threads=[
            _thread([("coderabbitai", "Consider a retry here.")], bot_opener=True)
        ],
    )
    cands, _, _ = fx.collect()
    by_pr = {c.pr: c for c in cands if c.kind in ("thread", "reply")}
    assert set(by_pr) == {5, 6}, set(by_pr)
    assert by_pr[5].kind == "thread" and by_pr[5].strength == 2
    reply = by_pr[6]
    assert reply.kind == "reply"
    assert [p.label for p in reply.parts] == ["bot", "author"]
    assert [p.quotable for p in reply.parts] == [False, True]


def _t_trust(fx: _Fx) -> None:
    """Case 2: bots and unstored pull requests."""
    fx.pr(
        10,
        "Never retry here because it costs money, said the vendor many times over and over.",
        author="dependabot[bot]",
    )
    fx.commit(
        "fix: a thing",
        "x" * 10 + " this must hold because of the vendor contract ok " * 4,
        ["app/billing/sync.py"],
        author="ci[bot]",
    )
    fx.commit(
        "fix: named pr (#999)",
        "this must stay because of a vendor contract " * 4,
        ["app/billing/sync.py"],
    )
    cands, stats, _ = fx.collect()
    assert stats.bot_prs == 1 and stats.bot_commits == 1, (
        stats.bot_prs,
        stats.bot_commits,
    )
    assert not [c for c in cands if c.kind == "fix"]
    assert stats.dropped["fix: unstored_pr"] == 1
    bot_sha = fx.sha()
    fx.pr(11, author="dependabot", merge_sha=bot_sha)
    fx.session.add(
        Commit(
            sha=bot_sha,
            parent_shas="[]",
            author_name="Dev",
            author_email="d@example.com",
            authored_at="2026-12-02T00:00:00+00:00",
            committed_at="2026-12-02T00:00:00+00:00",
            subject="fix: from a bot pr",
            body="this must never change because of money. " * 5,
            files_changed=1,
            insertions=1,
            deletions=0,
            scanned_at="x",
        )
    )
    fx.session.add(
        CommitFileChange(
            commit_sha=bot_sha, path="app/billing/sync.py", change_type="M"
        )
    )
    fx.session.commit()
    cands, stats, _ = fx.collect()
    assert not any(c.kind == "fix" for c in cands) and stats.dropped["fix: bot_pr"] == 1


def _t_paths(fx: _Fx) -> None:
    """Case 3: gone files, wide parents, renames and cycles."""
    fx.pr(20, threads=[_thread([("bob", _LONG_RULE)], path="app/billing/gone.py")])
    fx.pr(21, threads=[_thread([("bob", _LONG_RULE)], path="lib/gone.py")])
    fx.pr(22, threads=[_thread([("bob", _LONG_RULE)], path="top_gone.py")])
    fx.commit(
        "rename one",
        files=["app/web/b_views.py"],
        date="2026-10-01T00:00:00+00:00",
        renamed={"app/web/b_views.py": "app/web/a_views.py"},
    )
    fx.commit(
        "rename two",
        files=["app/web/c_views.py"],
        date="2026-10-02T00:00:00+00:00",
        renamed={"app/web/c_views.py": "app/web/b_views.py"},
    )
    fx.pr(23, threads=[_thread([("bob", _LONG_RULE)], path="app/web/a_views.py")])
    cands, _, _ = fx.collect()
    by_pr = {c.pr: c for c in cands if c.kind == "thread"}
    assert by_pr[20].anchors == ["app/billing"], by_pr[20].anchors
    assert 21 not in by_pr and 22 not in by_pr
    assert by_pr[23].anchors[0] == "app/web/c_views.py", by_pr[23].anchors
    assert follow({"a": "b", "b": "a"}, "a") == "b"
    assert follow({"a": "b", "b": "c", "c": "a"}, "a") == "c"


def _t_revert_fix(fx: _Fx) -> None:
    """Cases 4 and 5: revert and fix detection."""
    fx.commit(
        'Revert "add retry"',
        "This reverts commit " + "a" * 40 + ".\n",
        ["app/billing/importer.py"],
    )
    why = "The courier charges for every request so a retry costs money, which we found out late."
    sha = fx.commit(
        'Revert "add retry 2"',
        f"This reverts commit {'b' * 40}.\n\n{why}\nReverts #12\n",
        ["app/billing/importer.py"],
    )
    body = (
        "The importer must never run twice because the vendor bills each run, as found in prod. "
        * 2
    )
    fx.commit(
        "fix: importer",
        body + "\nSigned-off-by: A <a@example.com>",
        ["app/billing/importer.py"],
    )
    fx.commit(
        "fix: short body",
        "Signed-off-by: A <a@example.com>\nCo-authored-by: B <b@example.com>\n" * 4,
        ["app/billing/sync.py"],
    )
    fx.commit("fix: many files", body, ["app/billing/sync.py"], total=11)
    fx.commit("fix: merge", body, ["app/billing/sync.py"], parents=2)
    fx.commit("Fixture update", body, ["app/billing/sync.py"])
    cands, _, _ = fx.collect()
    reverts = [c for c in cands if c.kind == "revert"]
    assert len(reverts) == 1 and reverts[0].link["sha"] == sha
    text = reverts[0].parts[0].text
    assert (
        "courier charges" in text
        and "This reverts" not in text
        and "Reverts #12" not in text
    ), text
    assert (
        reverts[0].anchors[0] == "app/billing/importer.py" and reverts[0].strength == 3
    )
    fixes = [c for c in cands if c.kind == "fix"]
    assert len(fixes) == 1, [c.parts[0].text[:30] for c in fixes]
    assert (
        "Signed-off-by" not in fixes[0].parts[0].text
        and "[email]" not in fixes[0].parts[0].text
    )


def _t_docs(fx: _Fx) -> None:
    """Case 6: document discovery and reading."""
    cands, _, _ = fx.collect()
    docs = [c for c in cands if c.kind == "doc"]
    paths = {c.doc_path for c in docs}
    assert "CLAUDE.md" not in paths and ".claude/rules/r.md" not in paths
    assert "docs/secret-style.md" not in paths, "a denied name must never be read"
    assert {
        "docs/adr/0001-queue.md",
        "docs/adr/0002-cache.md",
        "docs/guideline.md",
    } <= paths
    gen = [c for c in docs if c.doc_path == "CONTRIBUTING.md"]
    assert len(gen) == 1 and "generated files" in gen[0].parts[0].text.lower()
    assert all(c.anchors == [PROJECT] for c in docs)
    assert sorted(doc_paths(fx.session, fx.tree)) == sorted(
        set(doc_paths(fx.session, fx.tree))
    )
    assert instruction_paths(fx.tree) == ["CLAUDE.md", ".claude/rules/r.md"]


def _t_reach(fx: _Fx) -> None:
    """Case 7: reach counts."""
    fx.commit(
        "old name", files=["app/web/a_views.py"], date="2026-06-01T00:00:00+00:00"
    )
    fx.commit(
        "rename",
        files=["app/web/c_views.py"],
        date="2026-07-01T00:00:00+00:00",
        renamed={"app/web/c_views.py": "app/web/a_views.py"},
    )
    fx.commit(
        "bulk", files=["app/web/c_views.py"], date="2026-08-01T00:00:00+00:00", total=99
    )
    fx.commit(
        "off", files=["app/web/c_views.py"], date="2026-08-02T00:00:00+00:00", default=0
    )
    fx.commit("ancient", files=["app/web/c_views.py"], date="2024-01-01T00:00:00+00:00")
    fx.commit(
        "a",
        files=["app/web/forms.py", "app/web/c_views.py"],
        date="2026-09-01T00:00:00+00:00",
    )
    fx.commit("b", files=["app/web/forms.py"], date="2026-12-01T00:00:00+00:00")
    _, _, idx = fx.collect()
    assert idx.reach("app/web/c_views.py") == 3, idx.reach("app/web/c_views.py")
    assert idx.reach("app/web/forms.py") == 2
    assert idx.reach("app/web") == 4, idx.reach("app/web")
    assert idx.reach(PROJECT) == 4


def _cand(
    kind: str,
    size: int,
    prerank: float,
    *,
    pr: int | None = None,
    doc: str | None = None,
) -> Candidate:
    """A synthetic candidate of about ``size`` bytes."""
    return Candidate(
        kind=kind,
        parts=[Part("text", "x" * size, True)],
        anchors=["app/billing/importer.py"] if not doc else [PROJECT],
        strength=1,
        date="2026-01-01",
        pr=pr,
        unit=f"u{id(object())}",
        prerank=prerank,
        doc_path=doc,
    )


def _t_budget() -> None:
    """Case 8: groups, carry-over, the total, and document turns."""
    cands = [_cand("thread", 1000, 10 - i / 100) for i in range(60)]
    cands += [_cand("comment", 1000, 5 - i / 100) for i in range(40)]
    cands += [_cand("pr", 600, 3 - i / 100) for i in range(10)]
    cands += [_cand("doc", 1400, 1 - i / 1000, doc="long.md") for i in range(10)]
    cands += [_cand("doc", 1400, 0.5, doc="other.md")]
    chosen = fit_budget(cands)
    total = sum(rendered_size(c) for c in chosen)
    assert total <= BUDGET_TOTAL, total
    kinds = collections.Counter(c.kind for c in chosen)
    assert kinds["thread"] * 1.1 * KB > 32 * KB * 0.9 and kinds["thread"] < 60
    assert kinds["pr"] == 10, (
        "what threads leave of the budget is not lost to a later group"
    )
    docs = [c for c in chosen if c.kind == "doc"]
    assert docs[0].doc_path == "long.md" and docs[1].doc_path == "other.md", (
        "documents take turns"
    )
    assert [c.id for c in chosen][:2] == ["c1", "c2"]


def _answer(**over: Any) -> dict[str, Any]:
    """A valid extract item with some fields replaced."""
    item = {
        "from": ["c1"],
        "kind": "constraint",
        "anchor": "app/billing/importer.py",
        "body": "Do not retry the courier call. The courier charges for each request.",
        "quote": "do not retry the courier call here",
        "quote_from": "c1",
    }
    item.update(over)
    return item


def _t_verify() -> None:
    """Cases 9, 10 and 13: each check drops exactly its item; scoring and cap."""
    tree = HeadTree(
        files={"app/billing/importer.py": 10, "app/billing/sync.py": 10, "top.py": 1},
        dirs={"app", "app/billing"},
    )
    idx = Index(
        {},
        collections.Counter(
            {"app/billing/importer.py": 7, "app/billing/sync.py": 3, "top.py": 4}
        ),
        collections.Counter({"app/billing": 8}),
        20,
        {},
        {},
        set(),
        30,
    )
    tag = "repo_data_" + "0" * 16
    cands = [
        Candidate(
            "thread",
            [
                Part("bot", "bot says do not retry the courier call here", False),
                Part("author", "author says do not retry the courier call here", False),
                Part(
                    "reviewer",
                    "Please do not   retry the courier call here, it costs.",
                    True,
                ),
                Part("reviewer", "second text with other words", True),
            ],
            ["app/billing/importer.py", "app/billing"],
            2,
            "d",
            pr=1,
            unit="pr:1",
            id="c1",
        ),
        Candidate(
            "thread",
            [Part("reviewer", "another reviewer text for another PR", True)],
            ["app/billing/sync.py"],
            2,
            "d",
            pr=2,
            unit="pr:2",
            id="c2",
        ),
        Candidate(
            "doc",
            [Part("text", "doc section text about generated files", True)],
            [PROJECT],
            1,
            "d",
            unit="doc:x",
            id="c3",
            doc_path="x.md",
        ),
    ]

    def run(item: dict[str, Any]) -> tuple[int, dict[str, int]]:
        rules, drops = verify_rules({"rules": [item]}, cands, tree, idx, tag)
        return len(rules), dict(drops)

    assert run(_answer())[0] == 1
    cases = {
        "ids": [
            _answer(**{"from": ["c9"]}),
            _answer(**{"from": ["c1", "c1"]}),
            _answer(quote_from="c2"),
        ],
        "kind": [_answer(kind="purpose"), _answer(kind="instruction")],
        "anchor_not_offered": [
            _answer(anchor="app/billing/sync.py"),
            _answer(anchor=PROJECT),
        ],
        "anchor_missing": [
            _answer(
                **{
                    "from": ["c3"],
                    "quote_from": "c3",
                    "quote": "doc section text about generated",
                    "anchor": "nope/x.py",
                }
            )
        ],
        "body": [
            _answer(body="See https://example.com/x for it."),
            _answer(body="See www.example.com"),
            _answer(body="See [x](y)"),
            _answer(body="zero​width"),
            _answer(body="x" * 301),
            _answer(body="token ghp_" + "a" * 36 + " leaked"),
            _answer(body=""),
        ],
        "quote_length": [_answer(quote="do not retry"), _answer(quote="x" * 301)],
        "quote_not_found": [
            _answer(quote="bot says do not retry the courier call here"),
            _answer(quote="author says do not retry the courier call here"),
            _answer(quote="courier call here, it costs. second text with"),
            _answer(quote="this text is not in any source at all"),
        ],
    }
    for reason, items in cases.items():
        for item in items:
            count, drops = run(item)
            assert count == 0 and set(drops) == {reason}, (reason, item, drops)
    n, _ = run(_answer(quote="Please do not retry the courier call here"))
    assert n == 1, "whitespace is normalised before the quote check"
    n, _ = run(
        _answer(
            **{
                "from": ["c3"],
                "quote_from": "c3",
                "quote": "doc section text about generated files",
                "anchor": "top.py",
            }
        )
    )
    assert n == 1, "a doc rule may use any path that exists at HEAD"
    # more than 20 rules fails the run
    try:
        verify_rules({"rules": [_answer()] * 21}, cands, tree, idx, tag)
    except SuggestInvalid:
        pass
    else:
        raise AssertionError("21 rules must be invalid")
    for bad in ({"nope": []}, [], {"rules": "x"}):
        try:
            verify_rules(bad, cands, tree, idx, tag)
        except SuggestInvalid:
            continue
        raise AssertionError("a bad shape must be invalid")
    # score: recurrence and reach 0
    two = _answer(**{"from": ["c1", "c2"], "anchor": "app/billing"})
    rules, _ = verify_rules({"rules": [_answer(), two]}, cands, tree, idx, tag)
    by_anchor = {r.anchor: r for r in rules}
    assert by_anchor["app/billing"].recurrence == 1.5
    assert abs(by_anchor["app/billing"].score - 2 * 1.5 * math.log2(9)) < 1e-9
    zero = HeadTree({"app/billing/importer.py": 1}, {"app", "app/billing"})
    idx0 = Index({}, collections.Counter(), collections.Counter(), 0, {}, {}, set(), 30)
    rules, drops = verify_rules({"rules": [_answer()]}, cands, zero, idx0, tag)
    assert not rules and drops["reach_0"] == 1
    # cap: 10 at most, 2 per folder, 2 wide
    many = []
    for i in range(30):
        folder = f"f{i // 3}/sub"
        many.append(
            Rule(
                ["c1"],
                "gotcha",
                f"{folder}/x.py",
                "b",
                "q",
                "c1",
                score=100 - i,
                passed=True,
            )
        )
    ctree = HeadTree({r.anchor: 1 for r in many}, {f"f{i}/sub" for i in range(10)})
    chosen = cap_rules(many, ctree)
    assert (
        len(chosen) == 10
        and max(collections.Counter(_dirname(r.anchor) for r in chosen).values()) == 2
    )
    wide = [
        Rule(["c1"], "gotcha", PROJECT, "b", "q", "c1", score=50 - i, passed=True)
        for i in range(4)
    ]
    assert len(cap_rules(wide, ctree)) == 2
    assert not any(r.proposed for r in wide[2:])


def _t_pr_body(fx: _Fx) -> None:
    """Case 14: pull request descriptions and their squash commits."""
    rule_a = "Never call the importer twice, because the vendor bills each run and the bill is large."
    body = (
        "<!-- template: describe your change -->\n"
        "## Summary\nThis moves the parser into its own file and renames a few helpers around it.\n\n"
        f"- {rule_a}\n"
        "- The token: abc123secret is kept out of the log\n"
        "- Always keep the retry flag off by default,\n  because a retry would double bill the customer here.\n"
        "- [ ] I have read the guide and I must tick this box before merge, always.\n"
        "```\nnever inside a code block because code\n```\n"
        "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
        "Never trust this generated text because a bot wrote it, only a bot.\n"
        "<!-- end of auto-generated comment: summarize by coderabbit.ai -->\n"
    )
    squash = fx.sha()
    fx.session.add(
        Commit(
            sha=squash,
            parent_shas='["p"]',
            author_name="Dev",
            author_email="d@example.com",
            authored_at="2026-12-03T00:00:00+00:00",
            committed_at="2026-12-03T00:00:00+00:00",
            subject="fix: squash (#30)",
            body=body,
            files_changed=1,
            insertions=1,
            deletions=0,
            scanned_at="x",
        )
    )
    fx.session.add(
        CommitFileChange(
            commit_sha=squash, path="app/billing/importer.py", change_type="M"
        )
    )
    single = fx.commit(
        "fix: one inside the pr",
        "The importer must never run twice because the vendor bills each run, as seen. "
        * 2,
        ["app/billing/importer.py"],
    )
    fx.pr(30, body, merge_sha=squash, commit_oids=[single])
    fx.pr(
        31,
        "<!-- template -->\nA change. Never do it twice because of money in the bank, see the vendor, who bills us.\n",
    )
    fx.pr(32, "Short. Never.")
    fx.pr(
        33,
        "x " * 5
        + "\nNo rule words appear in this long paragraph at all, just a plain description of work. "
        * 3,
    )
    cands, _, _ = fx.collect()
    prs = {c.pr: c for c in cands if c.kind == "pr"}
    assert set(prs) == {30, 31}, set(prs)
    text = " ".join(p.text for p in prs[30].parts)
    assert rule_a in text and "wrapped" not in text
    assert "abc123secret" not in text and "token:" not in text
    assert "Always keep the retry flag" in text and "double bill" in text, (
        "a wrapped item stays whole"
    )
    assert (
        "generated text" not in text
        and "code block" not in text
        and "tick this box" not in text
    )
    assert "moves the parser" not in text, "a piece with no rule word is not sent"
    assert len(text) <= PR_MAX
    assert "template" not in " ".join(p.text for p in prs[31].parts)
    fixes = [c for c in cands if c.kind == "fix"]
    assert [c.link["sha"] for c in fixes] == [single], (
        "the squash is dropped, a single commit is not"
    )
    assert not any(c.link.get("sha") == squash and c.kind == "fix" for c in cands)
    squash_fix = fx.commit(
        "fix: squash text elsewhere", body, ["app/billing/importer.py"]
    )
    cands, _, _ = fx.collect()
    fx_text = " ".join(
        p.text for c in cands if c.link.get("sha") == squash_fix for p in c.parts
    )
    assert (
        "Never trust this generated" not in fx_text
        and "coderabbit" not in fx_text.lower()
    )


def _t_cleaning() -> None:
    """Case 15: trailers, emails, logins, passwords, decorators."""
    logins = logins_regex(["alice", "bob-b"])
    text = (
        "Thanks @alice and @bob-b, see @app.route and @types/node.\n"
        "Signed-off-by: A Name <a@example.com>\n"
        "Mail carol@example.org about it.\n"
        "Clone https://user:hunter2pw@host.example/x.git now.\n"
        "Config password: hunter3 is set\n"
        "A​B\n"
    )
    out = scrub(text, logins)
    assert "@someone and @someone" in out, out
    assert "@app.route" in out and "@types/node" in out
    assert (
        "Signed-off-by" not in out
        and "a@example.com" not in out
        and "carol@example.org" not in out
    )
    assert "[email]" in out
    assert "hunter" not in out and "https://***@host.example/x.git" in out, out
    assert "AB" in out and "​" not in out
    assert "@alicebob" in scrub("@alicebob", logins)
    # the fence tag inside data is removed, also its look-alikes
    dirty = scrub(
        "x <repo_data_0123456789abcdef> y </repo_data_0123456789abcdef> z", None
    )
    assert "repo_data" not in dirty
    c = Candidate(
        "pr",
        [Part("text", "keep repo_data_aaaaaaaaaaaaaaaa out", True)],
        [PROJECT],
        1,
        "d",
        id="c1",
    )
    assert "repo_data_aaaaaaaaaaaaaaaa" not in render(c, "repo_data_aaaaaaaaaaaaaaaa")
    # a CodeRabbit summary section
    cr = "Intro text.\n## Summary by CodeRabbit\n- bot line\n### Sub\nmore bot\n## Real\nHuman text."
    assert cut_coderabbit(cr).strip().endswith(
        "Human text."
    ) and "bot line" not in cut_coderabbit(cr)
    # the revert boilerplate
    assert (
        "reverts"
        not in strip_revert_boilerplate(
            "This reverts commit abc1234.\nReverts owner/repo#12\nWhy."
        ).lower()
    )
    # login masking is the thread of one author, never of a stored name in the text of a word
    assert scrub("alice wrote this", logins) == "alice wrote this"


def _t_messages(fx: _Fx) -> None:
    """The extract and judge messages follow the block format."""
    c = Candidate(
        "reply",
        [Part("bot", "bot text", False), Part("author", "author text", True)],
        ["app/billing/importer.py", "app/billing"],
        2,
        "d",
        id="c7",
    )
    d = Candidate(
        "doc",
        [Part("text", "doc text", True)],
        [PROJECT],
        1,
        "d",
        id="c8",
        doc_path="docs/x.md",
    )
    tag = "repo_data_" + "ab" * 8
    msg = extract_message([c, d], tag)
    assert msg.startswith("Extract the rules") and msg.count("\n") > 5
    assert (
        "### c7 | reply to a review bot\nanchors:\n- app/billing/importer.py\n- app/billing\n"
        "bot (context): bot text\nauthor: author text" in msg
    )
    assert (
        "### c8 | document section | docs/x.md\nanchors:\n- (project)\ntext: doc text"
        in msg
    )
    assert msg.rstrip().endswith(f"</{tag}>") and msg.index(f"<{tag}>") < msg.index(
        "### c7"
    )
    rule = Rule(
        ["c7"],
        "gotcha",
        "app/billing/importer.py",
        "Do not retry.",
        "q",
        "c7",
        id="r1",
        score=3.0,
    )
    by_id = {x.id: x for x in (c, d)}
    c.thread_path, c.anchor_lines = "app/billing/importer.py", ["return 1"]
    idx = Index({}, collections.Counter(), collections.Counter(), 0, {}, {}, set(), 30)
    got = make_excerpt(rule, by_id, fx.git, fx.tree, idx)
    assert (
        got is not None and got[0] == "app/billing/importer.py" and "send()" in got[1]
    )
    assert (
        make_excerpt(
            Rule(["c7"], "gotcha", PROJECT, "b", "q", "c7"), by_id, fx.git, fx.tree, idx
        )
        is None
    )
    rule.excerpt_path, rule.excerpt = got
    jm = judge_message(
        [("CLAUDE.md", "Never push.")], True, [rule], {rule.anchor: ["A note."]}, tag
    )
    assert (
        "## Instruction files\n### CLAUDE.md\n  Never push.\n(Some instruction files were cut"
        in jm
    )
    assert (
        "## Rules\n### r1\nrule: Do not retry.\nanchor: app/billing/importer.py\nexisting notes:\n- A note.\nexcerpt (app/billing/importer.py):"
        in jm
    )
    rule.excerpt = None
    assert "no excerpt" in judge_message([], False, [rule], {}, tag)
    # verdicts: no excerpt ignores file and contradicted; a missing verdict drops the rule
    rules = [
        Rule(["c7"], "gotcha", "a", "b", "q", "c7", id=f"r{i}", had_excerpt=i == 1)
        for i in (1, 2, 3, 4)
    ]
    miss = apply_verdicts(
        rules,
        {
            "verdicts": [
                {"id": "r1", "stated": "file", "contradicted": False},
                {"id": "r2", "stated": "file", "contradicted": True},
                {"id": "r3", "stated": "no", "contradicted": False},
            ]
        },
    )
    assert [r.passed for r in rules] == [False, True, True, False] and miss == 1
    for bad in ({"x": 1}, "text"):
        try:
            apply_verdicts(rules, bad)
        except SuggestInvalid:
            continue
        raise AssertionError("must fail closed")
    assert parse_json_answer('```json\n{"rules": []}\n```') == ({"rules": []}, True)
    assert parse_json_answer('{"rules": []}') == ({"rules": []}, False)


def _t_sets() -> None:
    """Odd ranks to a, even to b; one PR stays in one set."""
    cands = [_cand("thread", 100, 10 - i, pr=i + 1) for i in range(6)]
    cands[2].pr = cands[0].pr
    sets = split_sets(cands)
    ids_a = {id(c) for c in sets["a"]}
    assert id(cands[0]) in ids_a and id(cands[2]) in ids_a
    assert id(cands[1]) not in ids_a and id(cands[3]) in ids_a
    assert ids_a | {id(c) for c in sets["b"]} == {id(c) for c in cands}


def _t_gate() -> None:
    """The sheet-to-gate round trip for PASS, REVISE and STOP, and the errors."""
    rules = []
    for i in range(1, 13):
        rules.append(
            {
                "id": f"r{i}",
                "source_kind": "pr" if i < 8 else "fix",
                "kind": "gotcha",
                "anchor": "a/b.py",
                "body": f"body {i}",
                "quote": f"quote {i}",
                "link": {"url": "https://example.com/pull/1"},
                "login": "someone",
                "score": 10 - i / 10,
                "had_excerpt": i % 2 == 0,
                "passed": True,
                "proposed": i <= 10,
            }
        )
    result = {
        "set": "a",
        "model": "m-1",
        "candidates": 5,
        "extracted": 12,
        "rules": rules,
        "passed_judge": 12,
        "proposed": 10,
        "remote": "o/r",
        "instructions_cut": False,
    }
    sheet = render_sheet(result)
    assert (
        "- allowed verdict: confirm | edit and confirm | reject" in sheet
        and "instruction file cut: no" in sheet
    )
    assert sheet.count("- verdict:") == 12 + 0 and "https://example.com/pull/1" in sheet

    def mark(good: int, reason: str = "too vague") -> str:
        out, seen = [], 0
        lines = sheet.split("\n")
        for i, line in enumerate(lines):
            if line == "- verdict:":
                seen += 1
                if seen > 10:
                    out.append(line)
                    continue
                yes = seen <= good
                out.append("- verdict: " + ("confirm" if yes else "reject"))
                continue
            if line == "- reason:" and seen <= 10 and seen > good:
                out.append(f"- reason: {reason}")
                continue
            out.append(line)
        return "\n".join(out)

    def decision(text: str, set_: str = "a") -> str:
        lines, errors = run_gate({"m-1": text}, set_)
        assert not errors, errors
        return next(x for x in lines if x.startswith("step A"))

    assert "PASS" in decision(mark(6))
    assert "REVISE" in decision(mark(4))
    assert "STOP" in decision(mark(2))
    assert "STOP" in decision(mark(4), "b")
    lines, errors = run_gate({"m-1": mark(6)}, "a")
    assert "n=10 c=6 c/n=60%" in lines and any("'too vague' x4" in x for x in lines)
    assert any(
        x.startswith("  fix: 2 marked rows - not measured") or "not measured" in x
        for x in lines
    )
    _, errors = run_gate({"m-1": sheet}, "a")
    assert len(errors) == 10 and errors[0].startswith("m-1: row r1:"), errors[:1]
    _, errors = run_gate(
        {"m-1": mark(6).replace("- verdict: confirm", "- verdict: confrim", 1)}, "a"
    )
    assert len(errors) == 1 and "row r1" in errors[0] and "confrim" in errors[0]
    _, errors = run_gate(
        {"m-1": mark(6).replace("- reason: too vague", "- reason: vague", 1)}, "a"
    )
    assert len(errors) == 1 and "row r7" in errors[0]
    assert step_a(0, 0, 1).startswith("STOP")
    assert step_a(10, 5, 1).startswith("PASS") and step_a(10, 4, 2).startswith("STOP")
    two, _ = run_gate({"haiku-1": mark(5), "sonnet-1": mark(5)}, "a")
    assert "better model: haiku-1" in two, "a tie goes to the smaller model"


def _t_review() -> None:
    """Defects found when the script was read: each stays fixed."""
    assert "react@18.2.0" in scrub("Pin react@18.2.0, jane@example.com", None)
    assert "jane" not in scrub("Pin react@18.2.0, jane@example.com", None)

    def reason(text: str) -> str:
        return _clean_thread_comment(strip_revert_boilerplate(text))

    sha = "abcdef1234567"
    assert reason("Reverts #12 because it broke exports") == "because it broke exports"
    assert reason("Reverts acme/shop#12") == ""
    assert "vendor bills" in reason(f"This reverts commit {sha}, the vendor bills us.")
    assert reason(f"This reverts commit {sha}, reversing\nchanges made to {sha}.") == ""
    cand = _cand("thread", 100, 1.0)
    cand.id = "c1"
    tree = HeadTree(files={a: 1 for a in cand.anchors}, dirs=set())
    item = _answer(anchor=cand.anchors[0], quote=" " * 25)
    item["from"], item["quote_from"] = ["c1"], "c1"
    assert _check_item(item, {"c1": cand}, tree, _SIZE_TAG)[1] == "quote_length"
    long_parts = [Part("author", "x" * 900, False), Part("reviewer", "y" * 900, True)]
    assert [len(p.text) for p in fit_parts(long_parts, TEXT_MAX)] == [400, 900]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        _ledger_add(out, {"event": "start"})
        assert ledger_count(out) == 1, "a killed call counts"
        _ledger_add(out, {"event": "end", "reached_model": True})
        _ledger_add(out, {"event": "start"})
        _ledger_add(out, {"event": "end", "reached_model": False})
        assert ledger_count(out) == 1, "a call that never started does not"
    assert not [k for k in child_env() if k.startswith("ANTHROPIC_")]
    assert "CLAUDECODE" not in child_env()


def _t_command() -> None:
    """The model command has the isolated shape and no shell."""
    argv = claude_argv("claude-haiku-4-5", "SYSTEM")
    assert argv[:4] == ["env", "-u", "ANTHROPIC_API_KEY", "SSL_CERT_FILE="]
    assert (
        "--bare" not in argv
        and "--safe-mode" in argv
        and argv[argv.index("--tools") + 1] == ""
    )
    assert argv[argv.index("--system-prompt") + 1] == "SYSTEM"
    assert (
        argv[argv.index("--mcp-config") + 1] == '{"mcpServers":{}}'
        and "--no-session-persistence" in argv
    )
    assert (
        parse_claude_output('[{"type":"system"},{"type":"result","result":"x"}]')[
            "result"
        ]
        == "x"
    )
    assert _REMOTE_RE.search("git@github.com:Own/Name.git").groups() == ("Own", "Name")
    assert _REMOTE_RE.search("https://github.com/Own/Name").groups() == ("Own", "Name")


def _t_linked_index(fx: _Fx) -> None:
    """The one-pass PR index answers like ``_linked_prs``."""
    s1, s2 = fx.sha(), fx.sha()
    fx.pr(40, merge_sha=s1, commit_oids=[s2])
    fx.pr(41, commit_oids=[s2])
    fx.session.expire_all()
    idx = build_index(fx.session)
    for sha in (s1, s2, "f" * 40):
        assert [p.number for p in idx.linked(sha)] == [
            p.number for p in _linked_prs(fx.session, sha)
        ]


def selftest() -> None:
    """Run every check on invented text; raises ``AssertionError`` on the first failure."""
    plain: list[tuple[str, Callable[[], None]]] = [
        ("budget", _t_budget),
        ("verify, score and cap", _t_verify),
        ("cleaning", _t_cleaning),
        ("sets", _t_sets),
        ("gate", _t_gate),
        ("command", _t_command),
        ("review fixes", _t_review),
    ]
    withfx: list[tuple[str, Callable[[_Fx], None]]] = [
        ("threads and replies", _t_threads),
        ("trust", _t_trust),
        ("paths and renames", _t_paths),
        ("revert and fix", _t_revert_fix),
        ("documents", _t_docs),
        ("reach", _t_reach),
        ("pull request text", _t_pr_body),
        ("messages", _t_messages),
        ("linked index", _t_linked_index),
    ]
    for name, fn in plain:
        fn()
        print(f"ok  {name}")
    for name, fn in withfx:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _Fx(Path(tmp))
            try:
                fn(fx)
            finally:
                fx.session.close()
        print(f"ok  {name}")
    print("selftest passed")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--out", default=str(TRIAL_DIR), help="output directory")

    p = sub.add_parser("collect", help="stages 1 and 2")
    p.add_argument("--db", required=True)
    p.add_argument("--repo", required=True)
    common(p)
    p = sub.add_parser("run", help="stages 3 to 6")
    p.add_argument("--set", choices=("a", "b"), required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--dry-run", action="store_true")
    common(p)
    p = sub.add_parser("sheet", help="write the sheet to mark")
    p.add_argument("--set", choices=("a", "b"), required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--force", action="store_true")
    common(p)
    p = sub.add_parser("gate", help="apply plan 11.3 to marked sheets")
    p.add_argument("--set", choices=("a", "b"), required=True)
    p.add_argument("--model", action="append", required=True)
    common(p)
    sub.add_parser("selftest", help="plain assertions on invented text")
    args = parser.parse_args(argv)
    if args.cmd == "selftest":
        selftest()
        return 0
    handler = {
        "collect": cmd_collect,
        "run": cmd_run,
        "sheet": cmd_sheet,
        "gate": cmd_gate,
    }
    try:
        return handler[args.cmd](args)
    except TrialError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
