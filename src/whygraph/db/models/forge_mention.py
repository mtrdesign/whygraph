"""SQLModel for the ``forge_mention`` table."""

from __future__ import annotations

from sqlalchemy import Index, Text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class ForgeMention(WhygraphTable, table=True):
    """One pull request or issue number that a stored text names.

    Written only through :mod:`whygraph.db.forge_links`. The rows are derived
    data: a rebuild makes them again from ``pull_request``, ``issue`` and
    ``commit``, so they never travel in a transfer bundle.

    Attributes
    ----------
    src_kind : str
        ``pr``, ``issue`` or ``commit``.
    src_ref : str
        The pull request's or issue's number as text, or the full SHA.
    dst_number : int
        The number named; a pull request or an issue, which share one number
        space. No row of either has to exist.
    """

    __table_args__ = (Index("ix_forge_mention_dst", "dst_number"),)

    src_kind: str = Field(primary_key=True, sa_type=Text)
    src_ref: str = Field(primary_key=True, sa_type=Text)
    dst_number: int = Field(primary_key=True)
