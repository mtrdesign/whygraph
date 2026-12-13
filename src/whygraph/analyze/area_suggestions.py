"""Suggest whole product areas with one model call (plan 78).

"Suggest with AI" in Settings > Areas. Code gathers the facts
(:func:`gather`), one model call groups them into areas (:func:`suggest`),
and code checks every returned area before a person sees it
(:func:`check`). The model may group, merge and rename directories, but
every path it returns must match a recorded file change and every label a
stored PR or issue label; anything else is **dropped, never repaired**.
Nothing is saved here: the areas fill the Settings form, and only its
**Save** writes them.

Every input is untrusted. PR titles come only from authors the forge scan
marked trusted (``pull_request.author_trusted``). Repository texts are read
from ``HEAD``'s git objects only, through
:func:`~whygraph.analyze.project_purpose.read_blob`, which also redacts them.
``CODEOWNERS`` leaves only as patterns with **team** owners; individual
users and emails are removed. Everything is sent inside a per-call random
``<repo_data_{16 hex}>`` fence.

The call never retries and is recorded in the usage ledger (task
``analyze``, subject :data:`SUBJECT`) before its answer is read.
"""

from __future__ import annotations

import json
import re
import secrets
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_
from sqlmodel import Session, col, select

from whygraph.chat.areas import (
    SUGGEST_DAYS,
    SUGGEST_MAX,
    SUGGEST_MAX_DEPTH,
    directory_commit_counts,
    label_shares,
    label_skipped,
    path_in_area,
    path_predicates,
    pr_label_files,
    suggest_areas,
)
from whygraph.core.config import (
    AREA_NAME_RE,
    MAX_AREA_DESCRIPTION,
    MAX_AREA_LABEL_CHARS,
    MAX_AREA_LABELS,
    MAX_AREA_PATH_CHARS,
    MAX_AREA_PATHS,
    RESERVED_AREA_NAMES,
    AreaConfig,
    Config,
    area_errors,
)
from whygraph.core.usage import record_usage
from whygraph.core.utils import LIKE_ESCAPE_CHAR
from whygraph.db.models import CommitFileChange, Issue, PullRequest
from whygraph.services.git import Repository
from whygraph.services.llm import (
    CompletionRequest,
    CompletionResponse,
    LlmClientFactory,
)

from .exceptions import AnalyzeError
from .note_candidates import SuggestInvalid, parse_json_answer
from .project_purpose import (
    _READABLE_MODES,
    BODY_MAX_CHARS,
    _read_entry,
    _reduce_cargo,
    _reduce_package_json,
    read_blob,
    redact_purpose_text,
)

KB = 1024

PROMPT_VERSION = 1
"""Raise it when the prompt changes; the audit event carries it."""

SUBJECT = "area-suggestions"
"""The usage ledger's ``subject`` of the call (task ``analyze``)."""

INPUT_MAX_BYTES = 48 * KB
"""The most bytes of the fenced data (compact JSON) one call sends."""

MAX_DIRECTORIES = 60
"""The most directories sent, busiest first."""

TITLES_PER_DIRECTORY = 5
"""The most trusted PR titles sent per directory, newest first."""

TITLE_MAX_CHARS = 200
"""The most characters of one PR title."""

TEXT_PER_DIRECTORY_BYTES = 1 * KB
"""The most bytes of the one repository text sent per directory."""

TEXT_READ_BYTES = 4 * KB
"""The most bytes read of a per-directory file (badges and headings come first)."""

MAX_LABELS = 100
"""The most labels sent, most PRs first."""

DIRECTORIES_PER_LABEL = 3
"""The directories with the highest share sent per label."""

LABELER_MAX_BYTES = 4 * KB
"""The most bytes of ``.github/labeler.yml`` sent."""

LABELER_PATHS = (".github/labeler.yml", ".github/labeler.yaml")
"""Where ``actions/labeler`` keeps its path-to-label rules."""

CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
"""Where GitHub looks for ``CODEOWNERS``; the first one present is read."""

CODEOWNERS_MAX_BYTES = 8 * KB
"""The most bytes of ``CODEOWNERS`` read."""

CODEOWNERS_MAX_LINES = 200
"""The most team-owned ``CODEOWNERS`` lines sent."""

