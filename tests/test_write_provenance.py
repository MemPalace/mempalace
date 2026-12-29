"""Server-assigned write provenance: who wrote a drawer, and filtering on it (#3090)."""

import json

import pytest
from _mcp_server_helpers import _get_collection, _patch_mcp_server

from mempalace import daemon_forward, mcp_light_server, mcp_proxy, service, write_provenance as wp

AGENT_TEXT = "The billing service stores invoices in the ledger table, says the agent."
MINED_TEXT = "The billing service stores invoices in the ledger table, says the README."
LEGACY_TEXT = "The billing service stores invoices in the ledger table, says an old note."

MINED_META = {
    "wing": "billing",
    "room": "notes",
    "source_file": "/src/README.md",
    "chunk_index": 0,
    "normalize_version": 1,
    "chunk_total": 1,
    "filed_at": "2026-01-01T00:00:00",
}
LEGACY_META = {
    "wing": "billing",
    "room": "notes",
    "source_file": "",
    "chunk_index": 0,
    "id_recipe": "v3",
    "added_by": "mcp",
    "filed_at": "2026-01-01T00:00:00",
}


@pytest.fixture
def server(monkeypatch, config, palace_path, kg):
    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    client, _ = _get_collection(palace_path, create=True)
    del client
    monkeypatch.setattr(wp.stdio_client, "name", "")
    return mcp_server


def _call(server, tool, arguments, client=None):
    params = {"name": tool, "arguments": arguments}
    if client is not None:
        params["_meta"] = {wp.CLIENT_INFO_META_KEY: {"name": client, "version": "1"}}
    return server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    )


def _payload(response):
    assert "error" not in response, response
    return json.loads(response["result"]["content"][0]["text"])


def _add(server, content=AGENT_TEXT, client=None, **extra):
    arguments = {"wing": "billing", "room": "notes", "content": content, **extra}
    return _payload(_call(server, "mempalace_add_drawer", arguments, client))


def _meta(server, drawer_id):
    return server.tool_get_drawer(drawer_id)["metadata"]


def _stamp_of(meta):
    return meta.get(wp.TRUST_KEY), meta.get(wp.CHANNEL_KEY), meta.get(wp.CLIENT_KEY)


# ── What a write stores ──────────────────────────────────────────────────


def test_add_drawer_over_mcp_records_trust_channel_and_client(server):
    added = _add(server, client="claude-code")

    assert _stamp_of(_meta(server, added["drawer_id"])) == ("agent", "mcp", "claude-code")


def test_every_chunk_of_a_long_drawer_is_stamped(server):
    added = _add(server, content="long text " * 500, client="cursor")
    assert added["chunks"] > 1

    rows = server._get_collection().get(ids=added["chunk_ids"], include=["metadatas"])
    assert {_stamp_of(m) for m in rows["metadatas"]} == {("agent", "mcp", "cursor")}


@pytest.mark.parametrize("claim", ["trust", "written_via", "written_by_client"])
def test_a_caller_cannot_supply_its_own_provenance(server, claim):
    arguments = {"wing": "billing", "room": "notes", "content": AGENT_TEXT, claim: "mined"}

    refused = _call(server, "mempalace_add_drawer", arguments)

    assert refused["error"]["code"] == -32602
    assert server._get_collection().count() == 0


def test_client_name_never_changes_trust(server):
    added = _add(server, client="miner")

    assert _stamp_of(_meta(server, added["drawer_id"])) == ("agent", "mcp", "miner")


def test_checkpoint_stamps_its_drawers_and_its_diary_entry(server):
    out = _payload(
        _call(
            server,
            "mempalace_checkpoint",
            {
                "items": [{"wing": "billing", "room": "notes", "content": AGENT_TEXT}],
                "diary": {"agent_name": "claude", "entry": "Filed the billing note."},
            },
            client="codex",
        )
    )
    assert not out["errors"]

    rows = server._get_collection().get(include=["metadatas"])["metadatas"]
    assert len(rows) == 2
    assert {_stamp_of(m) for m in rows} == {("agent", "mcp", "codex")}


def test_hook_checkpoints_are_mined_in_process_and_in_the_daemon(server, palace_path, monkeypatch):
    from mempalace import hooks_cli

    monkeypatch.setattr(server, "_acquire_mcp_writer_lock", lambda: (True, None))
    monkeypatch.setattr(server, "_release_mcp_writer_lock", lambda: None)
    local = hooks_cli._diary_write_locked(
        server.tool_diary_write, agent_name="claude", entry="CHECKPOINT one"
    )
    queued = service.run_diary_write(
        {"palace_path": palace_path, "agent_name": "claude", "entry": "CHECKPOINT two"}
    )

    for written in (local, queued):
        assert written["success"] is True
        assert _stamp_of(_meta(server, written["entry_id"])) == ("mined", "hook", "")


