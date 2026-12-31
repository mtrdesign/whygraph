"""WhyGraph SQLModel tables.

One class per module — the file name matches the snake_case table name.
Each model registers on :data:`whygraph.db.base.metadata` simply by being
imported (SQLModel populates ``SQLModel.metadata`` at class-definition
time), so for Alembic autogenerate to see a new table its module must be
imported from here.

Adding a new model:

1. Create ``whygraph/db/models/<table_name>.py`` defining
   ``class Foo(WhygraphTable, table=True): ...``.
2. Add the class to the imports + ``__all__`` below.

Conventions shared across these tables (so individual files stay terse):

* String columns use :class:`sqlalchemy.Text` (not the SQLModel default
  ``AutoString``/VARCHAR) so DDL emits ``TEXT`` — matching
  :mod:`whygraph.scan.db` and SQLite's natural affinity.
* Float columns use :class:`sqlalchemy.REAL` for the same reason.
* Several columns are typed ``str`` even though they hold JSON-encoded
  Python lists (e.g. ``Commit.parent_shas``, ``PullRequest.labels``,
  ``PullRequest.commit_titles``, ``RationaleCache.constraints``).
  Callers encode/decode with ``json`` at the boundary. Moving to a
  proper JSON column type is a follow-up that needs a real Alembic
  migration.
* :class:`ChatMessage` collides by name with the chat *port* dataclass
  :class:`whygraph.services.llm.chat.ChatMessage`. Both names are correct
  in their own layer; code that holds both imports this one as
  ``ChatMessage as ChatMessageRow`` (and never aliases the port side,
  which tests and adapters reference constantly).
"""

from __future__ import annotations

from whygraph.db.models.author import Author
from whygraph.db.models.chat_draft import ChatDraft
from whygraph.db.models.chat_message import ChatMessage
from whygraph.db.models.chat_preference import ChatPreference
from whygraph.db.models.chat_session import ChatSession
from whygraph.db.models.commit import Commit
from whygraph.db.models.commit_embedding import CommitEmbedding
from whygraph.db.models.commit_file_change import CommitFileChange
from whygraph.db.models.core import (
    CoreBulkPair,
    CoreCommit,
    CoreFile,
    CoreRename,
    CoreState,
)
from whygraph.db.models.discussion_doc import DiscussionDoc
from whygraph.db.models.forge_crawl_state import ForgeCrawlState
from whygraph.db.models.forge_mention import ForgeMention
from whygraph.db.models.imported_actor import ImportedActor
from whygraph.db.models.imported_chat import ImportedChat
from whygraph.db.models.issue import Issue
from whygraph.db.models.milestone import Milestone
from whygraph.db.models.note_suggest_run import NoteSuggestRun
from whygraph.db.models.note_suggestion import NoteSuggestion
from whygraph.db.models.plan import Plan
from whygraph.db.models.plan_link import PlanLink
from whygraph.db.models.pr_commit import PrCommit
from whygraph.db.models.pr_issue_link import PRIssueLink
from whygraph.db.models.pr_origin_skip import PROriginSkip
from whygraph.db.models.project_import import ProjectImport
from whygraph.db.models.project_note import ProjectNote
from whygraph.db.models.project_purpose_run import ProjectPurposeRun
from whygraph.db.models.pull_request import PullRequest
from whygraph.db.models.rationale_cache import RationaleCache
from whygraph.db.models.release import Release
from whygraph.db.models.tag import Tag

__all__ = [
    "Author",
    "ChatDraft",
    "ChatMessage",
    "ChatPreference",
    "ChatSession",
    "Commit",
    "CommitEmbedding",
    "CommitFileChange",
    "CoreBulkPair",
    "CoreCommit",
    "CoreFile",
    "CoreRename",
    "CoreState",
    "DiscussionDoc",
    "ForgeCrawlState",
    "ForgeMention",
    "ImportedActor",
    "ImportedChat",
    "Issue",
    "Milestone",
    "NoteSuggestRun",
    "NoteSuggestion",
    "Plan",
    "PlanLink",
    "PrCommit",
    "PRIssueLink",
    "PROriginSkip",
    "ProjectImport",
    "ProjectNote",
    "ProjectPurposeRun",
    "PullRequest",
    "RationaleCache",
    "Release",
    "Tag",
]