MAX_SUGGESTED = SUGGEST_MAX
"""The most areas one run returns."""

TIMEOUT_MIN_SEC = 300
"""The shortest timeout of the call."""

ANTHROPIC_MAX_TOKENS = 32_000
"""The output limit for Anthropic, whose adapter stops at 4,096 when none is set."""

_TRUNCATED = frozenset({"length", "max_tokens"})
_TEAM = re.compile(r"@[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DOCSTRING = re.compile(
    r"\A\s*(?:#[^\n]*\n\s*)*[rRuU]?(\"\"\"|''')(.*?)(?:\1|\Z)", re.DOTALL
)
_MD_NOISE = re.compile(r"^\s*(?:#|!\[|\[!|<|=+\s*$|-{3,}\s*$|```)")


class AreaSuggestInvalid(SuggestInvalid):
    """The answer cannot be used: cut, not JSON, or the wrong shape at the top.

    Raised after the call was recorded; the run fails and is never retried.

    Attributes
    ----------
    error_code : str
        Always ``"area_suggest_invalid"``.
    tokens_in, tokens_out : int or None
        What the call cost.
    """

    error_code = "area_suggest_invalid"


class AreaSuggestNoInput(AnalyzeError):
    """There is nothing to suggest from: no recent commit touches a directory.

    Attributes
    ----------
    error_code : str
        Always ``"area_suggest_no_input"``.
    """

    error_code = "area_suggest_no_input"


@dataclass
class AreaInputs:
    """Everything one call may see, already redacted and cut.

    Attributes
    ----------
    directories : list of dict
        ``{"path", "commits", "titles"?, "text"?}``, busiest first.
    tree : list of dict
        The tree suggestions (``name``, ``paths``, ``labels``).
    labels : list of dict
        ``{"label", "prs", "directories": [{"path", "share"}]}``.
    labeler : str or None
        ``.github/labeler.yml`` as redacted raw text.
    codeowners : list of str
        ``"<pattern> @org/team ..."`` lines.
    purpose : str or None
        The confirmed project-purpose note's body.
    existing : list of dict
        The configured areas (``name``, ``paths``), not to be repeated.
    input_bytes : int
        UTF-8 bytes of :meth:`payload` as compact JSON, at most
        :data:`INPUT_MAX_BYTES`.
    """

    directories: list[dict]
    tree: list[dict]
    labels: list[dict]
    labeler: str | None
    codeowners: list[str]
    purpose: str | None
    existing: list[dict]
    input_bytes: int = 0

    def payload(self) -> dict:
        """The data block's JSON object (empty parts left out)."""
        body: dict[str, Any] = {}
        if self.purpose:
            body["project_purpose"] = self.purpose
        body["existing_areas"] = self.existing
        body["directories"] = self.directories
        body["tree_suggestion"] = self.tree
        if self.labels:
            body["pr_labels"] = self.labels
        if self.labeler:
            body["labeler_yml"] = self.labeler
        if self.codeowners:
            body["codeowners_team_lines"] = self.codeowners
        return body


@dataclass(frozen=True)
class AreaSuggestion:
    """What :func:`suggest` returns: the answer's area items, not yet checked."""

    areas: list[Any]
    provider: str
    model: str
    tokens_in: int | None
    tokens_out: int | None


@dataclass
class CheckedAreas:
    """What :func:`check` returns.

    Attributes
    ----------
    areas : list of dict
        ``{"name", "paths", "labels", "description"}``, each valid under
        :func:`~whygraph.core.config.area_errors`; at most
        :data:`MAX_SUGGESTED`.
    dropped : dict
        ``{"areas", "paths", "labels", "descriptions"}`` counts.
    """

    areas: list[dict] = field(default_factory=list)
    dropped: dict[str, int] = field(
        default_factory=lambda: {"areas": 0, "paths": 0, "labels": 0, "descriptions": 0}
    )


class _Answer(BaseModel):
    """The answer's top level; a failure fails the run."""

    model_config = ConfigDict(extra="ignore", strict=True)
    areas: list[Any] = Field(max_length=50)


