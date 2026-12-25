"""SQLModel for the ``discussion_doc`` table."""

from __future__ import annotations

from sqlalchemy import Index, Text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class DiscussionDoc(WhygraphTable, table=True):
    """One text part of a pull request or an issue (the discussion search).

    Written only through :mod:`whygraph.db.discussion_index`, which also
    holds the ``discussion_fts`` index over ``title`` and ``text`` and the
    rules for writing this table. The rows are derived data: a rebuild
    makes them again from ``pull_request`` and ``issue``, so they never
    travel in a transfer bundle.

    Attributes
    ----------
    id : int
        The rowid the index points at.
    kind : str
        ``pr`` or ``issue``.
    number : int
        The item's number.
    part : str
        ``title``, ``body``, ``comment``, ``review`` or ``thread``.
    idx : int
        The position among the item's rows of that part; ``0`` for
        ``title`` and ``body``.
    author : str or None
        Who wrote the part.
    created_at : str or None
        When; for a review, when it was submitted.
    path : str or None
        A thread comment's file; ``None`` otherwise.
    title : str
        The item's title on the ``title`` row; ``''`` on the others.
    text : str
        The part's text; ``''`` on the ``title`` row.
    """

    __table_args__ = (Index("ix_discussion_doc_item", "kind", "number"),)

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(sa_type=Text)
    number: int
    part: str = Field(sa_type=Text)
    idx: int
    author: str | None = Field(default=None, sa_type=Text)
    created_at: str | None = Field(default=None, sa_type=Text)
    path: str | None = Field(default=None, sa_type=Text)
    title: str = Field(sa_type=Text)
    text: str = Field(sa_type=Text)
