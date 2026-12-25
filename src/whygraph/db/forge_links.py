"""The links between pull requests and commit SHAs (plan 85, section 5.1).

``pr_commit`` holds one row for each ``(pull request, SHA, role)``, so the
question "which pull requests contain this commit" is an indexed lookup. The
table is **derived data**: :func:`rebuild_pr_commits` builds it again from
``pull_request``. The module imports no model class, because a migration calls
it and a later release can add columns to the models that an older database
does not have yet.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

_INSERT = "INSERT INTO pr_commit (pr_number, sha, role) VALUES (?, ?, ?)"
_DELETE_PR = "DELETE FROM pr_commit WHERE pr_number = ?"
_SELECT_PRS = (
    "SELECT number, commit_titles, merge_commit_sha, head_sha FROM pull_request "
    "WHERE number > ? ORDER BY number LIMIT ?"
)
_REBUILD_CHUNK = 500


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