class _Area(BaseModel):
    """One returned area; a failure drops it and counts it."""

    model_config = ConfigDict(extra="ignore", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)
    paths: list[str] = Field(min_length=1, max_length=50)
    labels: list[str] = Field(default_factory=list, max_length=50)


# --- gather --------------------------------------------------------------------


def _str_list(raw: str | None) -> list[str]:
    """The strings of a stored JSON list (``[]`` for anything else)."""
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()]


def _one_line(text: str, limit: int) -> str:
    """``text`` on one line (control characters become spaces), cut at ``limit``."""
    return " ".join(_CONTROL.sub(" ", text).split())[:limit]


def _under(directory: str, path: str) -> bool:
    """Whether ``path`` lies under ``directory`` (which ends in ``/``)."""
    return path.startswith(directory)


def _first_paragraph(text: str) -> str:
    """The first prose paragraph of a Markdown text (headings, badges, HTML skipped)."""
    for block in re.split(r"\n\s*\n", text):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if lines and not _MD_NOISE.match(lines[0]):
            return " ".join(ln.strip() for ln in lines)
    return ""


def _docstring(text: str) -> str:
    """The first paragraph of a Python module's docstring."""
    m = _DOCSTRING.match(text)
    return _first_paragraph(m.group(2)) if m else ""


def _go_doc(text: str) -> str:
    """The ``// Package ...`` comment above a Go ``package`` clause."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("package "):
            break
        if line.startswith("//go:") or line.startswith("// +build"):
            continue
        if line.startswith("//"):
            lines.append(line[2:].strip())
        elif not line:
            if lines and lines[-1]:
                lines.append("")
        else:
            lines = []
    return _first_paragraph("\n".join(lines))


def _manifest_line(text: str) -> str:
    """The ``name`` and ``description`` lines of a reduced manifest."""
    keep = [ln for ln in text.splitlines() if ln.startswith(("name:", "description:"))]
    return "; ".join(keep) if any(k.startswith("description:") for k in keep) else ""


_DIRECTORY_TEXTS = (
    ("README.md", _first_paragraph),
    ("__init__.py", _docstring),
    ("package.json", lambda t: _manifest_line(_reduce_package_json(t))),
    ("Cargo.toml", lambda t: _manifest_line(_reduce_cargo(t))),
    ("doc.go", _go_doc),
)
"""Per-directory files tried in order, with what is taken from each."""


def _directory_text(git: Repository, head: str, directory: str) -> str | None:
    """The first per-directory text found under ``directory`` at ``head``."""
    for name, take in _DIRECTORY_TEXTS:
        raw = read_blob(git, f"{directory}{name}", TEXT_READ_BYTES, ref=head)
        if raw is None:
            continue
        try:
            text = take(raw)
        except (ValueError, TypeError, KeyError):
            continue
        text = _one_line(redact_purpose_text(text), TEXT_PER_DIRECTORY_BYTES)
        cut = text.encode("utf-8")[:TEXT_PER_DIRECTORY_BYTES]
        text = cut.decode("utf-8", errors="ignore").strip()
        if text:
            return text
    return None


_MAINTAINER_FILES = frozenset((*LABELER_PATHS, *CODEOWNERS_PATHS))


def _read_maintainer_file(
    git: Repository, rel: str, max_bytes: int, head: str
) -> str | None:
    """Read one of :data:`LABELER_PATHS` / :data:`CODEOWNERS_PATHS`, redacted.

    :func:`~whygraph.analyze.project_purpose.read_blob` denies every
    ``.git*`` name, ``.github/`` included, so these exact paths get this
    reader. Its rules are ``read_blob``'s otherwise: ``HEAD``'s git objects
    only, a regular blob only (a link or a submodule is skipped), at most
    ``max_bytes``, :func:`~whygraph.analyze.project_purpose.redact_purpose_text`.
    """
    if rel not in _MAINTAINER_FILES:
        return None
    for entry in git.tree_entries(head, rel):
        if entry.name == rel and entry.type == "blob" and entry.mode in _READABLE_MODES:
            text = _read_entry(git, entry, max_bytes)
            return None if text is None else redact_purpose_text(text)
    return None


def _labeler(git: Repository, head: str) -> str | None:
    """``.github/labeler.yml`` as redacted raw text (never parsed)."""
    for rel in LABELER_PATHS:
        text = _read_maintainer_file(git, rel, LABELER_MAX_BYTES, head)
        if text and text.strip():
            return text.strip()
    return None


def codeowners_team_lines(text: str) -> list[str]:
    """The ``CODEOWNERS`` lines with a team owner, reduced to pattern and teams.

    Comments and blank lines are skipped. A line is kept only when one of
    its owners is a team (``@org/team``); every ``@user`` owner and email is
    dropped.

    Parameters
    ----------
    text : str
        The file's text.

    Returns
    -------
    list of str
        ``"<pattern> @org/team ..."``, at most :data:`CODEOWNERS_MAX_LINES`.
    """
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        pattern, *owners = line.split()
        teams = [o for o in owners if _TEAM.fullmatch(o)]
        if not teams or len(pattern) > MAX_AREA_PATH_CHARS:
            continue
        out.append(" ".join([pattern, *teams]))
        if len(out) >= CODEOWNERS_MAX_LINES:
            break
    return out


def _codeowners(git: Repository, head: str) -> list[str]:
    for rel in CODEOWNERS_PATHS:
        text = _read_maintainer_file(git, rel, CODEOWNERS_MAX_BYTES, head)
        if text is not None:
            return codeowners_team_lines(text)
    return []


def _trusted_titles(session: Session, directories: list[str]) -> dict[str, list[str]]:
    """Newest-first titles of trusted authors' PRs per directory."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=SUGGEST_DAYS)).isoformat()
    rows = session.exec(
        select(PullRequest.title, PullRequest.files)
        .where(col(PullRequest.author_trusted) == 1)
        .where(col(PullRequest.created_at) >= cutoff)
        .order_by(col(PullRequest.created_at).desc())
    ).all()
    titles: dict[str, list[str]] = {d: [] for d in directories}
    for title, raw_files in rows:
        paths = _str_list(raw_files)
        text = _one_line(redact_purpose_text(title or ""), TITLE_MAX_CHARS)
        if not paths or not text:
            continue
        for d in directories:
            if len(titles[d]) < TITLES_PER_DIRECTORY and any(
                _under(d, p) for p in paths
            ):
                titles[d].append(text)
    return titles


