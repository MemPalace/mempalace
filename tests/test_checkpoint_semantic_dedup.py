"""Opting out of semantic checkpoint filtering preserves writer behavior."""

import pytest

from mempalace import mcp_light_server as light, mcp_server as mcp
from mempalace.backends import get_backend
from mempalace.config import MempalaceConfig
from mempalace.palace import get_collection

OLD = {"wing": "ops", "room": "policy", "content": "Keep the daily archive for 14 days."}
NEW = {**OLD, "content": "Keep the daily archive for 30 days."}
TOOL = "mempalace_checkpoint"


@pytest.fixture
def writer(monkeypatch):
    calls = []
    seen = set()

    def write(*, wing, room, content, added_by):
        calls.append((wing, room, content, added_by))
        key = (wing, room, content)
        if key in seen:
            return {"success": True, "reason": "already_exists", "drawer_id": "existing"}
        seen.add(key)
        return {"success": True, "drawer_id": f"new-{len(seen)}"}

    monkeypatch.setattr(mcp, "tool_add_drawer", write)
    monkeypatch.setattr(mcp, "tool_diary_write", lambda **kwargs: {"diary": kwargs})

    def unexpected(*args, **kwargs):
        pytest.fail("The disabled similarity check was called")

    monkeypatch.setattr(mcp, "tool_check_duplicate", unexpected)
    return calls


@pytest.mark.parametrize("options", [{}, {"semantic_dedup": True}])
def test_checkpoint_still_checks_similarity_by_default(monkeypatch, writer, options):
    probes = []

    def match(content, threshold):
        probes.append((content, threshold))
        return {"is_duplicate": True, "matches": [{"similarity": threshold}]}

    monkeypatch.setattr(mcp, "tool_check_duplicate", match)
    result = mcp.tool_checkpoint([NEW], None, 0.94, "client", **options)
    assert probes == [(NEW["content"], 0.94)]
    assert result == {
        "added": [],
        "duplicates": [{"room": "policy", "matches": [{"similarity": 0.94}]}],
        "errors": [],
    }
    assert not writer


def test_checkpoint_similarity_error_still_files(monkeypatch, writer):
    monkeypatch.setattr(mcp, "tool_check_duplicate", lambda *a, **kw: {"error": "index"})
    result = mcp.tool_checkpoint([OLD])
    assert len(writer) == len(result["added"]) == 1


def test_checkpoint_revisions_and_retries(writer):
    result = mcp.tool_checkpoint(
        [OLD, NEW, OLD, {**OLD, "room": "history"}, {**OLD, "wing": "dev"}],
        semantic_dedup=False,
        dedup_threshold=0.0,
    )
    assert [entry["drawer_id"] for entry in result["added"]] == [
        "new-1",
        "new-2",
        "existing",
        "new-3",
        "new-4",
    ]
    assert result["added"][2]["reason"] == "already_exists"
    assert result["errors"] == result["duplicates"] == []
    assert len(writer) == 5


def test_checkpoint_sqlite_preserves_revisions_and_retries_after_reopen(tmp_path, monkeypatch):
    palace_path = str(tmp_path / "palace")
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "sqlite_exact")
    monkeypatch.setattr(mcp, "_config", MempalaceConfig(tmp_path / "config", palace_path))
    monkeypatch.setattr(mcp, "_collection_cache", None)

    def checkpoint(request_id, items):
        error, result = mcp.call_tool(
            request_id,
            {"name": TOOL, "arguments": {"items": items, "semantic_dedup": False}},
        )
        assert error is None, error
        assert result["errors"] == result["duplicates"] == []
        assert len(result["added"]) == len(items)
        assert mcp._collection_cache is None  # The request released its lease and closed storage.
        return result["added"]

    def stored_documents():
        try:
            collection = get_collection(palace_path, create=False, read_only=True)
            rows = collection.get(include=["documents"])
            return collection.count(), dict(zip(rows.ids, rows.documents))
        finally:
            get_backend("sqlite_exact").close_palace(palace_path)

    original, revision, repeated = checkpoint(1, [OLD, NEW, OLD])
    original_id = original["drawer_id"]
    revision_id = revision["drawer_id"]
    assert original_id != revision_id
    assert repeated["reason"] == "already_exists"
    assert repeated["drawer_id"] == original_id
    expected = (2, {original_id: OLD["content"], revision_id: NEW["content"]})
    assert stored_documents() == expected

    (reopened_retry,) = checkpoint(2, [OLD])
    assert reopened_retry["reason"] == "already_exists"
    assert reopened_retry["drawer_id"] == original_id
    assert stored_documents() == expected


