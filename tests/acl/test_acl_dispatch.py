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


# a write the daemon's lease refused ----------------------------------------------------------
@pytest.mark.parametrize("scope_kind", ["locked", "admin"])
def test_only_an_unscoped_caller_forwards_a_refused_write_to_the_daemon(monkeypatch, scope_kind):
    """The daemon runs a forwarded call with no scope: no wing check on its result, no
    generic error. A locked caller keeps the refusal it had before forwarding existed."""
    import mempalace.mcp_server as mcp
    from mempalace import daemon_forward

    refusal = {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {
            "code": -32001,
            "message": "Peer MCP writer active",
            "data": {"failure_kind": "peer_contention", "holder": "daemon", "holder_pid": 4242},
        },
    }
    forwarded = []
    monkeypatch.setattr(mcp, "_mcp_tool_preflight_refusal", lambda req_id, tool_name: refusal)
    monkeypatch.setattr(
        daemon_forward,
        "forward_write",
        lambda *a, **kw: forwarded.append(a) or (None, {"success": True}),
    )
    scope = (
        acl.Scope("locked", "g1", read=frozenset({"alpha"}), write=frozenset({"alpha"}))
        if scope_kind == "locked"
        else acl.ADMIN
    )
    params = {
        "name": "mempalace_add_drawer",
        "arguments": {"wing": "alpha", "room": "r", "content": "c"},
    }
    acl.enable()
    with acl.request_scope(scope):
        got = mcp.call_tool(1, params, forward_refused_writes=True)

    if scope_kind == "locked":
        assert got == (refusal, None)
        assert forwarded == []
    else:
        assert got == (None, {"success": True})
        assert len(forwarded) == 1
