"""SQLModel for the ``note_suggestion`` table."""

from __future__ import annotations

from sqlalchemy import Text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class NoteSuggestion(WhygraphTable, table=True):
    """Where a suggested note came from, beside its ``project_note`` row.

    Written once with the note and kept for ever, also after the note is
    rejected or retired: the fingerprints are what keeps a rejected
    suggestion from coming back. The quote is repository text. Only the
    portal's notes routes show it, and no model ever reads it.

    Attributes
    ----------
    note_id : int
        Primary key: the ``project_note`` row. A plain integer, not a
        foreign key, as in ``project_purpose_run``.
    run_id : int
        The ``note_suggest_run`` row that proposed it.
    quote : str
        The verbatim words of the source, 20 to 300 characters.
    ref : str | None
        ``#123`` or a full commit SHA; ``None`` for a document.
    path : str | None
        The path of the review thread or the document.
    score : float
        The rank score at the time of the run.
    fingerprints : str
        JSON list of the fingerprints of every source that stated the rule.
    """

    note_id: int = Field(primary_key=True)
    run_id: int = Field(index=True)
    quote: str = Field(sa_type=Text)
    ref: str | None = Field(default=None, sa_type=Text)
    path: str | None = Field(default=None, sa_type=Text)
    score: float = Field(default=0.0)
    fingerprints: str = Field(sa_type=Text)
