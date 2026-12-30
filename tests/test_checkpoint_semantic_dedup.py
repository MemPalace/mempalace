"""Opting out of semantic checkpoint filtering preserves writer behavior."""

import pytest

from mempalace import mcp_light_server as light, mcp_server as mcp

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
