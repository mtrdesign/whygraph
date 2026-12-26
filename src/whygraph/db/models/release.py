"""SQLModel for the ``release`` table."""

from __future__ import annotations

from sqlalchemy import Text
from sqlmodel import Field

from whygraph.db.base import WhygraphTable


class Release(WhygraphTable, table=True):
    """One published GitHub release, by its tag.

    Rows are only added or updated: a release deleted on GitHub stays.

    Attributes
    ----------
    tag_name : str
        The release's tag. Primary key.
    name : str or None
        The release's title.
    body : str or None
        The release notes (Markdown), clipped by the crawler.
    published_at : str or None
        ISO timestamp of the publication, as GitHub sent it.
    prerelease : int
        0/1.
    author : str or None
        GitHub login of the publisher.
    html_url : str
        Browser URL.
    fetched_at : str
        ISO timestamp of the crawl that wrote the row.
    """

    tag_name: str = Field(primary_key=True, sa_type=Text)
    name: str | None = Field(default=None, sa_type=Text)
    body: str | None = Field(default=None, sa_type=Text)
    published_at: str | None = Field(default=None, sa_type=Text)
    prerelease: int = Field(default=0)
    author: str | None = Field(default=None, sa_type=Text)
    html_url: str = Field(sa_type=Text)
    fetched_at: str = Field(sa_type=Text)
