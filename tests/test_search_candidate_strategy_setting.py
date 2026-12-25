"""``search_candidate_strategy`` sets the strategy of a search that names none,
and ``mempalace search --strategy`` names one."""

import json
import sys
from unittest.mock import patch

import pytest

from mempalace import cli
from mempalace.config import SEARCH_CANDIDATE_STRATEGIES, MempalaceConfig
from mempalace.palace import get_collection
from mempalace.searcher import _CANDIDATE_MERGERS, SearchError, search, search_memories

ENV = "MEMPALACE_SEARCH_CANDIDATE_STRATEGY"
QUERY = "ERR_4471 export timeout"
TARGET = "Gardening log: tomatoes, basil, compost. Margin scribble ERR_4471 near the rain gauge."


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)


@pytest.fixture
def palace(tmp_path):
    """Twelve drawers about the topic of ``QUERY``, and one about something
    else that is the only drawer holding its identifier."""
    path = str(tmp_path / "palace")
    documents = [
        f"Export timeout number {word}"
        for word in "one two three four five six seven eight nine ten eleven twelve".split()
    ]
    col = get_collection(path, create=True)
    col.upsert(
        ids=[f"near{i}" for i in range(12)] + ["target"],
        documents=documents + [TARGET],
        metadatas=[
            {"wing": "w", "room": "r", "source_file": f"/notes/near{i}.md"} for i in range(12)
        ]
        + [{"wing": "w", "room": "garden", "source_file": "/notes/garden.md"}],
    )
    return path


def _sources(result):
    assert "error" not in result, result
    return [hit["source_file"] for hit in result["results"]]


def _write_config(value):
    config_dir = MempalaceConfig()._config_dir
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "config.json"
    path.write_text(json.dumps({"search_candidate_strategy": value}), encoding="utf-8")
    return path


# ── The setting ───────────────────────────────────────────────────────


def _config(tmp_path, payload):
    (tmp_path / "config.json").write_text(json.dumps(payload), encoding="utf-8")
    return MempalaceConfig(config_dir=str(tmp_path))


def test_the_default_is_vector(tmp_path):
    assert _config(tmp_path, {}).search_candidate_strategy == "vector"


def test_the_setting_accepts_every_strategy_search_knows():
    assert set(SEARCH_CANDIDATE_STRATEGIES) == set(_CANDIDATE_MERGERS)


def test_env_wins_over_config_and_a_blank_env_counts_as_unset(tmp_path, monkeypatch):
    config = _config(tmp_path, {"search_candidate_strategy": " Union "})
    assert config.search_candidate_strategy == "union"
    monkeypatch.setenv(ENV, "  ")
    assert config.search_candidate_strategy == "union"
    monkeypatch.setenv(ENV, "LEXICAL")
    assert config.search_candidate_strategy == "lexical"


@pytest.mark.parametrize("bad", ["", "hybrid", 3, None, ["union"]])
def test_an_unknown_value_raises_and_names_the_setting(tmp_path, bad):
    with pytest.raises(ValueError, match="search_candidate_strategy=.*use one of: vector, union"):
        _config(tmp_path, {"search_candidate_strategy": bad}).search_candidate_strategy


# ── Library and MCP tool ──────────────────────────────────────────────


def test_a_configured_union_finds_the_drawer_vector_candidates_miss(palace, monkeypatch):
    assert "garden.md" not in _sources(search_memories(QUERY, palace, n_results=2))

    monkeypatch.setenv(ENV, "union")
    assert "garden.md" in _sources(search_memories(QUERY, palace, n_results=2))


def test_config_json_sets_the_default(palace):
    path = _write_config("union")
    try:
        assert "garden.md" in _sources(search_memories(QUERY, palace, n_results=2))
    finally:
        path.unlink()


def test_an_explicit_strategy_wins_over_the_setting(palace, monkeypatch):
    monkeypatch.setenv(ENV, "union")
    explicit = search_memories(QUERY, palace, n_results=2, candidate_strategy="vector")
    assert "garden.md" not in _sources(explicit)


def test_an_unknown_setting_is_reported_not_ignored(palace, monkeypatch):
    monkeypatch.setenv(ENV, "uniom")
    result = search_memories(QUERY, palace)
    assert "MEMPALACE_SEARCH_CANDIDATE_STRATEGY='uniom'" in result["error"]
    assert result["results"] == []