def _label_rows(session: Session, directories: list[str]) -> list[dict]:
    """Per label: its PR count and the directories holding most of its PRs."""
    shares = label_shares(pr_label_files(session), [(d, [d]) for d in directories])
    rows = []
    for label, (count, by_dir) in shares.items():
        if len(label) > MAX_AREA_LABEL_CHARS:
            continue
        top = sorted(by_dir.items(), key=lambda kv: (-kv[1], kv[0]))
        rows.append(
            {
                "label": label,
                "prs": count,
                "directories": [
                    {"path": d, "share": round(s, 2)}
                    for d, s in top[:DIRECTORIES_PER_LABEL]
                    if s > 0
                ],
            }
        )
    rows.sort(key=lambda r: (-r["prs"], r["label"].lower()))
    return rows[:MAX_LABELS]


def _size(inputs: AreaInputs) -> int:
    return len(
        json.dumps(inputs.payload(), ensure_ascii=False, separators=(",", ":")).encode()
    )


def _fit(inputs: AreaInputs, limit: int) -> AreaInputs:
    """Cut ``inputs`` to ``limit`` bytes in the plan's order (the purpose note stays).

    Per-directory texts go first, then titles (each from the least busy
    directory up), then ``CODEOWNERS`` lines, then ``labeler.yml``, then
    labels and directories from the tail.
    """
    for key in ("text", "titles"):
        for entry in reversed(inputs.directories):
            if _size(inputs) <= limit:
                break
            entry.pop(key, None)
    while inputs.codeowners and _size(inputs) > limit:
        inputs.codeowners.pop()
    if inputs.labeler and _size(inputs) > limit:
        inputs.labeler = None
    while inputs.labels and _size(inputs) > limit:
        inputs.labels.pop()
    while len(inputs.directories) > 1 and _size(inputs) > limit:
        inputs.directories.pop()
    inputs.input_bytes = _size(inputs)
    return inputs


