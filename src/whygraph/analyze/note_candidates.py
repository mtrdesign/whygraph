"""Candidate sources, checks and scores for suggested notes (plan 72).

The code half of "Suggest notes": stage 1 collects texts that may state a
rule from the project's WhyGraph DB and from git objects at ``HEAD``
(:func:`collect`), stage 2 fits them to a byte budget (:func:`fit_budget`),
stage 4 checks and scores what the model returned (:func:`verify_rules`,
:func:`score`), and stage 6 caps the rules that passed (:func:`cap`). The two
model calls live in ``note_suggestions.py``; this module calls no model and
imports nothing from ``portal``.

Every text is untrusted input. Only a writer the forge scan marked
``trusted`` is sent (an untrusted comment is left out completely), a commit
takes the trust of its pull requests, and the cleaning order of plan 5.2 is
fixed: the helpers destroy each other's input in any other order.
"""

from __future__ import annotations

import collections
import datetime as dt
import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, col, select

from whygraph.core.code_anchor import anchor_positions
from whygraph.core.config import Config
from whygraph.db.models import Commit, CommitFileChange, ProjectNote, PullRequest
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.notes import (
    INSTRUCTION_KIND,
    SUGGESTION_KINDS,
    _clean_body,
    _literal_depth,
    _normalise,
    refuse_secret_text,
)
from whygraph.services.git import Repository

from .exceptions import AnalyzeError
from .project_purpose import _denied, _unfence, read_blob, redact_purpose_text
from .rationale_generator import (
    _CODE_FENCE_RE,
    _HTML_COMMENT_RE,
    _clean_thread_comment,
    _is_machine_text,
)

KB = 1024

PROJECT = "(project)"
TEXT_MAX = 1_500
THREAD_PART_MAX = 1_000
CONTEXT_PART_MAX = 400
BOT_PART_MAX = 300
THREAD_MIN = 40
COMMENT_MIN = 80
PR_MIN = 80
PR_MAX = 800
FIX_BODY_MIN = 120
FIX_MAX_FILES = 10
DOC_SECTION_MAX = 1_500
DOC_READ_BYTES = 16 * KB
DOC_ADR_NEWEST = 20
DOC_GUIDE_MAX = 6
MAX_FILES = 8
MAX_REFS = 5
WINDOW_DAYS = 365
BUDGET_TOTAL = 96 * KB
# Source groups in the order that leftover budget flows (plan 5.4).
GROUPS: tuple[tuple[str, ...], ...] = (
    ("thread", "reply"),
    ("pr",),
    ("revert", "fix"),
    ("doc",),
    ("comment",),
)
GROUP_SHARE_KB = (32, 32, 12, 12, 8)
STRENGTH = {
    "thread": 2,
    "reply": 2,
    "comment": 2,
    "revert": 3,
    "fix": 2,
    "pr": 1,
    "doc": 1,
}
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
INSTRUCTIONS_MAX = 80 * KB
JUDGE_TOTAL_MAX = 120 * KB
JUDGE_RULES_MAX = 20
EXCERPT_BYTES = 2 * KB
EXCERPT_READ_BYTES = 256 * KB
EXCERPT_LINES = 400
NOTES_PER_ANCHOR = 5
NOTE_CHARS = 300
EXTRACT_RULES_MAX = 20
QUOTE_MIN, QUOTE_MAX = 20, 300
BODY_MAX = 300
PROPOSE_MAX = 10
PER_FOLDER_MAX = 2
WIDE_MAX = 2
RECURRENCE_CAP = 2.0
DOC_ADR_DIRS = (
    "docs/adr/",
    "doc/adr/",
    "docs/decisions/",
    "docs/architecture/decisions/",
    "adr/",
)
DOC_GUIDE_WORDS = ("convention", "guideline", "style", "architecture", "develop")


