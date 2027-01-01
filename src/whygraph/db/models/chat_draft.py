"""SQLModel for the ``chat_draft`` table.

One row per note or preference that Chat suggested and its owner has not
necessarily saved. A draft is private to its owner: it is never exported
and the statistics surface cannot read it.
"""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Text, UniqueConstraint, text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class ChatDraft(WhygraphTable, table=True):
    """One suggestion made in a chat, waiting for its owner's decision.

    Attributes
    ----------
    id : int or None
        Autoincrement primary key.
    uid : str
        The public identifier of the draft (a UUID), unique.
    session_id : int
        The :class:`~whygraph.db.models.ChatSession` the draft was made in.
    owner_uid : str
        ``users.uid`` of the portal user the draft belongs to.
    kind : str
        ``"note"`` or ``"preference"``.
    payload : str
        JSON object with the suggestion; JSON-as-text follows the
        convention documented in :mod:`whygraph.db.models`.
    status : str
        ``"open"``, ``"saved"`` or ``"dismissed"``.
    note_id : int or None
        The ``project_note`` row a saved note draft made. A plain integer,
        not a foreign key, because the target may be deleted.
    preference_id : int or None
        The ``chat_preference`` row a saved preference draft made. A plain
        integer for the same reason.
    created_at : str
        ISO-8601 UTC timestamp, stored as text.
    updated_at : str
        ISO-8601 UTC timestamp of the last change.
    """

    __table_args__ = (
        UniqueConstraint("uid", name="uq_chat_draft_uid"),
        CheckConstraint("kind IN ('note', 'preference')", name="ck_chat_draft_kind"),
        CheckConstraint(
            "status IN ('open', 'saved', 'dismissed')", name="ck_chat_draft_status"
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    uid: str = Field(sa_type=Text)
    session_id: int = Field(index=True, foreign_key="chat_session.id")
    owner_uid: str = Field(sa_type=Text, index=True)
    kind: str = Field(sa_type=Text)
    payload: str = Field(
        default="{}",
        sa_type=Text,
        sa_column_kwargs={"server_default": text("'{}'")},
    )
    status: str = Field(
        default="open",
        sa_type=Text,
        sa_column_kwargs={"server_default": text("'open'")},
    )
    note_id: int | None = Field(default=None)
    preference_id: int | None = Field(default=None)
    created_at: str = Field(sa_type=Text)
    updated_at: str = Field(sa_type=Text)
