"""Dispatch: the wing check on a granted tool's arguments, by unit and over HTTP."""

import json

import pytest
from _acl_helpers import key

from mempalace import acl

pytestmark = pytest.mark.acl_integration


G1 = "tok-g1"


KEYS = [key("g1", G1, wings=["alpha"])]


# read tools check read wings, write tools check write wings ----------------------------------
def test_scoped_args_checks_read_tools_against_read_wings_and_writes_against_write_wings():
    """No allowed read tool carries a wing argument in PR 1 (they are all pending), but
    ``scoped_args`` is what PR 2 will use for them, so pin it now with tools taken
    straight from the policy table: a read tool needs the wing in ``scope.read``, a
    write tool needs it in ``scope.write``."""
    read_tool, write_tool = "mempalace_list_rooms", "mempalace_add_drawer"
    from mempalace.tool_capabilities import ACL_POLICY, classify_tool

    assert ACL_POLICY[read_tool][1] == ACL_POLICY[write_tool][1] == "wing"
    assert (classify_tool(read_tool), classify_tool(write_tool)) == ("read", "write")
    rw = acl.Scope("locked", "rw", read=frozenset({"alpha"}), write=frozenset({"alpha"}))
    read_only = acl.Scope("locked", "ro", read=frozenset({"alpha"}), write=frozenset())
    write_only = acl.Scope("locked", "wo", read=frozenset(), write=frozenset({"alpha"}))
    ask = {"wing": "Alpha"}  # normalized on the way through
    assert acl.scoped_args(rw, read_tool, ask)["wing"] == "alpha"
    assert acl.scoped_args(rw, write_tool, ask)["wing"] == "alpha"
    assert acl.scoped_args(read_only, read_tool, ask)["wing"] == "alpha"
    assert acl.scoped_args(read_only, write_tool, ask) is None
    assert acl.scoped_args(write_only, read_tool, ask) is None
    assert acl.scoped_args(write_only, write_tool, ask)["wing"] == "alpha"
    assert acl.scoped_args(read_only, read_tool, {"wing": "beta"}) is None


# wing membership is exact --------------------------------------------------------------------
def _call(port, token, name, arguments):
    from _acl_golden import post

    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    return post(port, body, token=token)


@pytest.mark.parametrize(
    "wing", ["alph", "alp", "alpha2", "alphabeta", "a", "xalpha", "_alpha_beta"]
)
def test_wing_membership_is_exact_not_by_prefix(serve_with, wing):
    port, _ = serve_with(KEYS)
    drawer = {"room": "r", "content": "c"}
    diary = {"agent_name": "x", "entry": "e"}
    for tool_name, rest in (("mempalace_add_drawer", drawer), ("mempalace_diary_write", diary)):
        got = _call(port, G1, tool_name, {**rest, "wing": wing})
        ghost = _call(port, G1, tool_name, {**rest, "wing": "no_such_wing"})
        assert got == ghost  # forbidden and nonexistent are byte-equal
        assert json.loads(got[1])["error"]["message"] == "Invalid params: wing not available"
        assert "result" in json.loads(_call(port, G1, tool_name, {**rest, "wing": "alpha"})[1])


# a refusal before the handler runs ------------------------------------------------------------
LOCKED = acl.Scope("locked", "g1", read=frozenset({"alpha"}), write=frozenset({"alpha"}))
ADD = {"name": "mempalace_add_drawer", "arguments": {"wing": "alpha", "room": "r", "content": "c"}}
GENERIC = "Tool unavailable: the palace refused this call"
PALACE = "/srv/secret-palace"


def _refusal(code, message, **data):
    return {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message, "data": data}}


PEER = _refusal(
    -32001,
    "Peer MCP writer active; this server is read-only for mutating tools",
    tool="mempalace_add_drawer",
    palace=PALACE,
    reason="held by pid 4242: python -m mempalace daemon --palace " + PALACE,
    failure_kind="peer_contention",
    holder_pid=4242,
    holder="daemon",
)
REFUSALS = {
    "_mcp_peer_writer_refusal": PEER,
    "_mcp_sqlite_integrity_refusal": _refusal(
        -32002,
        "Palace SQLite integrity check failed; refusing tool call until the palace is repaired",
        palace=PALACE,
        sqlite_path=PALACE + "/chroma.sqlite3",
        errors=["*** in database main ***"],
    ),
    "_mcp_diverged_index_refusal": _refusal(
        -32004,
        "Palace vector index is diverged; refusing the write until it is rebuilt",
        palace=PALACE,
        vector_disabled_reason="segment " + PALACE + "/abc holds 803 of 820",
    ),
}
GATES = (
    "_mcp_read_only_refusal",
    "_mcp_sqlite_integrity_refusal",
    "_mcp_stale_library_refusal",
    "_mcp_diverged_index_refusal",
    "_mcp_peer_writer_refusal",
)


def _refuse_with(monkeypatch, gate):
    import mempalace.mcp_server as mcp

    for name in GATES:
        refusal = REFUSALS.get(name) if name == gate else None
        monkeypatch.setattr(mcp, name, lambda req_id, tool_name, r=refusal: r)
    return mcp


@pytest.mark.parametrize("gate", sorted(REFUSALS))
def test_a_locked_key_gets_one_generic_refusal_and_admin_the_real_one(monkeypatch, gate):
    """Refusal text and data name the palace path, the lock holder and diagnostics."""
    mcp = _refuse_with(monkeypatch, gate)
    acl.enable()
    with acl.request_scope(LOCKED):
        locked, result = mcp.call_tool(1, ADD)
    with acl.request_scope(acl.ADMIN):
        admin = mcp.call_tool(1, ADD)

    code = REFUSALS[gate]["error"]["code"]
    assert result is None
    assert json.dumps(locked) == json.dumps(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": GENERIC}}
    )
    for secret in (PALACE, "4242", "daemon", "python -m", "data"):
        assert secret not in json.dumps(locked)
    assert admin == (REFUSALS[gate], None)


# a write the daemon's lease refused ----------------------------------------------------------
@pytest.mark.parametrize("scope_kind", ["locked", "admin"])
def test_only_an_unscoped_caller_forwards_a_refused_write_to_the_daemon(monkeypatch, scope_kind):
    """The daemon runs a forwarded call with no scope: no wing check on its result, no
    generic error. A locked caller gets the generic refusal instead."""
    from mempalace import daemon_forward

    mcp = _refuse_with(monkeypatch, "_mcp_peer_writer_refusal")
    forwarded = []
    monkeypatch.setattr(
        daemon_forward,
        "forward_write",
        lambda *a, **kw: forwarded.append(a) or (None, {"success": True}),
    )
    acl.enable()
    with acl.request_scope(LOCKED if scope_kind == "locked" else acl.ADMIN):
        got = mcp.call_tool(1, ADD, forward_refused_writes=True)

    if scope_kind == "locked":
        assert got == (
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32001, "message": GENERIC}},
            None,
        )
        assert forwarded == []
    else:
        assert got == (None, {"success": True})
        assert len(forwarded) == 1