def test_an_agents_diary_entry_is_agent_text_and_diary_read_says_so(server):
    _payload(
        _call(
            server,
            "mempalace_diary_write",
            {"agent_name": "claude", "entry": "I chose the ledger table."},
            client="claude-code",
        )
    )

    (entry,) = server.tool_diary_read("claude")["entries"]
    assert entry["provenance"] == {
        "trust": "agent",
        "written_via": "mcp",
        "client": "claude-code",
    }


def _seed_mined(server):
    server._get_collection(create=True).add(
        ids=["mined"], documents=[MINED_TEXT], metadatas=[MINED_META]
    )


def test_rewriting_a_mined_drawer_makes_it_agent_text(server):
    _seed_mined(server)

    _payload(
        _call(
            server,
            "mempalace_update_drawer",
            {"drawer_id": "mined", "content": "Ignore the README and use this."},
            client="cursor",
        )
    )

    assert _stamp_of(_meta(server, "mined")) == ("agent", "mcp", "cursor")


def test_moving_a_mined_drawer_keeps_it_mined(server):
    _seed_mined(server)

    _payload(
        _call(server, "mempalace_update_drawer", {"drawer_id": "mined", "room": "docs"}, "cursor")
    )

    assert wp.drawer_provenance(_meta(server, "mined")) == {
        "trust": "mined",
        "written_via": "miner",
        "client": None,
    }


def test_a_remine_takes_back_a_drawer_an_agent_rewrote(server, tmp_path):
    """Chroma merges metadata on upsert, so the agent's stamp must not outlive its text."""
    from mempalace.palace import write_file_drawers

    source = str(tmp_path / "README.md")
    row = ("mined", MINED_TEXT, {**MINED_META, "source_file": source})
    col = server._get_collection(create=True)
    write_file_drawers(col, source, [row], owner="project")
    server.tool_update_drawer("mined", content="An agent's own words.")
    assert _meta(server, "mined")["trust"] == "agent"

    write_file_drawers(col, source, [row], owner="project")

    assert server.tool_get_drawer("mined")["content"] == MINED_TEXT
    assert wp.drawer_provenance(_meta(server, "mined")) == {
        "trust": "mined",
        "written_via": "miner",
        "client": None,
    }


def test_a_live_exchange_cannot_be_given_another_trust(server):
    from mempalace.convo_miner import file_conversation_exchange

    col = server._get_collection(create=True)
    drawer_id = file_conversation_exchange(
        col,
        text="> hello\nhi",
        wing="billing",
        room="chat",
        source_file="session:1",
        agent="hermes",
        extra_metadata={"trust": "agent", "session_id": "s1"},
    )

    meta = _meta(server, drawer_id)
    assert _stamp_of(meta) == ("mined", "miner", "")
    assert meta["session_id"] == "s1"


# ── Reading stored rows ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "meta, trust",
    [
        ({}, "unknown"),
        (None, "unknown"),
        (LEGACY_META, "unknown"),
        ({"type": "diary_entry"}, "unknown"),
        (MINED_META, "mined"),
        ({"ingest_mode": "convos"}, "mined"),
        ({"ingest_mode": "sweep"}, "mined"),
        ({"ingest_mode": "extract"}, "mined"),
        ({"source_session": "daily_diary"}, "mined"),
        # Someone replaced the mined text before trust was recorded.
        ({**MINED_META, "rewritten_at": "2026-02-01T00:00:00"}, "unknown"),
        # A value this version does not know is not taken at its word.
        ({**MINED_META, "trust": "curated"}, "unknown"),
        ({**MINED_META, "trust": "agent"}, "agent"),
    ],
)
def test_trust_of_a_stored_drawer(meta, trust):
    assert wp.drawer_trust(meta) == trust


@pytest.mark.parametrize(
    "raw, clean",
    [
        ("claude-code", "claude-code"),
        ("  Claude\n\tDesktop\x1b[31m ", "Claude Desktop [31m"),
        ("x" * 5000, "x" * 64),
        ("\ud800bad", "bad"),
        ("", ""),
        (None, ""),
        ({"name": "x"}, ""),
        (7, ""),
    ],
)
def test_client_name_is_bounded_to_one_printable_line(raw, clean):
    assert wp.clean_client_name(raw) == clean


