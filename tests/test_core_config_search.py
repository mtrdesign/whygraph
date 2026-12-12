"""Tests for the ``[search]`` section: config, lenient builder and merge."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from whygraph.core.config import (
    EMBED_PROVIDERS,
    SEARCH_MODES,
    TASKS,
    Config,
    SearchConfig,
    merge_v2,
    normalize_v2,
)


def test_constants() -> None:
    assert EMBED_PROVIDERS == ("openai", "openrouter", "ollama")
    assert SEARCH_MODES == ("keyword", "semantic")
    assert "search" not in TASKS


def test_defaults(tmp_path: Path) -> None:
    config = Config.from_dict({}, tmp_path)
    assert config.search == SearchConfig(mode="keyword", provider=None, model=None)


def test_from_dict_parses_search(tmp_path: Path) -> None:
    config = Config.from_dict(
        {
            "search": {
                "mode": "semantic",
                "provider": "openrouter",
                "model": "openai/text-embedding-3-small",
            }
        },
        tmp_path,
    )
    assert config.search.mode == "semantic"
    assert config.search.provider == "openrouter"
    assert config.search.model == "openai/text-embedding-3-small"


def test_unknown_mode_loads_as_keyword_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        config = Config.from_dict({"search": {"mode": "fuzzy"}}, tmp_path)
    assert config.search.mode == "keyword"
    assert "fuzzy" in caplog.text


def test_unknown_provider_loads_as_none_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        config = Config.from_dict(
            {"search": {"mode": "semantic", "provider": "voyage"}}, tmp_path
        )
    assert config.search.provider is None
    assert config.search.mode == "semantic"
    assert "voyage" in caplog.text


def test_empty_model_is_none(tmp_path: Path) -> None:
    config = Config.from_dict({"search": {"model": ""}}, tmp_path)
    assert config.search.model is None


def test_normalize_keeps_the_table(tmp_path: Path) -> None:
    layer = {"search": {"mode": "semantic", "provider": "ollama", "model": "x"}}
    assert normalize_v2(layer, tmp_path)[0]["search"] == layer["search"]


def test_merge_project_mode_inherits_org_provider_and_model(tmp_path: Path) -> None:
    org = normalize_v2({"search": {"provider": "openai", "model": "m"}}, tmp_path)[0]
    project = normalize_v2({"search": {"mode": "semantic"}}, tmp_path)[0]
    config = Config.from_dict(merge_v2(org, project), tmp_path)
    assert config.search == SearchConfig("semantic", "openai", "m")


def test_merge_project_provider_inherits_org_mode(tmp_path: Path) -> None:
    org = normalize_v2(
        {"search": {"mode": "semantic", "provider": "openai"}}, tmp_path
    )[0]
    project = normalize_v2(
        {"search": {"provider": "ollama", "model": "nomic"}}, tmp_path
    )[0]
    config = Config.from_dict(merge_v2(org, project), tmp_path)
    assert config.search == SearchConfig("semantic", "ollama", "nomic")


def test_policy_allowlists() -> None:
    from whygraph.portal import policy

    layer = {"search": {"mode": "semantic", "provider": "openai", "model": "m"}}
    assert policy.filter_layer(layer, policy.IMPORT_ALLOWLIST) == (
        {},
        ["search"],
    )
    assert "search" not in policy.ORG_ONLY_KEYS
    assert policy.filter_layer(layer, policy.LINKED_PUT_ALLOWLIST)[0] == {}
    for allowlist in (
        policy.PUT_ALLOWLIST,
        policy.PRODUCTION_PUT_ALLOWLIST,
        policy.DEFAULTS_ALLOWLIST,
    ):
        assert allowlist["search"] == {"mode": True, "provider": True, "model": True}
        assert policy.filter_layer(layer, allowlist) == (layer, [])


def test_invalid_values() -> None:
    from whygraph.portal.policy import invalid_values

    assert invalid_values({"search": {"mode": "semantic", "provider": "ollama"}}) == {}
    assert invalid_values({"search": {"mode": None, "provider": None}}) == {}
    found = invalid_values({"search": {"mode": "fuzzy", "provider": "voyage"}})
    assert found == {
        "search.mode": "must be one of keyword, semantic",
        "search.provider": "must be one of openai, openrouter, ollama",
    }
    stored = {"search": {"mode": "fuzzy"}}
    assert invalid_values(stored, stored) == {}


def test_import_drops_the_search_table(tmp_path: Path) -> None:
    from whygraph.portal.policy import preview_import

    (tmp_path / "whygraph.toml").write_text('[search]\nmode = "semantic"\n')
    preview = preview_import(tmp_path)
    assert "search" not in preview.layer
    assert "search" in {d["key"] for d in preview.dropped}
