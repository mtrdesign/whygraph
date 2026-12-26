"""SQLModel for the ``pr_commit`` table."""

from __future__ import annotations

from sqlalchemy import Text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class PrCommit(WhygraphTable, table=True):
    """One commit SHA of a pull request, and its role there.

    Written only through :mod:`whygraph.db.forge_links`. The rows are derived
    data: a rebuild makes them again from ``pull_request``, so they never
    travel in a transfer bundle.

    Attributes
    ----------
    pr_number : int
        The pull request's number.
    sha : str
        The commit SHA.
    role : str
        ``commit`` (listed in ``commit_titles``), ``merge`` or ``head``.
    """

    pr_number: int = Field(primary_key=True)
    sha: str = Field(primary_key=True, index=True, sa_type=Text)
    role: str = Field(primary_key=True, sa_type=Text)