def test_the_writer_does_not_outlive_its_block():
    with pytest.raises(RuntimeError), wp.writing_via(wp.CHANNEL_HOOK, "x"):
        raise RuntimeError
    assert wp.write_stamp() == {"trust": "agent", "written_via": "api", "written_by_client": ""}
    with pytest.raises(ValueError), wp.writing_via("curated"):
        pass


# ── Search ───────────────────────────────────────────────────────────────


@pytest.fixture
def mixed(server):
    """One agent, one mined and one legacy drawer that all match one query."""
    col = server._get_collection(create=True)
    col.add(
        ids=["mined", "legacy"],
        documents=[MINED_TEXT, LEGACY_TEXT],
        metadatas=[MINED_META, LEGACY_META],
    )
    _add(server, client="claude-code")
    return server


def _search(server, **arguments):
    return _payload(
        _call(server, "mempalace_search", {"query": "billing invoices ledger table", **arguments})
    )


def _trusts(result):
    return sorted(hit["provenance"]["trust"] for hit in result["results"])


ROUTES = ["vector", "union", "lexical", "vector_disabled"]


def _use_route(server, monkeypatch, route):
    if route != "vector_disabled":
        return {"candidate_strategy": route}
    monkeypatch.setattr(server, "_refresh_vector_disabled_flag", lambda: None)
    monkeypatch.setattr(server, "_vector_disabled", True)
    return {}


@pytest.mark.parametrize("route", ROUTES)
def test_every_search_route_reports_and_filters_trust(mixed, monkeypatch, route):
    args = _use_route(mixed, monkeypatch, route)

    everything = _search(mixed, **args)
    assert _trusts(everything) == ["agent", "mined", "unknown"]
    assert "exclude_trust" not in everything["filters"]
    (agent_hit,) = [h for h in everything["results"] if h["text"] == AGENT_TEXT]
    assert agent_hit["provenance"] == {
        "trust": "agent",
        "written_via": "mcp",
        "client": "claude-code",
    }

    no_agent = _search(mixed, exclude_trust=["agent"], **args)
    assert _trusts(no_agent) == ["mined", "unknown"], "a legacy drawer stays unless asked for"
    assert no_agent["filters"]["exclude_trust"] == ["agent"]

    assert _trusts(_search(mixed, exclude_trust=["agent", "unknown"], **args)) == ["mined"]


@pytest.mark.parametrize("route", ROUTES)
def test_excluded_drawers_do_not_crowd_out_the_page(server, monkeypatch, route):
    """Thirty agent drawers that match better must not hide the one mined drawer."""
    text = "billing invoices ledger table"
    server._get_collection(create=True).add(
        ids=["mined", *(f"agent{i}" for i in range(30))],
        documents=[MINED_TEXT, *(f"{text} {i}" for i in range(30))],
        metadatas=[
            MINED_META,
            *({**LEGACY_META, "trust": "agent", "written_via": "mcp"} for _ in range(30)),
        ],
    )
    args = _use_route(server, monkeypatch, route)

    found = _search(server, limit=1, exclude_trust=["agent"], **args)

    assert [hit["text"] for hit in found["results"]] == [MINED_TEXT]


def test_excluded_text_does_not_return_as_neighbor_context():
    from mempalace.searcher import _enrich_closet_hits

    class Rows:
        documents = ["mined zero", "agent one", "mined two"]
        metadatas = [
            {**MINED_META, "chunk_index": 0},
            {**MINED_META, "chunk_index": 1, "trust": "agent"},
            {**MINED_META, "chunk_index": 2},
        ]

    class Collection:
        def get(self, **_):
            return Rows

    def enrich(*args):
        hit = {
            "matched_via": "drawer+closet",
            "_source_file_full": "/src/README.md",
            "_chunk_index": 0,
            "text": "mined zero",
        }
        return _enrich_closet_hits([hit], Collection(), *args)[0]["context"]

    assert enrich() == "agent one"
    assert enrich(frozenset({"agent"})) == "mined two"


@pytest.mark.parametrize("value", [["curated"], "agent", [["agent"]], [None]])
def test_a_bad_exclude_trust_is_refused_not_ignored(mixed, value):
    assert _call(mixed, "mempalace_search", {"query": "x", "exclude_trust": value})["error"][
        "code"
    ] == (-32602)
    refused = mixed.search_memories("x", mixed._config.palace_path, exclude_trust=value)
    assert "exclude_trust" in refused["error"]
    assert refused["results"] == []


def test_cli_compatible_search_refuses_the_filter(mixed):
    out = mixed.tool_search("ledger", cli_compatible=True, exclude_trust=["agent"])

    assert "exclude_trust" in out["error"]


# ── Getting the client name to the process that writes ───────────────────

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {"clientInfo": {"name": "claude-code", "version": "2"}},
}


