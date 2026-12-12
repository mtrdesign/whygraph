"""SQLModel for the ``note_suggest_run`` table."""

from __future__ import annotations

from sqlalchemy import Text, text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class NoteSuggestRun(WhygraphTable, table=True):
    """One run of **Suggest notes**, kept for the read list and for audit.

    An ``ok`` row is written together with its notes
    (:func:`whygraph.mcp.notes.propose_suggestions`); the portal writes the
    ``failed``, ``no_input`` and ``blocked`` ones. ``ok`` rows are never
    pruned: their ``read_sources`` are what keeps a later run from paying
    for the same text again.

    Attributes
    ----------
    id : int | None
        Primary key; a suggested note's origin is ``suggest:<id>``.
    requested_by : str
        The requesting user's uid.
    started_at, finished_at : str
        ISO-8601 UTC.
    status : str
        ``ok``, ``failed``, ``no_input`` or ``blocked`` (validated in code).
    input_bytes : int | None
        Size of the rendered candidates in bytes.
    prompt_version : int | None
        The prompt version of the run; a newer one reads every source again.
    read_sources : str | None
        JSON list: the fingerprints of every candidate an ``ok`` run sent.
    instructions_cut : int
        ``1`` when the judge did not see every instruction file in full.
    sources : str | None
        JSON object: how many candidates of each kind were sent.
    provider, model : str | None
        The **requested** pair, not the name the provider answered with, so
        that a later run with the same configuration finds its read list.
    tokens_in, tokens_out : int | None
        Token counts of all calls of the run, added up.
    proposed : int
        How many notes the run wrote.
    error_code : str | None
        Machine-readable error code; never a message with content.
    """

    id: int | None = Field(default=None, primary_key=True)
    requested_by: str = Field(sa_type=Text)
    started_at: str = Field(sa_type=Text)
    finished_at: str = Field(sa_type=Text)
    status: str = Field(sa_type=Text)
    input_bytes: int | None = Field(default=None)
    prompt_version: int | None = Field(default=None)
    read_sources: str | None = Field(default=None, sa_type=Text)
    instructions_cut: int = Field(
        default=0, sa_column_kwargs={"server_default": text("0")}
    )
    sources: str | None = Field(default=None, sa_type=Text)
    provider: str | None = Field(default=None, sa_type=Text)
    model: str | None = Field(default=None, sa_type=Text)
    tokens_in: int | None = Field(default=None)
    tokens_out: int | None = Field(default=None)
    proposed: int = Field(default=0, sa_column_kwargs={"server_default": text("0")})
    error_code: str | None = Field(default=None, sa_type=Text)