def gather(
    session: Session,
    git: Repository,
    *,
    existing: Sequence[AreaConfig] = (),
    purpose: str | None = None,
) -> AreaInputs:
    """Gather every input of one call (plan 78 section 4.3).

    Directories are the :data:`MAX_DIRECTORIES` busiest (by distinct
    commits over :data:`~whygraph.chat.areas.SUGGEST_DAYS`, at most
    :data:`~whygraph.chat.areas.SUGGEST_MAX_DEPTH` deep), each with up to
    :data:`TITLES_PER_DIRECTORY` trusted PR titles and one repository text.
    Then the tree suggestion, the PR label counts, ``labeler.yml``, the
    team lines of ``CODEOWNERS``, the purpose note and the existing areas.
    The whole is cut to :data:`INPUT_MAX_BYTES` (:func:`_fit`). The working
    tree is never read.

    Parameters
    ----------
    session : sqlmodel.Session
        An open session on the project's WhyGraph database.
    git : Repository
        The project's repository.
    existing : sequence of AreaConfig, optional
        The configured areas.
    purpose : str, optional
        The **confirmed** project-purpose note's body; a pending proposal
        must never be passed. Cut at
        :data:`~whygraph.analyze.project_purpose.BODY_MAX_CHARS`.

    Returns
    -------
    AreaInputs
        Redacted, cut inputs.

    Raises
    ------
    AreaSuggestNoInput
        No recent commit touches a directory.
    whygraph.services.git.GitError
        If ``git`` fails.
    """
    counts = directory_commit_counts(session)
    ranked = sorted(
        (
            (key, len(shas))
            for key, shas in counts.items()
            if len(key) <= SUGGEST_MAX_DEPTH
        ),
        key=lambda item: (-item[1], item[0]),
    )[:MAX_DIRECTORIES]
    if not ranked:
        raise AreaSuggestNoInput("no recent commit touches a directory")
    paths = ["/".join(key) + "/" for key, _ in ranked]
    titles = _trusted_titles(session, paths)
    head = git.head_commit()
    directories: list[dict] = []
    for path, (_, count) in zip(paths, ranked, strict=True):
        entry: dict[str, Any] = {"path": path, "commits": count}
        if titles[path]:
            entry["titles"] = titles[path]
        text = _directory_text(git, head, path) if head else None
        if text:
            entry["text"] = text
        directories.append(entry)
    tree = [
        {"name": s["name"], "paths": s["paths"], "labels": s["labels"]}
        for s in suggest_areas(session)
    ]
    inputs = AreaInputs(
        directories=directories,
        tree=tree,
        labels=_label_rows(session, paths),
        labeler=_labeler(git, head) if head else None,
        codeowners=_codeowners(git, head) if head else [],
        purpose=_one_line(purpose, BODY_MAX_CHARS) if purpose else None,
        existing=[{"name": a.name, "paths": list(a.paths)} for a in existing],
    )
    return _fit(inputs, INPUT_MAX_BYTES)


# --- the call --------------------------------------------------------------------


def _new_tag() -> str:
    """A fence tag no repository text can know."""
    return f"repo_data_{secrets.token_hex(8)}"


def _prompt() -> str:
    folder = files("whygraph.analyze") / "prompts" / "area_suggestions" / "default"
    return (folder / "suggest.md").read_text(encoding="utf-8").strip()


def message(inputs: AreaInputs, tag: str) -> str:
    """The user message: one instruction line, then the fenced JSON data."""
    data = json.dumps(inputs.payload(), ensure_ascii=False, separators=(",", ":"))
    return (
        f"Suggest product areas from the data in the {tag} block.\n\n"
        f"<{tag}>\n{data}\n</{tag}>\n"
    )


def _ask(
    text: str,
    config: Config,
    provider: str,
    model: str,
    factory: LlmClientFactory | None,
) -> tuple[CompletionResponse, str, str]:
    """One call on the chosen model, recorded as soon as it returns."""
    factory = factory if factory is not None else LlmClientFactory()
    client = factory.make(provider, model=model)
    client.preflight()
    request = CompletionRequest.of(
        text,
        system=_prompt(),
        timeout_sec=max(config.timeout_for("analyze") or 0, TIMEOUT_MIN_SEC),
        max_retries=0,
        max_tokens=ANTHROPIC_MAX_TOKENS if client.provider == "anthropic" else None,
    )
    started = time.monotonic()
    response = client.complete(request)
    record_usage(
        "analyze",
        response,
        provider=client.provider,
        model_requested=client.model,
        subject=SUBJECT,
        started=started,
    )
    return response, client.provider, client.model


