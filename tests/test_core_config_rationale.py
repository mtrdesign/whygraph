"""Tests for the ``[rationale]`` section of ``whygraph.toml``.

Exercises :class:`RationaleConfig` defaults and TOML parsing via
:meth:`Config.from_toml`, and guards the removal of the superseded
top-level ``rationale_model`` field.
"""

from __future__ import annotations

import logging
from dataclasses import fields
from pathlib import Path

import pytest

from whygraph.core.config import Config, ConfigError, RationaleConfig


def _write(path: Path, body: str) -> Path:
    path.write_text(body)
    return path


def test_rationale_defaults_when_section_omitted(tmp_path: Path) -> None:
    config = _write(tmp_path / "whygraph.toml", "")
    cfg = Config.from_toml(config)

    assert cfg.rationale == RationaleConfig()
    assert cfg.model_for("rationale")[0] == "anthropic"
    assert cfg.rationale.model is None
    assert cfg.rationale.timeout_sec is None


def test_rationale_section_parsed(tmp_path: Path) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        '[rationale]\nprovider = "openai"\nmodel = "gpt-4o"\ntimeout_sec = 90\n',
    )
    cfg = Config.from_toml(config)

    assert cfg.rationale == RationaleConfig(
        provider="openai", model="gpt-4o", timeout_sec=90
    )


def test_rationale_section_partial_overrides(tmp_path: Path) -> None:
    """Unspecified fields fall back to the dataclass defaults."""
    config = _write(
        tmp_path / "whygraph.toml",
        '[rationale]\nprovider = "ollama"\n',
    )
    cfg = Config.from_toml(config)

    assert cfg.rationale.provider == "ollama"
    assert cfg.rationale.model is None
    assert cfg.rationale.timeout_sec is None


def test_rationale_unknown_key_warns_but_loads(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        '[rationale]\nprovider = "anthropic"\nbogus = true\n',
    )

    with caplog.at_level(logging.WARNING, logger="whygraph.core.config"):
        cfg = Config.from_toml(config)

    assert any("bogus" in r.message for r in caplog.records)
    assert cfg.model_for("rationale")[0] == "anthropic"


def test_rationale_pr_render_cap_defaults(tmp_path: Path) -> None:
    config = _write(tmp_path / "whygraph.toml", "")
    cfg = Config.from_toml(config)

    assert cfg.rationale.pr_roster_max_commits == 30
    assert cfg.rationale.pr_discussion_max_comments == 20
    assert cfg.rationale.pr_comment_max_chars == 500


def test_rationale_pr_render_caps_parsed(tmp_path: Path) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        "[rationale]\n"
        "pr_roster_max_commits = 5\n"
        "pr_discussion_max_comments = 3\n"
        "pr_comment_max_chars = 120\n",
    )
    cfg = Config.from_toml(config)

    assert cfg.rationale.pr_roster_max_commits == 5
    assert cfg.rationale.pr_discussion_max_comments == 3
    assert cfg.rationale.pr_comment_max_chars == 120


@pytest.mark.parametrize(
    "field_name",
    [
        "pr_roster_max_commits",
        "pr_discussion_max_comments",
        "pr_comment_max_chars",
    ],
)
def test_rationale_pr_render_cap_below_one_raises(
    tmp_path: Path, field_name: str
) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        f"[rationale]\n{field_name} = 0\n",
    )
    with pytest.raises(ConfigError, match=field_name):
        Config.from_toml(config)


def test_rationale_review_threads_max_chars_default() -> None:
    assert RationaleConfig().review_threads_max_chars == 3000


@pytest.mark.parametrize("value", [0, 3000])
def test_rationale_review_threads_max_chars_accepted(
    tmp_path: Path, value: int
) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        f"[rationale]\nreview_threads_max_chars = {value}\n",
    )
    assert Config.from_toml(config).rationale.review_threads_max_chars == value


def test_rationale_review_threads_max_chars_negative_raises(tmp_path: Path) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        "[rationale]\nreview_threads_max_chars = -1\n",
    )
    with pytest.raises(ConfigError, match="review_threads_max_chars"):
        Config.from_toml(config)


def test_rationale_context_max_chars_default() -> None:
    """Plan 62 R45: the B0-measured default."""
    assert RationaleConfig().context_max_chars == 27000


@pytest.mark.parametrize("value", [0, 27000, 50000])
def test_rationale_context_max_chars_accepted(tmp_path: Path, value: int) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        f"[rationale]\ncontext_max_chars = {value}\n",
    )
    assert Config.from_toml(config).rationale.context_max_chars == value


def test_rationale_context_max_chars_negative_raises(tmp_path: Path) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        "[rationale]\ncontext_max_chars = -1\n",
    )
    with pytest.raises(ConfigError, match="context_max_chars"):
        Config.from_toml(config)