class SuggestInvalid(AnalyzeError):
    """The model's answer cannot be used (not JSON, wrong shape, too many rules).

    Raised after the call was recorded in the usage ledger; the caller marks
    the run ``failed`` and never retries (no second spend).

    Attributes
    ----------
    error_code : str
        Always ``"suggest_invalid"``.
    tokens_in, tokens_out : int or None
        What the call cost, set by ``note_suggestions.py``.
    """

    error_code = "suggest_invalid"
    tokens_in: int | None = None
    tokens_out: int | None = None


@dataclass
class Part:
    """One text of a candidate: its writer label, the text, and whether it may be quoted."""

    label: str
    text: str
    quotable: bool


@dataclass
class Candidate:
    """A source text that may state a rule (plan 5.2).

    Attributes
    ----------
    kind : str
        ``thread``, ``reply``, ``comment``, ``revert``, ``fix``, ``pr`` or ``doc``.
    parts : list of Part
        The texts, never one joined string.
    anchors : list of str
        The offered anchors: files, then folders, or ``(project)``.
    ref : str or None
        ``#N`` for a pull request source, the full SHA for a commit, ``None`` for a document.
    refs : list of str
        Pull request numbers (``#N``) and SHAs this source stands for.
    path : str or None
        The thread's current path (or stored one), or the document's path.
    fingerprints : list of str
        What marks this source used or read (plan 5.7).
    unit : str
        The pull request (a commit counts as its PR) or document, for recurrence.
    """

    kind: str
    parts: list[Part]
    anchors: list[str]
    strength: int
    date: str
    pr: int | None = None
    unit: str = ""
    ref: str | None = None
    refs: list[str] = field(default_factory=list)
    path: str | None = None
    fingerprints: list[str] = field(default_factory=list)
    anchor_lines: list[str] | None = None
    prerank: float = 0.0
    id: str = ""


@dataclass
class Rule:
    """A rule the model returned, checked and scored (plan 5.6).

    ``fingerprints`` holds the fingerprints of every source in ``from_ids``;
    ``ref``, ``path`` and ``quote`` come from ``quote_from``'s source.
    """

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
    ref: str | None = None
    refs: list[str] = field(default_factory=list)
    path: str | None = None
    fingerprints: list[str] = field(default_factory=list)
    id: str = ""
    excerpt_path: str | None = None
    excerpt: str | None = None
    had_excerpt: bool = False
    stated: str | None = None
    contradicted: bool | None = None
    passed: bool = False
    proposed: bool = False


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
    """Counts of stage 1: what was found and why a candidate was dropped."""

    found: collections.Counter[str] = field(default_factory=collections.Counter)
    dropped: collections.Counter[str] = field(default_factory=collections.Counter)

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


@dataclass
class Candidates:
    """The result of :func:`collect`.

    Attributes
    ----------
    items : list of Candidate
        The candidates left after the used and read filters, ranked.
    tree, index, stats
        What later stages need (files at ``HEAD``, reach counts, stage 1 counts).
    skipped_used, skipped_read : int
        Candidates skipped because a fingerprint was used, or read by a run
        (a used one is counted once, as used). With no item left, these tell
        "nothing unread" (``skipped_read > 0``) from "no candidate at all".
    """

    items: list[Candidate]
    tree: HeadTree
    index: Index
    stats: Stats
    skipped_used: int = 0
    skipped_read: int = 0


# --- small helpers ---------------------------------------------------------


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


def _trusted(entry: dict[str, Any]) -> bool:
    """Whether the forge scan stored ``trusted: true`` for this writer."""
    return entry.get("trusted") is True


def _is_bot(entry: dict[str, Any]) -> bool:
    """Whether a stored comment was written by a bot."""
    login = entry.get("author")
    return bool(entry.get("bot")) or (
        isinstance(login, str) and "[bot]" in login.lower()
    )


def is_wide(anchor: str) -> bool:
    """Whether an anchor reaches nearly every session (project or a top folder)."""
    return anchor == PROJECT or ("/" not in anchor and _literal_depth(anchor) < 2)


def _log2_reach(reach_count: int) -> float:
    """``log2(1 + reach)``."""
    return math.log2(1 + reach_count)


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