def suggest(
    inputs: AreaInputs,
    *,
    config: Config,
    provider: str,
    model: str,
    factory: LlmClientFactory | None = None,
) -> AreaSuggestion:
    """Make the one call and check the answer's top-level shape.

    Parameters
    ----------
    inputs : AreaInputs
        From :func:`gather`.
    config : Config
        The project's configuration (the timeout of ``analyze``).
    provider, model : str
        The provider and model the user chose; already validated.
    factory : LlmClientFactory, optional
        Resolves the provider into a client; tests inject one.

    Returns
    -------
    AreaSuggestion
        The answer's area items, unchecked, and the call's tokens.

    Raises
    ------
    AreaSuggestInvalid
        The answer was cut, is not JSON or has the wrong top-level shape.
        It carries the call's tokens.
    whygraph.services.llm.LlmError
        The provider is unknown, its preflight fails or the call fails
        (nothing is recorded then).
    """
    response, used_provider, used_model = _ask(
        message(inputs, _new_tag()), config, provider, model, factory
    )
    try:
        if response.finish_reason in _TRUNCATED:
            raise AreaSuggestInvalid("the answer was cut at the token limit")
        try:
            raw = parse_json_answer(response.text)[0]
        except SuggestInvalid as exc:
            raise AreaSuggestInvalid(str(exc)) from exc
        try:
            answer = _Answer.model_validate(raw)
        except ValidationError as exc:
            raise AreaSuggestInvalid("the answer has the wrong shape") from exc
    except AreaSuggestInvalid as exc:
        exc.tokens_in, exc.tokens_out = response.input_tokens, response.output_tokens
        raise
    return AreaSuggestion(
        areas=answer.areas,
        provider=used_provider,
        model=used_model,
        tokens_in=response.input_tokens,
        tokens_out=response.output_tokens,
    )


# --- check -----------------------------------------------------------------------


def _normalize_name(name: str) -> str:
    return re.sub(r"[\s_]+", "-", name.strip().lower())


def _clean_path(path: str) -> str | None:
    """``path`` stripped of ``./``; ``None`` when it cannot be an area path."""
    path = path.strip().removeprefix("./")
    if (
        not path
        or path in {"/", "."}
        or len(path) > MAX_AREA_PATH_CHARS
        or _CONTROL.search(path)
        or path.startswith("/")
        or any(part == ".." for part in path.split("/"))
    ):
        return None
    return path


def _path_recorded(session: Session, path: str) -> bool:
    """Whether ``path`` matches a recorded file change (``path_predicates`` rule)."""
    probe = AreaConfig(name="probe", description="", paths=(path,))
    clauses = []
    for pattern, exact in path_predicates(probe):
        clauses.append(
            col(CommitFileChange.path).like(pattern, escape=LIKE_ESCAPE_CHAR)
        )
        if exact is not None:
            clauses.append(col(CommitFileChange.path) == exact)
    if not clauses:
        return False
    found = session.exec(
        select(CommitFileChange.path).where(or_(*clauses)).limit(1)
    ).first()
    return found is not None


def _uncovered(paths: list[str]) -> list[str]:
    """``paths`` without one another path of the list already covers (order kept)."""
    probes = {
        path: AreaConfig(name="probe", description="", paths=(path,)) for path in paths
    }
    return [
        path
        for path in paths
        if not any(
            other != path and path_in_area(probes[other], path) for other in paths
        )
    ]


def stored_labels(session: Session) -> dict[str, str]:
    """Every label stored on a PR or issue, lowercased to its stored spelling.

    Parameters
    ----------
    session : sqlmodel.Session
        An open session on the project's WhyGraph database.

    Returns
    -------
    dict
        ``{lowercased label: first stored spelling}``.
    """
    known: dict[str, str] = {}
    for model in (PullRequest, Issue):
        for raw in session.exec(select(model.labels)).all():
            for label in _str_list(raw):
                known.setdefault(label.strip().lower(), label.strip())
    return known


