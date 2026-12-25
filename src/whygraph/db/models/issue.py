"""SQLModel for the ``issue`` table."""

from __future__ import annotations

from sqlalchemy import Text, text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class Issue(WhygraphTable, table=True):
    """One row per issue fetched via ``gh api graphql`` (PRs excluded).

    Attributes
    ----------
    milestone : int or None
        The milestone number, or ``None`` when the issue has none.
    assignees : str
        JSON list of assignee logins.
    state_reason : str or None
        GitHub's ``stateReason`` (``COMPLETED``, ``NOT_PLANNED``, ...).
    comments : str
        JSON list of the comments, oldest first: all of them up to 100,
        else the first 20 and those of the newest 80; human, non-minimized
        comments only, each with ``trusted`` from forge fields version 4 on.
    comments_total : int or None
        GitHub's comment count (includes comments not stored); ``None``
        until a crawl re-reads the row.
    author_trusted : int or None
        1 when the writer of the description is trusted (as on
        ``pull_request``), 0 when not; ``None`` on a row stored before forge
        fields version 4. Nothing reads it yet, and no reader for agents may
        return it.
    """

    number: int = Field(primary_key=True, nullable=True)
    title: str = Field(sa_type=Text)
    body: str | None = Field(default=None, sa_type=Text)
    state: str = Field(sa_type=Text, index=True)
    created_at: str = Field(sa_type=Text)
    updated_at: str = Field(sa_type=Text)
    closed_at: str | None = Field(default=None, sa_type=Text)
    author: str | None = Field(default=None, sa_type=Text)
    html_url: str = Field(sa_type=Text)
    labels: str = Field(sa_type=Text)
    fetched_at: str = Field(sa_type=Text)
    milestone: int | None = Field(default=None)
    assignees: str = Field(
        default="[]", sa_type=Text, sa_column_kwargs={"server_default": text("'[]'")}
    )
    state_reason: str | None = Field(default=None, sa_type=Text)
    comments: str = Field(
        default="[]", sa_type=Text, sa_column_kwargs={"server_default": text("'[]'")}
    )
    comments_total: int | None = Field(default=None)
    author_trusted: int | None = Field(default=None)