# --- cleaning (plan 5.2, fixed order) --------------------------------------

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
    """Remove CodeRabbit's auto-generated block and its summary section."""
    text = _CR_BLOCK_RE.sub("", text)
    out: list[str] = []
    skip_level: int | None = None
    for line in text.split("\n"):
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
    """Invisible characters, redaction, trailers, emails and stored logins.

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


def _clean_one(raw: object, logins: re.Pattern[str] | None) -> str:
    """One text as one cleaned line, or ``""``."""
    if not isinstance(raw, str):
        return ""
    return _clean_thread_comment(scrub(raw, logins))


def _strip_markup(text: str) -> str:
    """Remove HTML comments and fenced code blocks."""
    return _CODE_FENCE_RE.sub("", _HTML_COMMENT_RE.sub("", text))


def _split_pieces(text: str) -> list[str]:
    """Split Markdown into paragraphs and list items (a wrapped line stays with its item)."""
    pieces: list[str] = []
    cur: list[str] = []

    def flush() -> None:
        if cur:
            piece = "\n".join(cur).strip()
            if piece and not _CHECKBOX_RE.match(piece):
                pieces.append(piece)
            cur.clear()

    for line in _strip_markup(text).split("\n"):
        stripped = line.strip()
        if not stripped or _HEADING_RE.match(stripped):
            flush()
        elif _ITEM_RE.match(line):
            flush()
            cur.append(line)
        else:
            cur.append(line)
    flush()
    return pieces


def _split_sections(text: str) -> list[str]:
    """Split Markdown into sections at headings (the heading stays in its section)."""
    sections: list[list[str]] = [[]]
    for line in _strip_markup(text).split("\n"):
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


# --- stage 1: index and candidates -----------------------------------------


def _parse_date(value: str) -> dt.datetime:
    """An ISO timestamp as an aware datetime (naive read as UTC)."""
    when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=dt.UTC)


def build_index(
    session: Session, tree: HeadTree | None = None, config: Config | None = None
) -> Index:
    """Build the rename map, the reach counts and the pull request lookups.

    A path that exists at ``HEAD`` (``tree``) keeps its own name; only a path
    that is gone follows the renames.

    Parameters
    ----------
    session : Session
        A session on the project's database.
    tree : HeadTree, optional
        The files at ``HEAD``.
    config : Config, optional
        Source of ``[analyze].large_commit_file_count``; the bound config
        when omitted.

    Returns
    -------
    Index
        The lookups.
    """
    if config is None:
        from whygraph.core import get_config

        config = get_config()
    at_head = tree.files if tree is not None else {}
    large = config.analyze.large_commit_file_count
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
            reach_dir.update({d for p in paths for d in _ancestors(p)})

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
    return Index(
        renames=renames,
        reach_file=reach_file,
        reach_dir=reach_dir,
        reach_project=reach_project,
        prs=prs,
        prs_by_sha={s: [m[n] for n in sorted(m)] for s, m in by_sha.items()},
        logins=logins,
        large_commit=large,
    )


def reach(index: Index, anchor: str) -> int:
    """Distinct default-branch commits of the last 365 days under ``anchor``.

    Bulk commits (more files than ``[analyze].large_commit_file_count``) do
    not count, and a path that is gone is followed through the renames.

    Parameters
    ----------
    index : Index
        From :func:`build_index` or :attr:`Candidates.index`.
    anchor : str
        A file, a folder or ``(project)``.

    Returns
    -------
    int
        The commit count.
    """
    return index.reach(anchor)


@dataclass
class _Ctx:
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


def _file_anchors(paths: Iterable[object], ctx: _Ctx) -> list[str]:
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


def _thread_anchors(path: str, ctx: _Ctx) -> list[str]:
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
    ctx: _Ctx, kind: str, parts: list[Part], anchors: list[str], date: str, **extra: Any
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
        prerank=strength * _log2_reach(best),
        **extra,
    )


def _thread_candidates(pr: PullRequest, ctx: _Ctx) -> list[Candidate]:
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
        bot_opener = _is_bot(opener)
        kind = "reply" if bot_opener else "thread"
        parts: list[Part] = []
        for i, c in enumerate(comments):
            if not isinstance(c, dict):
                continue
            raw = c.get("body")
            author = c.get("author") or ""
            if i == 0 and bot_opener:
                text = _clean_one(raw, ctx.logins)
                if text:
                    parts.append(Part("bot", _clip(text, BOT_PART_MAX), False))
                continue
            if not _trusted(c):
                ctx.stats.drop(kind, "untrusted_comment")
                continue
            if isinstance(raw, str) and _is_machine_text(raw):
                ctx.stats.drop(kind, "machine_text")
                continue
            text = _clean_one(raw, ctx.logins)
            if not text:
                continue
            by_author = bool(pr.author) and author.lower() == pr.author.lower()
            quotable = len(text) >= THREAD_MIN and (kind == "reply" or not by_author)
            parts.append(Part("author" if by_author else "reviewer", text, quotable))
        parts = fit_parts(parts, TEXT_MAX)
        if not any(p.quotable for p in parts):
            ctx.stats.drop(kind, "no_quotable_comment")
            continue
        path = t.get("path") or ""
        anchors = _thread_anchors(path, ctx)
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
                ref=f"#{pr.number}",
                refs=[f"#{pr.number}"],
                path=ctx.resolve(path) or path or None,
                fingerprints=[
                    f"thread:{pr.number}:{path}:{t.get('original_line') or '-'}"
                    f":{opener.get('created_at')}"
                ],
                anchor_lines=list(anchor["lines"])
                if anchor and anchor.get("lines")
                else None,
            )
        )
    return out


def _comment_candidates(
    pr: PullRequest, anchors: list[str], ctx: _Ctx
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
        if not _trusted(entry) or _is_bot(entry):
            ctx.stats.drop("comment", "untrusted")
            continue
        if pr.author and author.lower() == pr.author.lower():
            continue
        raw = entry.get("body")
        if isinstance(raw, str) and _is_machine_text(raw):
            ctx.stats.drop("comment", "machine_text")
            continue
        text = _clean_one(raw, ctx.logins)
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
                ref=f"#{pr.number}",
                refs=[f"#{pr.number}"],
                fingerprints=[f"{tag}:{pr.number}:{entry.get(stamp)}"],
            )
        )
    return out


def _pr_candidate(pr: PullRequest, anchors: list[str], ctx: _Ctx) -> Candidate | None:
    """The ``pr`` candidate of one merged PR: its rule-word pieces, at most 800 characters."""
    if pr.author_trusted != 1:
        ctx.stats.drop("pr", "untrusted_author")
        return None
    text = scrub(cut_coderabbit(pr.body or ""), ctx.logins)
    kept = []
    for piece in _split_pieces(text):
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
        ref=f"#{pr.number}",
        refs=[f"#{pr.number}"],
        fingerprints=fps,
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


def _revert_text(raw: str, ctx: _Ctx) -> str:
    """The reason text of a revert: scrubbed, boilerplate phrases removed, one line."""
    return _clean_thread_comment(strip_revert_boilerplate(scrub(raw, ctx.logins)))


def _commit_candidates(
    commits: Sequence[Commit], pr_merge_shas: set[str], ctx: _Ctx
) -> list[Candidate]:
    """``revert`` and ``fix`` candidates from default-branch commits."""
    out: list[Candidate] = []
    for c in commits:
        is_revert = bool(
            _REVERT_SUBJECT_RE.match(c.subject or "")
            or _REVERT_BODY_RE.search(c.body or "")
        )
        is_fix = not is_revert and bool(_FIX_RE.match(c.subject or ""))
        if not (is_revert or is_fix):
            continue
        kind = "revert" if is_revert else "fix"
        if "[bot]" in (c.author_name or "").lower():
            ctx.stats.drop(kind, "bot_author")
            continue
        linked = ctx.index.linked(c.sha)
        if any(p.author_trusted != 1 for p in linked):
            ctx.stats.drop(kind, "untrusted_pr")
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
        raw = cut_coderabbit(c.body or "")
        if is_fix:
            if len(_jl(c.parent_shas)) > 1:
                ctx.stats.drop(kind, "merge_commit")
                continue
            if c.files_changed > FIX_MAX_FILES:
                ctx.stats.drop(kind, "too_many_files")
                continue
            if c.sha in pr_merge_shas:
                ctx.stats.drop(kind, "squash_of_pr_candidate")
                continue
            if len(_clean_one(raw, ctx.logins)) < FIX_BODY_MIN:
                ctx.stats.drop(kind, "body_short")
                continue
            text = _clean_one(f"{c.subject}\n{raw}", ctx.logins)
        else:
            text = _revert_text(raw, ctx)
            if len(text) < THREAD_MIN:
                for pr in linked:
                    if pr.author_trusted != 1:
                        continue
                    text = _revert_text(cut_coderabbit(pr.body or ""), ctx)
                    if len(text) >= THREAD_MIN:
                        break
            if len(text) < THREAD_MIN:
                ctx.stats.drop(kind, "no_reason")
                continue
        anchors = _file_anchors(_commit_paths(ctx.session, c.sha), ctx)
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
                ref=c.sha,
                refs=[c.sha, *(f"#{p.number}" for p in linked)],
                fingerprints=fps,
            )
        )
    return out


def _doc_paths(session: Session, tree: HeadTree) -> list[str]:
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


def _doc_candidates(ctx: _Ctx, paths: Iterable[str]) -> list[Candidate]:
    """``doc`` candidates: sections with a rule word, read through ``read_blob``."""
    out: list[Candidate] = []
    for path in paths:
        text = read_blob(ctx.git, path, DOC_READ_BYTES)
        if text is None:
            ctx.stats.drop("doc", "unreadable")
            continue
        text = scrub(text, ctx.logins)
        for section in _split_sections(text):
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
                    path=path,
                    fingerprints=[f"doc:{path}:{digest}"],
                )
            )
    return out


def _rank(cands: list[Candidate]) -> None:
    """Sort in place: pre-rank high to low, newest first on a tie."""
    cands.sort(key=lambda c: c.date, reverse=True)
    cands.sort(key=lambda c: -c.prerank)


def collect(
    session: Session,
    git: Repository,
    *,
    used: Collection[str] = (),
    read: Collection[str] = (),
    config: Config | None = None,
) -> Candidates:
    """Stage 1: every candidate of the project, ranked by pre-rank.

    Only default-branch commits, merged pull requests and git objects at
    ``HEAD`` are read. A candidate whose fingerprint is in ``used`` or in
    ``read`` is skipped; both filters run after the squash-commit rule of a
    ``pr`` candidate.

    Parameters
    ----------
    session : Session
        A session on the project's WhyGraph database.
    git : Repository
        The project's repository.
    used : collection of str
        Fingerprints of sources that became a suggested note.
    read : collection of str
        Fingerprints of sources an earlier run already sent.
    config : Config, optional
        The bound config when omitted.

    Returns
    -------
    Candidates
        The ranked candidates and what stages 2 to 5 need.
    """
    tree = build_head_tree(git)
    index = build_index(session, tree, config)
    stats = Stats()
    ctx = _Ctx(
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
        out.extend(_thread_candidates(pr, ctx))
        anchors = _file_anchors(_jl(pr.files), ctx)
        out.extend(_comment_candidates(pr, anchors, ctx))
        cand = _pr_candidate(pr, anchors, ctx)
        if cand is not None:
            pr_cands.append(cand)
    out.extend(pr_cands)
    merge_shas = {
        fp.removeprefix("commit:")
        for c in pr_cands
        for fp in c.fingerprints
        if fp.startswith("commit:")
    }
    commits = session.exec(
        select(Commit)
        .where(col(Commit.on_default_branch) == 1)
        .order_by(col(Commit.authored_at).desc())
    ).all()
    out.extend(_commit_candidates(commits, merge_shas, ctx))
    out.extend(_doc_candidates(ctx, _doc_paths(session, tree)))

    used_set, read_set = set(used), set(read)
    kept: list[Candidate] = []
    result = Candidates(items=kept, tree=tree, index=index, stats=stats)
    for cand in out:
        fps = set(cand.fingerprints)
        if fps & used_set:
            result.skipped_used += 1
        elif fps & read_set:
            result.skipped_read += 1
        else:
            kept.append(cand)
    _rank(kept)
    return result


# --- stage 2: render and fit the budget ------------------------------------

_SIZE_TAG = "repo_data_" + "0" * 16


def render_candidate(c: Candidate, tag: str) -> str:
    """One candidate as a block of the extract message (data unfenced for ``tag``)."""
    head = f"### {c.id} | {SOURCE_WORDS[c.kind]}"
    if c.kind == "doc" and c.path:
        head += f" | {_unfence(c.path, tag)}"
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
        return len(render_candidate(c, _SIZE_TAG).encode()) + 2
    finally:
        c.id = saved


def fit_budget(cands: Sequence[Candidate]) -> list[Candidate]:
    """Fill the 96 KB budget in rank order, source by source (plan 5.4).

    What one source group leaves goes to the next. Documents take turns, one
    section each. The kept candidates get their ids (``c1``, ``c2``, ...) in
    the order they are kept.

    Parameters
    ----------
    cands : sequence of Candidate
        Candidates with a ``prerank``.

    Returns
    -------
    list of Candidate
        The candidates that fit.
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
        queues.setdefault(c.path or "", []).append(c)
    out: list[Candidate] = []
    while queues:
        for key in list(queues):
            out.append(queues[key].pop(0))
            if not queues[key]:
                del queues[key]
    return out