def _description(text: str) -> str | None:
    """A one-line description cut on a word boundary; ``None`` when it is refused."""
    if any(
        unicodedata.category(c) in {"Cc", "Cf", "Co", "Cs"}
        for c in text
        if c not in "\n\t\r"
    ):
        return None
    line = " ".join(text.split())
    if "://" in line or "<" in line or "`" in line:
        return None
    if len(line) > MAX_AREA_DESCRIPTION:
        cut = line[: MAX_AREA_DESCRIPTION + 1]
        line = cut.rsplit(" ", 1)[0] if " " in cut else cut[:MAX_AREA_DESCRIPTION]
        line = line.rstrip(" ,;:-")[:MAX_AREA_DESCRIPTION]
    return line


def check(
    suggestion: AreaSuggestion | Sequence[Any],
    session: Session,
    *,
    existing: Sequence[str] = (),
) -> CheckedAreas:
    """Check every returned area; drop what fails, never repair it.

    Each item must pass the :class:`_Area` shape. Its name is lowercased
    (spaces and ``_`` become ``-``) and must be a valid, unreserved, new
    area name. Every path must match a recorded file change by the
    :func:`~whygraph.chat.areas.path_predicates` rule; a path another path
    of the same area already covers is removed without being counted as
    dropped (overlap between two areas stays). Every label must be a label
    stored on a PR or issue (the stored spelling is returned) that is not
    :func:`~whygraph.chat.areas.label_skipped`. A description with a
    control or invisible character, ``://``, ``<`` or a backtick becomes
    ``""``; a long one is cut on a word boundary. An area with no path left,
    or one that fails :func:`~whygraph.core.config.area_errors`, is dropped;
    at most :data:`MAX_SUGGESTED` are kept.

    Parameters
    ----------
    suggestion : AreaSuggestion or sequence
        The answer from :func:`suggest`, or its ``areas`` items.
    session : sqlmodel.Session
        An open session on the project's WhyGraph database.
    existing : sequence of str, optional
        Names already configured (or in the form); never returned.

    Returns
    -------
    CheckedAreas
        The kept areas and the dropped counts.
    """
    items = (
        suggestion.areas if isinstance(suggestion, AreaSuggestion) else list(suggestion)
    )
    out = CheckedAreas()
    dropped = out.dropped
    taken = {n.strip().lower() for n in existing}
    labels_known = stored_labels(session)
    path_seen: dict[str, bool] = {}
    for item in items:
        try:
            area = _Area.model_validate(item)
        except ValidationError:
            dropped["areas"] += 1
            continue
        name = _normalize_name(area.name)
        if not AREA_NAME_RE.match(name) or name in RESERVED_AREA_NAMES or name in taken:
            dropped["areas"] += 1
            continue
        found: list[str] = []
        for raw in area.paths:
            path = _clean_path(raw)
            if path is None:
                dropped["paths"] += 1
                continue
            if path in found:
                continue
            if path not in path_seen:
                path_seen[path] = _path_recorded(session, path)
            if not path_seen[path]:
                dropped["paths"] += 1
                continue
            found.append(path)
        paths = _uncovered(found)
        dropped["paths"] += max(0, len(paths) - MAX_AREA_PATHS)
        paths = paths[:MAX_AREA_PATHS]
        if not paths:
            dropped["areas"] += 1
            continue
        labels: list[str] = []
        for raw in area.labels:
            stored = labels_known.get(raw.strip().lower())
            if (
                stored is None
                or label_skipped(stored)
                or len(stored) > MAX_AREA_LABEL_CHARS
                or len(labels) >= MAX_AREA_LABELS
            ):
                dropped["labels"] += 1
                continue
            if stored not in labels:
                labels.append(stored)
        description = _description(area.description)
        if description is None:
            dropped["descriptions"] += 1
            description = ""
        body = {"description": description, "paths": paths, "labels": labels}
        if area_errors(name, body) or len(out.areas) >= MAX_SUGGESTED:
            dropped["areas"] += 1
            continue
        taken.add(name)
        out.areas.append({"name": name, **body})
    return out