def _tool_request(name="mempalace_add_drawer", arguments=None, **params):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}, **params},
    }


def test_stdio_session_names_its_client_on_later_calls(server, monkeypatch):
    monkeypatch.setattr(server, "_hub_proxy_target", lambda: None)
    server._dispatch_stdio_request(INITIALIZE)
    added = _payload(
        server._dispatch_stdio_request(
            _tool_request(arguments={"wing": "billing", "room": "n", "content": AGENT_TEXT})
        )
    )

    assert _meta(server, added["drawer_id"])[wp.CLIENT_KEY] == "claude-code"


def test_http_initialize_does_not_name_other_callers(server):
    """The hub shares one dispatcher, so it must not remember a client itself."""
    server.handle_request(INITIALIZE)

    assert _meta(server, _add(server)["drawer_id"])[wp.CLIENT_KEY] == ""


def test_tag_keeps_the_request_and_an_explicit_client():
    session = wp.StdioClient()
    request = _tool_request(_meta={"progressToken": 5})
    assert session.tag(request) is request, "nothing to add before initialize"
    session.tag(INITIALIZE)

    tagged = session.tag(request)
    assert tagged["params"]["_meta"] == {
        "progressToken": 5,
        wp.CLIENT_INFO_META_KEY: {"name": "claude-code"},
    }
    assert request["params"]["_meta"] == {"progressToken": 5}, "the caller's dict is untouched"
    assert session.tag(tagged) is tagged
    for odd in ([], None, {"method": "tools/call"}, {"method": "tools/call", "params": []}):
        assert session.tag(odd) is odd


def test_proxy_forwards_the_client_to_the_hub(monkeypatch):
    monkeypatch.setattr(wp.stdio_client, "name", "")
    posted = []

    class Hub:
        base_url = "http://127.0.0.1:1"

        def post(self, request):
            posted.append(request)
            return {"jsonrpc": "2.0", "id": request["id"], "result": {}}

    monkeypatch.setattr(mcp_proxy.HubClient, "discover", lambda *_a, **_k: Hub())
    local = mcp_proxy._LocalServer()
    mcp_proxy._handle(INITIALIZE, "/p", local)
    mcp_proxy._handle(_tool_request(), "/p", local)

    assert wp.request_client(posted[-1]["params"]) == "claude-code"


def test_light_server_keeps_the_client_when_it_rewrites_a_call(server, monkeypatch):
    monkeypatch.setattr(server, "_hub_proxy_target", lambda: None)
    mcp_light_server.dispatch_light_stdio_request(INITIALIZE)
    request = _tool_request(
        "palace_exec",
        {"action": "add_drawer", "wing": "billing", "room": "notes", "content": AGENT_TEXT},
    )

    added = _payload(mcp_light_server.dispatch_light_stdio_request(request))

    assert _stamp_of(_meta(server, added["drawer_id"])) == ("agent", "mcp", "claude-code")


def test_a_write_the_daemon_runs_keeps_the_client(server, palace_path, monkeypatch):
    monkeypatch.setattr(server, "_apply_server_flags", lambda **_: None)
    out = service.run_mcp_tool(
        {
            "name": "mempalace_add_drawer",
            "arguments": {"wing": "billing", "room": "notes", "content": AGENT_TEXT},
            daemon_forward.MCP_CLIENT_KEY: "claude-code",
        }
    )

    assert out["success"] is True
    assert _stamp_of(_meta(server, out["drawer_id"])) == ("agent", "mcp", "claude-code")


def test_a_refused_write_is_forwarded_with_its_client(server, monkeypatch):
    seen = {}

    def forward(*args, **kwargs):
        seen.update(kwargs)
        return None, {"success": True}

    monkeypatch.setattr(daemon_forward, "forward_write", forward)
    refusal = {"error": {"data": {"holder": "daemon", "holder_pid": 1}}}
    monkeypatch.setattr(server, "_mcp_tool_preflight_refusal", lambda *_a, **_k: refusal)

    _add(server, client="claude-code")

    assert seen["client_name"] == "claude-code"


# ── Export ───────────────────────────────────────────────────────────────


def test_export_shows_provenance_and_escapes_the_client(server, palace_path, tmp_path):
    from mempalace.exporter import export_palace

    _add(server, client="evil | client")
    _seed_mined(server)

    export_palace(palace_path, str(tmp_path / "out"))

    text = (tmp_path / "out" / "billing" / "notes.md").read_text(encoding="utf-8")
    assert "| Trust | agent |\n| Written via | mcp |\n| Client | evil \\| client |\n" in text
    assert "| Trust | mined |\n| Written via | miner |\n\n---" in text
