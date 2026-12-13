"""The two model calls of "Suggest notes" (plan 72).

:func:`extract` asks for the rules that the collected sources **state**;
:func:`judge` asks, for each rule that passed the code checks, whether an
agent would already get it from an instruction file, a confirmed note or the
code. Everything else (collecting, checking, scoring, the caps) is code in
``note_candidates.py``, so an answer can only pick from what was sent.

Every repository string goes inside a per-call random ``<repo_data_{16 hex}>``
fence. A call never retries, and is recorded in the usage ledger before its
answer is read. An answer that cannot be used fails the run
(:class:`~whygraph.analyze.note_candidates.SuggestInvalid`), with no proposal.
"""

from __future__ import annotations

import secrets
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

from sqlmodel import Session

from whygraph.core.config import Config
from whygraph.core.usage import record_usage
from whygraph.mcp.notes import Suggestion
from whygraph.services.git import Repository
from whygraph.services.llm import (
    CompletionRequest,
    CompletionResponse,
    LlmClientFactory,
)

from .note_candidates import (
    PROJECT,
    Candidate,
    Candidates,
    Rule,
    SuggestInvalid,
    build_judge_input,
    extract_message,
    parse_json_answer,
    score,
    verify_rules,
)

PROMPT_VERSION = 1
"""Raise it when a prompt changes: a run then reads every source again."""

SUGGEST_SUBJECT = "note-suggestions"
"""The usage ledger's ``subject`` for both calls (task ``analyze``)."""

TIMEOUT_MIN_SEC = 300
"""The shortest timeout of a call: an answer of :data:`ANTHROPIC_MAX_TOKENS` takes minutes."""

ANTHROPIC_MAX_TOKENS = 32_000
"""The output limit for Anthropic, whose adapter stops at 4,096 when none is set.

The current Claude models think by default, and thinking counts against it.
Other providers get no limit: OpenAI's reasoning models refuse the field."""

STATED = ("no", "instructions", "file", "note")
"""Where the judge may say that an agent already gets a rule."""

_TRUNCATED = frozenset({"length", "max_tokens"})


@dataclass(frozen=True)
class Extraction:
    """What :func:`extract` returns: the checked, scored rules and the call's tokens."""

    rules: list[Rule]
    tokens_in: int | None
    tokens_out: int | None


@dataclass(frozen=True)
class JudgeContext:
    """What :func:`judge` sends, gathered while the project DB is open.

    Attributes
    ----------
    message : str
        The user message, fenced.
    instructions_cut : bool
        Whether an instruction file was too long to show in full.
    """

    message: str
    instructions_cut: bool


@dataclass(frozen=True)
class Judgement:
    """What :func:`judge` returns: the call's tokens (the verdicts are on the rules)."""

    tokens_in: int | None
    tokens_out: int | None


def _new_tag() -> str:
    """A fence tag no repository text can know."""
    return f"repo_data_{secrets.token_hex(8)}"


def _prompt(name: str) -> str:
    """A packaged system prompt (``extract`` or ``judge``)."""
    folder = files("whygraph.analyze") / "prompts" / "note_suggestions" / "default"
    return (folder / f"{name}.md").read_text(encoding="utf-8").strip()


def _pair(
    config: Config, provider: str | None, model: str | None
) -> tuple[str, str | None]:
    """The chosen pair, or the ``[analyze]`` model when neither is given."""
    if provider is None and model is None:
        provider, model = config.model_for("analyze")
    return provider or "", model


def _ask(
    prompt: str,
    message: str,
    config: Config,
    factory: LlmClientFactory | None,
    provider: str,
    model: str | None,
) -> CompletionResponse:
    """One model call on the given model, recorded as soon as it returns."""
    factory = factory if factory is not None else LlmClientFactory()
    client = factory.make(provider, model=model)
    client.preflight()
    request = CompletionRequest.of(
        message,
        system=_prompt(prompt),
        timeout_sec=max(config.timeout_for("analyze") or 0, TIMEOUT_MIN_SEC),
        max_retries=0,
        max_tokens=ANTHROPIC_MAX_TOKENS if client.provider == "anthropic" else None,
    )
    started = time.monotonic()
    response = client.complete(request)
    record_usage(
        "analyze",
        response,
        provider=client.provider,
        model_requested=client.model,
        subject=SUGGEST_SUBJECT,
        started=started,
    )
    return response


def _answer(response: CompletionResponse) -> Any:
    """The JSON value of a complete answer."""
    if response.finish_reason in _TRUNCATED:
        raise SuggestInvalid("the answer was cut at the token limit")
    return parse_json_answer(response.text)[0]


