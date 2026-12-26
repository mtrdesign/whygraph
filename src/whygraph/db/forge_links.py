"""The link tables derived from stored forge rows (plan 85, sections 5.1, 5.2).

``pr_commit`` holds one row for each ``(pull request, SHA, role)``, so the
question "which pull requests contain this commit" is an indexed lookup.
``forge_mention`` holds one row for each pull request or issue number that the
text of a pull request, an issue or a commit names.

Both tables are **derived data**: :func:`rebuild_pr_commits` and
:func:`rebuild_mentions` build them again from the stored rows. The module
imports no model class, because a migration calls it and a later release can
add columns to the models that an older database does not have yet.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from typing import Any

_INSERT = "INSERT INTO pr_commit (pr_number, sha, role) VALUES (?, ?, ?)"
_DELETE_PR = "DELETE FROM pr_commit WHERE pr_number = ?"
_SELECT_PRS = (
    "SELECT number, commit_titles, merge_commit_sha, head_sha FROM pull_request "
    "WHERE number > ? ORDER BY number LIMIT ?"
)
_REBUILD_CHUNK = 500

MAX_MENTION_TEXT = 20_000
"""How many characters of one text are read for mentions."""
MAX_MENTIONS = 50
"""The most numbers one source mentions."""
_TICKS = re.compile(r"`+")
_URL = re.compile(r"https?://\S+")
_HASH = re.compile(r"(?<![\w&/#.\-])#([1-9]\d{0,8})(?!\w)(?!-\w)", re.ASCII)

_INSERT_MENTION = (
    "INSERT OR IGNORE INTO forge_mention (src_kind, src_ref, dst_number) "
    "VALUES (?, ?, ?)"
)
_DELETE_MENTIONS = "DELETE FROM forge_mention WHERE src_kind = ? AND src_ref = ?"
_SELECT_REPOS = (
    "SELECT repo FROM forge_crawl_state WHERE kind IN ('pull_request', 'issue') "
    "ORDER BY CASE kind WHEN 'pull_request' THEN 0 ELSE 1 END"
)
_SELECT_PR_TEXTS = (
    "SELECT number, body, comments, review_summaries, review_threads "
    "FROM pull_request WHERE number > ? ORDER BY number LIMIT ?"
)
_SELECT_ISSUE_TEXTS = (
    "SELECT number, body, comments FROM issue WHERE number > ? ORDER BY number LIMIT ?"
)
_SELECT_COMMIT_TEXTS = (
    'SELECT sha, subject, body FROM "commit" WHERE sha > ? ORDER BY sha LIMIT ?'
)


def pr_commit_rows(
    *, commit_titles: Any, merge_commit_sha: Any, head_sha: Any
) -> list[tuple[str, str]]:
    """The ``(sha, role)`` pairs of one pull request.

    Parameters
    ----------
    commit_titles
        The row's JSON column, as stored text. Text that is not a JSON list,
        and an entry without a string ``oid``, give no pair.
    merge_commit_sha, head_sha
        The row's columns. An empty or missing SHA gives no pair.

    Returns
    -------
    list of tuple of (str, str)
        One ``commit`` pair for each SHA ``commit_titles`` lists (once, also
        when it is listed twice), then the ``merge`` and ``head`` pairs. One
        SHA can have more than one role.
    """
    entries: Any = []
    if isinstance(commit_titles, str) and commit_titles:
        try:
            entries = json.loads(commit_titles)
        except ValueError:
            pass
    if not isinstance(entries, list):
        entries = []
    listed = [entry.get("oid") for entry in entries if isinstance(entry, dict)]
    pairs = [(sha, "commit") for sha in listed]
    pairs += [(merge_commit_sha, "merge"), (head_sha, "head")]
    return list(
        dict.fromkeys(
            (sha, role) for sha, role in pairs if isinstance(sha, str) and sha
        )
    )


def replace_pr_commits(
    session: Any, number: int, rows: Sequence[tuple[str, str]]
) -> None:
    """Make ``rows`` the ``pr_commit`` rows of one pull request.

    Parameters
    ----------
    session
        A SQLAlchemy / SQLModel session. The statements run on its
        connection, inside its transaction.
    number : int
        The pull request's number.
    rows : sequence of tuple of (str, str)
        The pairs :func:`pr_commit_rows` returned.
    """
    connection = session.connection()
    connection.exec_driver_sql(_DELETE_PR, (number,))
    if rows:
        connection.exec_driver_sql(_INSERT, [(number, *row) for row in rows])


def rebuild_pr_commits(connection: Any) -> None:
    """Build ``pr_commit`` again from the stored ``pull_request`` rows.

    Parameters
    ----------
    connection
        A SQLAlchemy connection. ``pr_commit`` and ``pull_request`` must
        exist. Pending ORM rows must be flushed first.

    Notes
    -----
    Every row is deleted, then the pull requests are read in chunks of 500
    by number, with raw SQL and named columns.
    """
    connection.exec_driver_sql("DELETE FROM pr_commit")
    after = -1
    while True:
        prs = connection.exec_driver_sql(_SELECT_PRS, (after, _REBUILD_CHUNK)).all()
        if not prs:
            return
        values = [
            (number, sha, role)
            for number, commit_titles, merge_commit_sha, head_sha in prs
            for sha, role in pr_commit_rows(
                commit_titles=commit_titles,
                merge_commit_sha=merge_commit_sha,
                head_sha=head_sha,
            )
        ]
        if values:
            connection.exec_driver_sql(_INSERT, values)
        after = prs[-1][0]


def _fence(line: str) -> tuple[str, int, bool] | None:
    """(character, run length, nothing after it) when the line starts a fence run."""
    body = line.lstrip(" \t>")
    for ch in "`~":
        n = len(body) - len(body.lstrip(ch))
        if n >= 3:
            return ch, n, body[n:].strip() == ""
    return None


def _strip_code(text: str) -> str:
    """``text`` without its fenced blocks and inline code spans, in linear scans."""
    out: list[str] = []
    opened: tuple[str, int] | None = None
    for line in text.split("\n"):
        fence = _fence(line)
        if opened is None:
            if fence:
                opened = fence[:2]
            else:
                out.append(line)
        elif fence and fence[0] == opened[0] and fence[1] >= opened[1] and fence[2]:
            opened = None
    text = "\n".join(out)
    runs = [(m.start(), m.end()) for m in _TICKS.finditer(text)]
    by_length: dict[int, list[int]] = {}
    for index, (a, b) in enumerate(runs):
        by_length.setdefault(b - a, []).append(index)
    parts: list[str] = []
    pos = i = 0
    while i < len(runs):
        a, b = runs[i]
        same = by_length[b - a]
        k = bisect_right(same, i)
        if k < len(same):
            j = same[k]
            parts += [text[pos:a], " "]
            pos = runs[j][1]
            i = j + 1
        else:
            i += 1
    parts.append(text[pos:])
    return "".join(parts)


def mentioned_numbers(
    texts: Iterable[str | None],
    *,
    repo: tuple[str, str] | None,
    own: int | None = None,
) -> list[int]:
    """The pull request and issue numbers that some texts name.

    Parameters
    ----------
    texts
        The texts, in the order they are read. An empty or missing one gives
        nothing; of each the first :data:`MAX_MENTION_TEXT` characters count.
    repo : tuple of (str, str) or None
        The repository's ``(owner, name)``. With it, a github.com issue or
        pull URL of that repository counts too; with ``None`` only ``#N``.
    own : int or None, optional
        The source's own number, which is left out.

    Returns
    -------
    list of int
        The numbers in text order, each once, at most :data:`MAX_MENTIONS`.

    Notes
    -----
    Code blocks and code spans are not read, and ``owner/name#N`` gives
    nothing. A number has at most nine digits. The text is text any outsider
    can post, so every step is linear in its length.
    """
    found: list[int] = []
    url = None
    if repo:
        owner, name = (re.escape(part) for part in repo)
        url = re.compile(
            rf"https?://(?:www\.)?github\.com/{owner}/{name}/(?:issues|pull)/([1-9]\d{{0,8}})(?!\w)",
            re.IGNORECASE,
        )
    for text in texts:
        text = _strip_code((text or "")[:MAX_MENTION_TEXT])
        hits = [(m.start(), int(m.group(1))) for m in url.finditer(text)] if url else []
        bare = _URL.sub(lambda m: " " * len(m.group(0)), text)
        hits += [(m.start(), int(m.group(1))) for m in _HASH.finditer(bare)]
        for _, number in sorted(hits):
            if number != own and number not in found:
                found.append(number)
                if len(found) == MAX_MENTIONS:
                    return found
    return found


def _entries(stored: Any) -> list[dict]:
    """The objects of a stored JSON list; malformed text or entries give none."""
    if not isinstance(stored, str) or not stored:
        return []
    try:
        entries = json.loads(stored)
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _texts(values: Iterable[Any]) -> list[str]:
    """The non-empty strings among ``values``."""
    return [value for value in values if isinstance(value, str) and value]


def pr_mention_texts(
    *, body: Any, comments: Any, review_summaries: Any, review_threads: Any
) -> list[str]:
    """The texts of a pull request that are read for mentions.

    Parameters
    ----------
    body
        The row's ``body``.
    comments, review_summaries, review_threads
        The row's JSON columns, as stored text. A thread holds its comments
        under ``comments``.

    Returns
    -------
    list of str
        The body, then the bodies of the comments, the review summaries and
        the thread comments. The title is not read.
    """
    threads: list[dict] = []
    for thread in _entries(review_threads):
        nested = thread.get("comments")
        if isinstance(nested, list):
            threads += [entry for entry in nested if isinstance(entry, dict)]
    entries = _entries(comments) + _entries(review_summaries) + threads
    return _texts([body, *(entry.get("body") for entry in entries)])


def issue_mention_texts(*, body: Any, comments: Any) -> list[str]:
    """The texts of an issue that are read for mentions.

    Parameters
    ----------
    body
        The row's ``body``.
    comments
        The row's JSON column, as stored text.

    Returns
    -------
    list of str
        The body, then the comment bodies. The title is not read.
    """
    return _texts([body, *(entry.get("body") for entry in _entries(comments))])


def commit_mention_texts(*, subject: Any, body: Any) -> list[str]:
    """The texts of a commit that are read for mentions.

    Parameters
    ----------
    subject, body
        The commit message's two parts.

    Returns
    -------
    list of str
        The non-empty ones, subject first.
    """
    return _texts([subject, body])


def replace_mentions(session: Any, kind: str, ref: str, numbers: Sequence[int]) -> None:
    """Make ``numbers`` the ``forge_mention`` rows of one source.

    Parameters
    ----------
    session
        A SQLAlchemy / SQLModel session. The statements run on its
        connection, inside its transaction.
    kind : str
        ``pr``, ``issue`` or ``commit``.
    ref : str
        The pull request's or issue's number as text, or the full SHA.
    numbers : sequence of int
        What :func:`mentioned_numbers` returned.
    """
    session.connection().exec_driver_sql(_DELETE_MENTIONS, (kind, ref))
    add_mentions(session, kind, ref, numbers)


def add_mentions(session: Any, kind: str, ref: str, numbers: Sequence[int]) -> None:
    """Add ``forge_mention`` rows of one source, ignoring a row that exists.

    For a new commit row, which has nothing to delete.

    Parameters
    ----------
    session
        A SQLAlchemy / SQLModel session. The statement runs on its
        connection, inside its transaction.
    kind : str
        ``pr``, ``issue`` or ``commit``.
    ref : str
        The pull request's or issue's number as text, or the full SHA.
    numbers : sequence of int
        What :func:`mentioned_numbers` returned.
    """
    if numbers:
        session.connection().exec_driver_sql(
            _INSERT_MENTION, [(kind, ref, number) for number in numbers]
        )


def _stored_repo(connection: Any) -> tuple[str, str] | None:
    """``(owner, name)`` of the last crawl: pull requests', else issues'."""
    for (repo,) in connection.exec_driver_sql(_SELECT_REPOS).all():
        owner, _, name = (repo or "").partition("/")
        if owner and name:
            return owner, name
    return None


def rebuild_mentions(connection: Any) -> None:
    """Build ``forge_mention`` again from the stored rows.

    Parameters
    ----------
    connection
        A SQLAlchemy connection. ``forge_mention``, ``pull_request``,
        ``issue``, ``commit`` and ``forge_crawl_state`` must exist. Pending
        ORM rows must be flushed first.

    Notes
    -----
    Every row is deleted, then the three tables are read in chunks of 500,
    with raw SQL and named columns. The repository's owner and name come from
    ``forge_crawl_state``; without them only the ``#N`` form is read.
    """
    connection.exec_driver_sql("DELETE FROM forge_mention")
    repo = _stored_repo(connection)

    def fill(select: str, first: Any, mentions: Any) -> None:
        after = first
        while True:
            rows = connection.exec_driver_sql(select, (after, _REBUILD_CHUNK)).all()
            if not rows:
                return
            values = [value for row in rows for value in mentions(*row)]
            if values:
                connection.exec_driver_sql(_INSERT_MENTION, values)
            after = rows[-1][0]

    def of_pr(number, body, comments, review_summaries, review_threads):
        texts = pr_mention_texts(
            body=body,
            comments=comments,
            review_summaries=review_summaries,
            review_threads=review_threads,
        )
        numbers = mentioned_numbers(texts, repo=repo, own=number)
        return [("pr", str(number), dst) for dst in numbers]

    def of_issue(number, body, comments):
        texts = issue_mention_texts(body=body, comments=comments)
        numbers = mentioned_numbers(texts, repo=repo, own=number)
        return [("issue", str(number), dst) for dst in numbers]

    def of_commit(sha, subject, body):
        texts = commit_mention_texts(subject=subject, body=body)
        return [("commit", sha, dst) for dst in mentioned_numbers(texts, repo=repo)]

    fill(_SELECT_PR_TEXTS, -1, of_pr)
    fill(_SELECT_ISSUE_TEXTS, -1, of_issue)
    fill(_SELECT_COMMIT_TEXTS, "", of_commit)