def extract_message(cands: Sequence[Candidate], tag: str) -> str:
    """The user message of the extract call: one instruction line, then the fenced sources."""
    data = "\n\n".join(render_candidate(c, tag) for c in cands) or "(no data)"
    return (
        f"Extract the rules that the sources in the {tag} block state.\n\n"
        f"<{tag}>\n{data}\n</{tag}>\n"
    )


# --- stage 4: verify and score ---------------------------------------------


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
    answer: Any, sent: Sequence[Candidate], tree: HeadTree, tag: str
) -> tuple[list[Rule], collections.Counter[str]]:
    """Drop every item that fails a check of plan 5.6 (the rest is not scored yet).

    Parameters
    ----------
    answer : Any
        The parsed extract answer.
    sent : sequence of Candidate
        The candidates that were sent (with ids).
    tree : HeadTree
        The files at ``HEAD``.
    tag : str
        The fence tag of the call: a quote is checked against the text the
        model saw.

    Returns
    -------
    tuple
        The rules, with provenance (``fingerprints``, ``ref``, ``refs``,
        ``path``, ``strength``, ``recurrence``) and no score, and the count of
        each drop reason.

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
    by_id = {c.id: c for c in sent}
    drops: collections.Counter[str] = collections.Counter()
    rules: list[Rule] = []
    for item in items:
        rule, reason = _check_item(item, by_id, tree, tag)
        if rule is None:
            drops[reason] += 1
            continue
        group = [by_id[i] for i in rule.from_ids]
        src = by_id[rule.quote_from]
        rule.strength = max(c.strength for c in group)
        rule.recurrence = min(
            RECURRENCE_CAP, 1 + 0.5 * (len({c.unit for c in group}) - 1)
        )
        rule.source_kind, rule.ref, rule.path = src.kind, src.ref, src.path
        rule.fingerprints = list(
            dict.fromkeys(fp for c in group for fp in c.fingerprints)
        )
        rule.refs = list(dict.fromkeys(r for c in group for r in c.refs))[:MAX_REFS]
        rules.append(rule)
    return rules, drops


def score(
    rules: Sequence[Rule], index: Index
) -> tuple[list[Rule], collections.Counter[str]]:
    """Score rules (plan 5.4): drop reach 0, best first, at most 20, ids ``r1`` ...

    ``score = strength x recurrence x log2(1 + reach of the chosen anchor)``.

    Returns
    -------
    tuple
        The scored rules and the drop counts (``reach_0``).
    """
    drops: collections.Counter[str] = collections.Counter()
    out: list[Rule] = []
    for r in rules:
        r.reach = index.reach(r.anchor)
        if r.reach == 0:
            drops["reach_0"] += 1
            continue
        r.score = r.strength * r.recurrence * _log2_reach(r.reach)
        out.append(r)
    out.sort(key=lambda r: -r.score)
    out = out[:JUDGE_RULES_MAX]
    for i, r in enumerate(out, start=1):
        r.id = f"r{i}"
    return out, drops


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
            quote=needle,
            quote_from=qfrom,
        ),
        "",
    )


# --- stage 5 inputs: instruction files, excerpts, confirmed notes ----------

_ROOT_INSTRUCTIONS = ("CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md")


def instruction_paths(tree: HeadTree, anchors: Iterable[str] = ()) -> list[str]:
    """Always-on instruction files at ``HEAD``, in the judge's order (plan 5.5).

    Files on the anchors' paths (deepest first), then the root files, then the
    rule files. ``.github/copilot-instructions.md`` is not listed: ``read_blob``
    refuses it.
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
    out += sorted(
        p
        for p in tree.files
        if (p.startswith(".claude/rules/") and p.endswith(".md"))
        or p.startswith(".cursor/rules/")
    )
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
        text = redact_purpose_text(text)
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
    """The 2 KB excerpt of plan 5.5 as ``(path, text)``, or ``None`` for "no excerpt".

    For a file anchor: around the thread's relocated line when it is found
    exactly once, else the start of the file. For a folder: the start of the
    offered file with the highest reach under it. Nothing for the project.
    """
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
            if c.kind in ("thread", "reply") and c.path == path and c.anchor_lines:
                found = anchor_positions(c.anchor_lines, lines)
                if len(found) == 1:
                    start = max(0, found[0] - 1 - 12)
                    break
    chunk = redact_purpose_text("\n".join(lines[start : start + EXCERPT_LINES]))
    chunk = chunk.encode()[:EXCERPT_BYTES].decode(errors="ignore")
    return (path, chunk) if chunk.strip() else None