def extract(
    sent: Sequence[Candidate],
    found: Candidates,
    *,
    config: Config,
    factory: LlmClientFactory | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> Extraction:
    """Ask for the rules the sources state, then check and score them.

    Parameters
    ----------
    sent : sequence of Candidate
        The candidates that fit the budget (with ids).
    found : Candidates
        The collection they come from.
    config : Config
        The project's configuration; without ``provider`` and ``model``, the
        model is ``model_for("analyze")``.
    factory : LlmClientFactory, optional
        Resolves the provider into a client; tests inject one.
    provider, model : str, optional
        The model to use instead of the ``[analyze]`` one.

    Returns
    -------
    Extraction
        At most 20 rules, best first, with ids. An empty list is a good
        answer.

    Raises
    ------
    SuggestInvalid
        The answer was cut, or is not the expected JSON. It carries the
        call's tokens.
    whygraph.services.llm.LlmError
        The provider is unknown, its preflight fails or the call fails
        (nothing is recorded then).
    """
    tag = _new_tag()
    provider, model = _pair(config, provider, model)
    response = _ask(
        "extract", extract_message(sent, tag), config, factory, provider, model
    )
    try:
        checked, _ = verify_rules(_answer(response), sent, found.tree, tag)
    except SuggestInvalid as exc:
        exc.tokens_in, exc.tokens_out = response.input_tokens, response.output_tokens
        raise
    rules, _ = score(checked, found.index)
    return Extraction(rules, response.input_tokens, response.output_tokens)


def judge_context(
    rules: list[Rule],
    sent: Sequence[Candidate],
    found: Candidates,
    session: Session,
    git: Repository,
) -> JudgeContext:
    """Gather what the judge reads: instruction files, confirmed notes, excerpts.

    Separate from :func:`judge`, so that no database session stays open
    during a model call.

    Parameters
    ----------
    rules : list of Rule
        :attr:`Extraction.rules`; each gets its excerpt.
    sent : sequence of Candidate
        The candidates of the extract call.
    found : Candidates
        The collection they come from.
    session : Session
        A session on the project's WhyGraph database.
    git : Repository
        The project's repository.

    Returns
    -------
    JudgeContext
        The fenced message, and whether an instruction file was cut.
    """
    message, cut, _ = build_judge_input(
        rules, sent, session, git, found.tree, found.index, _new_tag()
    )
    return JudgeContext(message, cut)


def judge(
    rules: list[Rule],
    context: JudgeContext,
    *,
    config: Config,
    factory: LlmClientFactory | None = None,
    provider: str | None = None,
    model: str | None = None,
) -> Judgement:
    """Ask where an agent already gets each rule, and mark the ones that pass.

    Parameters
    ----------
    rules : list of Rule
        The rules of ``context``; ``stated``, ``contradicted`` and ``passed``
        are set on each.
    context : JudgeContext
        From :func:`judge_context`.
    config : Config
        The project's configuration.
    factory : LlmClientFactory, optional
        Resolves the provider into a client; tests inject one.
    provider, model : str, optional
        The model to use instead of the ``[analyze]`` one.

    Returns
    -------
    Judgement
        The call's tokens.

    Raises
    ------
    SuggestInvalid
        The answer was cut, or is not the expected JSON. It carries the
        call's tokens.
    whygraph.services.llm.LlmError
        As :func:`extract`.
    """
    provider, model = _pair(config, provider, model)
    response = _ask("judge", context.message, config, factory, provider, model)
    try:
        _apply_verdicts(rules, _answer(response))
    except SuggestInvalid as exc:
        exc.tokens_in, exc.tokens_out = response.input_tokens, response.output_tokens
        raise
    return Judgement(response.input_tokens, response.output_tokens)


def _apply_verdicts(rules: list[Rule], answer: Any) -> None:
    """Set each rule's verdict; one without a valid verdict does not pass.

    Without an excerpt, ``file`` and ``contradicted`` are ignored: the judge
    saw no code.
    """
    if not isinstance(answer, dict) or not isinstance(answer.get("verdicts"), list):
        raise SuggestInvalid("the answer has no verdicts list")
    verdicts: dict[str, dict[str, Any]] = {}
    for item in answer["verdicts"]:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            verdicts.setdefault(item["id"], item)
    for rule in rules:
        rule.passed = False
        verdict = verdicts.get(rule.id, {})
        stated, contradicted = verdict.get("stated"), verdict.get("contradicted")
        if stated not in STATED or not isinstance(contradicted, bool):
            continue
        if not rule.had_excerpt:
            contradicted = False
            stated = "no" if stated == "file" else stated
        rule.stated, rule.contradicted = stated, contradicted
        rule.passed = stated == "no" and not contradicted


def to_suggestions(rules: Sequence[Rule]) -> list[Suggestion]:
    """The proposed rules as the note writer takes them.

    Parameters
    ----------
    rules : sequence of Rule
        From :func:`~whygraph.analyze.note_candidates.cap`.

    Returns
    -------
    list of Suggestion
        One for each rule, in the same order.
    """
    return [
        Suggestion(
            body=rule.body,
            kind=rule.kind,
            anchor={"kind": "project"}
            if rule.anchor == PROJECT
            else {"kind": "path", "path": rule.anchor},
            quote=rule.quote,
            score=rule.score,
            fingerprints=tuple(rule.fingerprints),
            refs=tuple(rule.refs),
            ref=rule.ref,
            path=rule.path,
        )
        for rule in rules
    ]


def source_counts(sent: Sequence[Candidate]) -> dict[str, Any]:
    """How many sources of each kind were sent, for the run row.

    Parameters
    ----------
    sent : sequence of Candidate
        The candidates of the extract call.

    Returns
    -------
    dict
        A count for each kind that was sent; ``doc`` holds the distinct
        document paths instead.
    """
    counts: dict[str, Any] = dict(Counter(c.kind for c in sent if c.kind != "doc"))
    docs = list(dict.fromkeys(c.path for c in sent if c.kind == "doc" and c.path))
    return {**counts, "doc": docs} if docs else counts


__all__ = [
    "ANTHROPIC_MAX_TOKENS",
    "PROMPT_VERSION",
    "SUGGEST_SUBJECT",
    "Extraction",
    "JudgeContext",
    "Judgement",
    "extract",
    "judge",
    "judge_context",
    "source_counts",
    "to_suggestions",
]