def test_checkpoint_opt_out_preserves_errors_and_diary(writer):
    diary = {"agent_name": "test-agent", "entry": "Reviewed retention."}
    result = mcp.tool_checkpoint([OLD, {}, NEW], semantic_dedup=False, diary=diary)
    assert len(result["added"]) == 2
    assert len(result["errors"]) == 1
    assert result["diary"]["diary"]["entry"] == diary["entry"]
    assert [call[3] for call in writer] == ["test-agent", "test-agent"]


@pytest.mark.parametrize("bad", ["false", 0, {}, None])
def test_direct_handler_requires_boolean_before_filing(writer, bad):
    result = mcp.tool_checkpoint([NEW], semantic_dedup=bad)
    assert "error" in result
    assert not writer


def test_checkpoint_retains_threshold_validation(writer):
    result = mcp.tool_checkpoint([NEW], semantic_dedup=False, dedup_threshold="bad")
    assert "error" in result
    assert not writer


def test_full_schema_and_coercion(writer):
    props = mcp.TOOLS[TOOL]["input_schema"]["properties"]
    assert props["semantic_dedup"]["type"] == "boolean"
    assert props["semantic_dedup"]["default"] is True
    args = mcp.validate_tool_arguments(TOOL, {"items": [NEW], "semantic_dedup": "false"})
    assert args["semantic_dedup"] is False
    assert mcp.TOOLS[TOOL]["handler"](**args)["added"]
    assert len(writer) == 1
    with pytest.raises(mcp.ToolArgumentError):
        mcp.validate_tool_arguments(TOOL, {"semantic_dedup": "unknown"})


def test_structured_light_checkpoint_and_hub_forwarding(monkeypatch, writer):
    monkeypatch.setattr(light, "_get_mcp_server", lambda: mcp)
    props = light.LIGHT_TOOLS["palace_exec"]["input_schema"]["properties"]
    assert props["semantic_dedup"]["type"] == "boolean"
    assert props["dedup_threshold"]["type"] == "number"
    params = {
        "action": "checkpoint",
        "items": [NEW],
        "added_by": "client",
        "semantic_dedup": False,
        "dedup_threshold": 0.93,
    }
    response = light.tool_palace_exec(dict(params))
    assert response["added"] and writer[0][3] == "client"
    request = {"id": 2, "params": {"name": "palace_exec", "arguments": dict(params)}}
    translated = light._rewrite_tools_call_for_hub(request)["params"]
    assert translated["name"] == TOOL
    assert translated["arguments"]["semantic_dedup"] is False
    assert translated["arguments"]["dedup_threshold"] == 0.93


def test_writer_failure_does_not_skip_later_items(monkeypatch, writer):
    def fail_first(*, wing, room, content, added_by):
        if content == OLD["content"]:
            return {"success": False, "error": "write refused"}
        return {"success": True, "drawer_id": "other"}

    monkeypatch.setattr(mcp, "tool_add_drawer", fail_first)
    result = mcp.tool_checkpoint([OLD, NEW], semantic_dedup=False)
    assert result["errors"] == [{"success": False, "error": "write refused"}]
    assert result["added"] == [{"success": True, "drawer_id": "other"}]


def test_light_rejects_invalid_option_before_filing(monkeypatch, writer):
    monkeypatch.setattr(light, "_get_mcp_server", lambda: mcp)
    result = light.tool_palace_exec(
        {"action": "checkpoint", "items": [NEW], "semantic_dedup": "sometimes"}
    )
    assert "error" in result and not writer