def test_a_configured_lexical_default_does_not_break_media_search(palace, monkeypatch):
    # An explicit lexical strategy is refused there; a default is not a request.
    monkeypatch.setenv(ENV, "lexical")
    from mempalace.searcher import media_search

    with patch.object(media_search, "search_with_media", return_value={"results": []}) as called:
        assert search_memories(QUERY, palace, include_media=True) == {"results": []}
    called.assert_called_once()


def test_the_mcp_tool_uses_the_setting(palace, monkeypatch):
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", MempalaceConfig(palace_path=palace))
    monkeypatch.setattr(mcp_server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(mcp_server, "_vector_disabled", False)
    assert "garden.md" not in _sources(mcp_server.tool_search(QUERY, limit=2))

    monkeypatch.setenv(ENV, "union")
    assert "garden.md" in _sources(mcp_server.tool_search(QUERY, limit=2))
    explicit = mcp_server.tool_search(QUERY, limit=2, candidate_strategy="vector")
    assert "garden.md" not in _sources(explicit)


def test_tool_descriptions_name_the_setting_as_the_default():
    from mempalace import mcp_light_server, mcp_server

    full = mcp_server.TOOLS["mempalace_search"]["input_schema"]["properties"]
    light = mcp_light_server.LIGHT_TOOLS["palace_query"]["input_schema"]["properties"]
    for properties in (full, light):
        schema = properties["candidate_strategy"]
        assert schema["enum"] == list(SEARCH_CANDIDATE_STRATEGIES)
        assert "search_candidate_strategy" in schema["description"]


@pytest.mark.parametrize("configured", [False, True])
def test_a_hub_answers_a_keyword_search_after_a_model_change(
    tmp_path, monkeypatch, capsys, configured
):
    # ``cli_compatible`` is what a hub runs for ``mempalace search``. It has to
    # answer what the direct CLI search and the MCP tool answer.
    from mempalace import mcp_server, palace as palace_module

    path = str(tmp_path / "exact")
    col = get_collection(path, create=True, backend="sqlite_exact")
    col.upsert(
        ids=["t"], documents=[TARGET], metadatas=[{"wing": "w", "source_file": "/garden.md"}]
    )
    col.close()
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "embeddinggemma")
    monkeypatch.setattr(palace_module, "_VALIDATED_IDENTITY", set())
    monkeypatch.setattr(mcp_server, "_config", MempalaceConfig(palace_path=path))
    monkeypatch.setattr(mcp_server, "_collection_cache", None)

    refused = mcp_server.tool_search("ERR_4471", cli_compatible=True)
    assert refused["error"] == "Embedder identity mismatch"

    arguments = {} if configured else {"candidate_strategy": "lexical"}
    if configured:
        monkeypatch.setenv(ENV, "lexical")
    search("ERR_4471", path, **arguments)
    direct = capsys.readouterr().out
    assert "garden.md" in direct
    assert _sources(mcp_server.tool_search("ERR_4471", **arguments)) == ["garden.md"]
    assert mcp_server.tool_search("ERR_4471", cli_compatible=True, **arguments) == {
        "query": "ERR_4471",
        "cli_output": direct,
    }


def test_a_hub_reports_an_unknown_setting_and_a_missing_palace(tmp_path, monkeypatch):
    from mempalace import mcp_server

    config = MempalaceConfig(palace_path=str(tmp_path / "absent"))
    monkeypatch.setattr(mcp_server, "_config", config)
    missing = mcp_server.tool_search(QUERY, cli_compatible=True, candidate_strategy="lexical")
    assert missing["error"] == "No palace found"
    monkeypatch.setenv(ENV, "uniom")
    unknown = mcp_server.tool_search(QUERY, cli_compatible=True)
    assert "MEMPALACE_SEARCH_CANDIDATE_STRATEGY='uniom'" in unknown["error"]


# ── CLI ───────────────────────────────────────────────────────────────


def test_cli_strategy_option_reaches_the_search(palace, monkeypatch, capsys):
    argv = ["mempalace", "--palace", palace, "search", QUERY, "--results", "2"]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert "garden.md" not in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", [*argv, "--strategy", "union"])
    cli.main()
    out = capsys.readouterr().out
    assert "garden.md" in out
    assert "ERR_4471 near the rain gauge" in out


def test_cli_uses_the_setting_and_an_explicit_strategy_wins(palace, monkeypatch, capsys):
    monkeypatch.setenv(ENV, "union")
    search(QUERY, palace, n_results=2)
    assert "garden.md" in capsys.readouterr().out
    search(QUERY, palace, n_results=2, candidate_strategy="vector")
    assert "garden.md" not in capsys.readouterr().out


