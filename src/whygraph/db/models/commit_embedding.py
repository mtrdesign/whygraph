"""SQLModel for the ``commit_embedding`` table."""

from __future__ import annotations

from sqlalchemy import LargeBinary, Text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class CommitEmbedding(WhygraphTable, table=True):
    """One commit's vector in one vector space (the semantic search mode).

    Written only by :mod:`whygraph.analyze.embeddings`. The rows are
    derived data: a sync rebuilds them from ``commit`` and ``pull_request``,
    so they never travel in a transfer bundle.

    Attributes
    ----------
    sha : str
        The commit. Primary key (with ``model``).
    model : str
        The space key, ``<provider>|<base_url or host or 'default'>|<model>``
        (:func:`whygraph.analyze.embeddings.space_key`). Primary key (with
        ``sha``).
    dims : int
        The vector's length; ``0`` for a rejected row.
    text_hash : str
        SHA-256 of the space key plus the embedded text, the provider's
        prefix included. A sync embeds the commit again when the hash of
        its current text differs.
    vector : bytes | None
        The L2-normalised vector as ``float32`` little-endian bytes;
        ``NULL`` for a rejected row.
    status : str
        ``ok`` or ``rejected`` (validated in code).
    embedded_at : str
        ISO-8601 UTC.

    Notes
    -----
    The primary key is ``(sha, model)``, not ``sha`` alone: after a change
    of the provider or the model, the rows of the old space stay until a
    sync of the new space ends, and a switch back to the old space reuses
    them. One commit can therefore hold a row in more than one space.
    """

    sha: str = Field(primary_key=True, sa_type=Text, foreign_key="commit.sha")
    model: str = Field(primary_key=True, sa_type=Text, index=True)
    dims: int
    text_hash: str = Field(sa_type=Text)
    vector: bytes | None = Field(default=None, sa_type=LargeBinary)
    status: str = Field(sa_type=Text)
    embedded_at: str = Field(sa_type=Text)
