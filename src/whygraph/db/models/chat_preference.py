"""SQLModel for the ``chat_preference`` table.

One row per standing instruction a user saved for Chat in this project (how
to answer, not what is true about the code). A preference is private to its
owner: it is never exported and the statistics surface cannot read it.
"""

from __future__ import annotations

from sqlalchemy import Text, UniqueConstraint, text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class ChatPreference(WhygraphTable, table=True):
    """One saved preference of one user.

    Attributes
    ----------
    id : int or None
        Autoincrement primary key.
    owner_uid : str
        ``users.uid`` of the portal user the preference belongs to.
    body : str
        The preference text; unique for each owner.
    enabled : bool
        Whether Chat applies it.
    created_at : str
        ISO-8601 UTC timestamp, stored as text.
    updated_at : str
        ISO-8601 UTC timestamp of the last change.
    """

    __table_args__ = (
        UniqueConstraint("owner_uid", "body", name="uq_chat_preference_owner_body"),
    )

    id: int | None = Field(default=None, primary_key=True)
    owner_uid: str = Field(sa_type=Text, index=True)
    body: str = Field(sa_type=Text)
    enabled: bool = Field(default=True, sa_column_kwargs={"server_default": text("1")})
    created_at: str = Field(sa_type=Text)
    updated_at: str = Field(sa_type=Text)