def test_rationale_config_is_frozen() -> None:
    cfg = RationaleConfig()
    with pytest.raises(Exception):  # FrozenInstanceError
        cfg.provider = "openai"  # type: ignore[misc]


def test_config_no_longer_has_rationale_model() -> None:
    """The unused top-level ``rationale_model`` field was superseded by the
    ``[rationale]`` section — guard against a silent re-add."""
    field_names = {f.name for f in fields(Config)}
    assert "rationale_model" not in field_names
    assert "rationale" in field_names


# ---------------------------------------------------------------------------
# The org limit on agent-triggered card generation (M2e plan section 4.5)
# ---------------------------------------------------------------------------


def test_rationale_agent_generations_per_hour_default() -> None:
    assert RationaleConfig().agent_generations_per_hour == 120


@pytest.mark.parametrize("value", [0, 1, 120, 10_000])
def test_rationale_agent_generations_per_hour_parsed(
    tmp_path: Path, value: int
) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        f"[rationale]\nagent_generations_per_hour = {value}\n",
    )
    assert Config.from_toml(config).rationale.agent_generations_per_hour == value


@pytest.mark.parametrize("value", ["-1", "10001", "true", '"120"', "1.5"])
def test_rationale_agent_generations_per_hour_out_of_range_raises(
    tmp_path: Path, value: str
) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        f"[rationale]\nagent_generations_per_hour = {value}\n",
    )
    with pytest.raises(ConfigError, match="agent_generations_per_hour"):
        Config.from_toml(config)


def test_rationale_agent_generations_per_member_per_hour() -> None:
    assert RationaleConfig().agent_generations_per_member_per_hour == 30


@pytest.mark.parametrize("value", ["-1", "10001", "true", "1.5"])
def test_rationale_member_limit_out_of_range_raises(tmp_path: Path, value: str) -> None:
    config = _write(
        tmp_path / "whygraph.toml",
        f"[rationale]\nagent_generations_per_member_per_hour = {value}\n",
    )
    with pytest.raises(ConfigError, match="agent_generations_per_member_per_hour"):
        Config.from_toml(config)


def test_rationale_depth_defaults() -> None:
    cfg = RationaleConfig()
    assert (cfg.depth, cfg.max_depth, cfg.org_max_depth) == ("auto", "medium", "medium")


def test_rationale_depth_keys_flow_through_from_dict(tmp_path: Path) -> None:
    cfg = Config.from_dict(
        {"rationale": {"depth": "low", "max_depth": "medium", "org_max_depth": "low"}},
        tmp_path,
    )
    assert cfg.rationale.depth == "low"
    assert cfg.rationale.max_depth == "medium"
    assert cfg.rationale.org_max_depth == "low"


def test_rationale_depth_above_max_depth_is_accepted(tmp_path: Path) -> None:
    """It is capped when resolved, never refused here."""
    cfg = Config.from_dict(
        {"rationale": {"depth": "medium", "max_depth": "low"}}, tmp_path
    )
    assert (cfg.rationale.depth, cfg.rationale.max_depth) == ("medium", "low")


@pytest.mark.parametrize("key", ["depth", "max_depth", "org_max_depth"])
@pytest.mark.parametrize("value", ["high", "xhigh", "deep", "", 3])
def test_rationale_depth_refuses_unoffered_levels(
    tmp_path: Path, key: str, value: object
) -> None:
    """``high`` and ``xhigh`` are not offered (R49)."""
    with pytest.raises(ConfigError, match=f"rationale.{key}"):
        Config.from_dict({"rationale": {key: value}}, tmp_path)


@pytest.mark.parametrize("key", ["max_depth", "org_max_depth"])
def test_rationale_ceilings_refuse_auto(tmp_path: Path, key: str) -> None:
    with pytest.raises(ConfigError, match=f"rationale.{key}"):
        Config.from_dict({"rationale": {key: "auto"}}, tmp_path)


def test_force_full_cards_defaults_to_false(tmp_path: Path) -> None:
    assert Config.from_dict({}, tmp_path).rationale.force_full_cards is False
    on = Config.from_dict({"rationale": {"force_full_cards": True}}, tmp_path)
    assert on.rationale.force_full_cards is True


@pytest.mark.parametrize("value", ["false", "true", 1, 0, "yes"])
def test_force_full_cards_refuses_a_non_bool(tmp_path: Path, value: object) -> None:
    """The string ``"false"`` must never read as true (plan 81)."""
    with pytest.raises(ConfigError, match="rationale.force_full_cards"):
        Config.from_dict({"rationale": {"force_full_cards": value}}, tmp_path)