def test_cli_union_returns_what_the_library_returns(palace, capsys):
    search(QUERY, palace, n_results=3, candidate_strategy="union")
    lines = capsys.readouterr().out.splitlines()
    printed = [line.split("Source: ")[1] for line in lines if "Source: " in line]
    expected = _sources(search_memories(QUERY, palace, n_results=3, candidate_strategy="union"))
    assert printed == expected
    assert sum("cosine_sim=" in line for line in lines) == 3


def test_cli_lexical_prints_no_similarity_and_says_the_cutoff_is_ignored(palace, capsys):
    search("ERR_4471", palace, candidate_strategy="lexical", max_distance=0.1)
    out = capsys.readouterr().out
    assert "garden.md" in out
    assert "Match:  bm25=" in out
    assert "_sim=" not in out
    assert "--max-distance is ignored" in out


def test_cli_union_applies_the_distance_cutoff(palace, capsys):
    search(QUERY, palace, n_results=2, candidate_strategy="union", max_distance=0.0001)
    out = capsys.readouterr().out
    assert "No results within --max-distance 0.0001" in out
    assert "weaker match(es) dropped" in out


def test_cli_says_when_the_keyword_lookup_failed(palace, capsys):
    result = {"results": [], "candidate_strategy_fallback": "lexical_search_failed"}
    with patch("mempalace.searcher.search_memories", return_value=result):
        search(QUERY, palace, candidate_strategy="union")
    assert "the keyword lookup failed" in capsys.readouterr().out


def test_cli_reports_an_unknown_setting(palace, monkeypatch, capsys):
    monkeypatch.setenv(ENV, "uniom")
    with pytest.raises(SearchError):
        search(QUERY, palace)
    assert "MEMPALACE_SEARCH_CANDIDATE_STRATEGY='uniom'" in capsys.readouterr().err


def test_cli_reports_a_search_error(palace, capsys):
    with (
        patch("mempalace.searcher.search_memories", return_value={"error": "boom", "results": []}),
        pytest.raises(SearchError, match="boom"),
    ):
        search(QUERY, palace, candidate_strategy="union")
    assert "boom" in capsys.readouterr().out


def test_cli_error_prints_the_hint(palace, capsys):
    error = {"error": "no keyword search here", "hint": "Use vector.", "results": []}
    with (
        patch("mempalace.searcher.search_memories", return_value=error),
        pytest.raises(SearchError),
    ):
        search(QUERY, palace, candidate_strategy="union")
    assert "Use vector." in capsys.readouterr().out


@pytest.mark.parametrize("strategy", ["union", "lexical"])
def test_cli_says_when_a_date_window_was_not_searched_in_full(tmp_path, capsys, strategy):
    path = str(tmp_path / "dated")
    ids = [f"old{i}" for i in range(30)] + ["new"]
    get_collection(path, create=True).upsert(
        ids=ids,
        documents=[f"deploy note {i}" for i in range(30)]
        + ["Gardening log about tomatoes and compost, with one late deploy at the very end."],
        metadatas=[
            {
                "wing": "w",
                "room": "r",
                "source_file": f"/notes/{name}.md",
                "filed_at": "2026-05-01T00:00:00" if name == "new" else "2026-01-01T00:00:00",
            }
            for name in ids
        ],
    )
    notice = "only the best matches were checked against the dates"
    search("deploy", path, n_results=1, since="2026-04-01", candidate_strategy=strategy)
    out = capsys.readouterr().out
    assert "No results found" in out
    assert notice in out
    search("deploy", path, n_results=11, since="2026-04-01", candidate_strategy=strategy)
    out = capsys.readouterr().out
    assert "new.md" in out
    assert notice not in out


@pytest.mark.parametrize("extra", [{"include_media": True}, {"query_task": "code"}])
def test_cli_refuses_a_keyword_strategy_for_media_and_code_search(palace, extra):
    with pytest.raises(SearchError, match="--strategy cannot be combined"):
        search(QUERY, palace, candidate_strategy="union", **extra)


def test_cli_explains_a_missing_palace(tmp_path, capsys):
    with pytest.raises(SearchError, match="No palace found"):
        search(QUERY, str(tmp_path / "absent"), candidate_strategy="union")
    assert "No palace found" in capsys.readouterr().out