def existing_notes(session: Session, anchor: str) -> list[str]:
    """Bodies of the confirmed notes on an anchor: 5 at most, 300 characters each.

    Proposed and rejected notes are never returned: no model reads a proposal.
    A team instruction is never returned either: no read that feeds a model
    returns one (plan 74).
    """
    stmt = select(ProjectNote).where(
        col(ProjectNote.status) == "confirmed",
        col(ProjectNote.kind) != INSTRUCTION_KIND,
    )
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
    """The user message of the judge call: instruction files, then the numbered rules."""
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
    sent: Sequence[Candidate],
    session: Session,
    git: Repository,
    tree: HeadTree,
    index: Index,
    tag: str,
) -> tuple[str, bool, int]:
    """Collect everything the judge call sends.

    Fills each rule's ``excerpt`` and ``had_excerpt``, and cuts excerpts from
    the lowest score up while the message is over 120 KB.

    Returns
    -------
    tuple
        The message, whether an instruction file was cut (``instructions_cut``)
        and how many instruction files were read.
    """
    by_id = {c.id: c for c in sent}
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


# --- stage 6: cap and the read set -----------------------------------------


def cap(rules: Sequence[Rule], tree: HeadTree) -> list[Rule]:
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


def read_fingerprints(sent: Sequence[Candidate], lost: Sequence[Rule]) -> list[str]:
    """The fingerprints an ``ok`` run stores as read (plan 5.7).

    All sent candidates, except those of a rule that passed the judge and lost
    only to the cap: they stay unread, so the rule can come back.

    Parameters
    ----------
    sent : sequence of Candidate
        Every candidate the extract call got.
    lost : sequence of Rule
        The rules that passed and were not proposed.

    Returns
    -------
    list of str
        Distinct fingerprints, in send order.
    """
    unread = {i for r in lost for i in r.from_ids}
    return list(
        dict.fromkeys(fp for c in sent if c.id not in unread for fp in c.fingerprints)
    )
