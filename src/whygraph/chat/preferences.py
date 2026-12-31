"""The rules for a user's Chat preferences (plan 87): one short line each.

A preference is private to one person in one project and changes how the
assistant answers that person: language, format, length and focus. This
module holds the text rules both the ``suggest_preference`` tool and the
preference routes apply, and the system-prompt block; the rows belong to
:mod:`whygraph.serve.chat_memory`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from whygraph.core.import_checks import ImportFormatError, clean_text
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.notes import refuse_secret_text

PREFERENCE_MAX_CHARS = 200
"""Longest preference, in characters."""


def clean_preference(body: object) -> str:
    """Check a preference and return the text to store.

    Parameters
    ----------
    body : object
        The text as written.

    Returns
    -------
    str
        The text, trimmed.

    Raises
    ------
    WhyGraphError
        ``preference_invalid``: not text, empty, more than one line, too
        long, or token-like. The message never quotes the text.
    """
    if not isinstance(body, str) or not body.strip():
        raise _invalid("a preference must be text")
    text = body.strip()
    if len(text) > PREFERENCE_MAX_CHARS:
        raise _invalid(
            f"a preference must be at most {PREFERENCE_MAX_CHARS} characters"
        )
    try:
        clean_text(text, multiline=False, max_chars=PREFERENCE_MAX_CHARS)
        refuse_secret_text(text)
    except ImportFormatError:
        raise _invalid("a preference must be one line of plain text") from None
    except WhyGraphError:
        raise _invalid("a preference must not contain a key or token") from None
    return text


def preferences_block(preferences: Sequence[str]) -> str:
    """Render the user's preferences for the system prompt.

    The list is written as JSON, so a preference stays a quoted string and
    cannot pose as a heading or an instruction of its own block.

    Parameters
    ----------
    preferences : Sequence[str]
        The enabled preference texts.

    Returns
    -------
    str
        The block, or ``""`` when there is none.
    """
    if not preferences:
        return ""
    return (
        "## This user's preferences\n"
        "These apply to language, format, length and focus only.\n"
        + json.dumps(list(preferences), ensure_ascii=False)
    )


def _invalid(message: str) -> WhyGraphError:
    return WhyGraphError(message, code="preference_invalid")


__all__ = ["PREFERENCE_MAX_CHARS", "clean_preference", "preferences_block"]
