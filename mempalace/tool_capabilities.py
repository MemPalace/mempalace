"""What each MCP tool does to palace state, and the gate sets derived from it.

Kept free of imports on purpose: the daemon, the CLI, and the HTTP transport
classify tools without importing ``mempalace.mcp_server``, whose import
redirects stdout and loads the vector stack.

Each tool is ``read``, ``write``, or ``maintenance``, plus flags:

* ``mutating``: changes palace state, so it needs the peer-writer lease.
* ``peer_exempt``: mutating, but writes only logstream.sqlite3 or the knowledge
  graph, never Chroma, so the lease that serialises two Chroma clients has no
  claim on it. Read-only mode still refuses it.
* ``vector_write``: mutating and reaches the HNSW segment, where a write into a
  diverged index blocks inside chromadb with no timeout.
* ``read_only_allowed``: not a read, but read-only mode keeps it. Reconnect is
  the only way to pick up an external writer's changes.
* ``integrity_allowed``: callable while chroma.sqlite3 is corrupt, because it
  never touches it (logstream, mesh state, status, reconnect).
* ``lock_free``: the HTTP transport runs it outside the request lock (its own
  database or no palace state); a five-minute event_wait must not hold it.
* ``embedding_release``: HTTP drops the request lock around its one embedding call.
* ``yielding``: HTTP lets queued requests run between its steps (a mine between files).
* ``additive``: never overwrites or deletes anything it did not just create (an
  existing id is reported, not replaced), so ``tools/list`` advertises
  ``destructiveHint: false``. Every other non-read tool keeps the MCP default,
  ``true``; a tool that can update an existing record (``kg_add`` refreshes a
  fact's provenance, ``create_tunnel`` relabels a tunnel) is not additive.

Read-only mode refuses every tool that is not a read, unless it is
``read_only_allowed``. That covers hook_settings, which writes config.json, and
memories_filed_away, which unlinks the checkpoint ack: writes the peer-writer
lease does not arbitrate.
"""

TOOL_CAPABILITIES = {
    "mempalace_status": ("read", "integrity_allowed"),
    "mempalace_list_wings": ("read", ""),
    "mempalace_list_rooms": ("read", ""),
    "mempalace_get_taxonomy": ("read", ""),
    "mempalace_get_aaak_spec": ("read", "lock_free"),
    "mempalace_kg_query": ("read", "lock_free"),
    "mempalace_kg_add": ("write", "mutating peer_exempt lock_free"),
    "mempalace_kg_invalidate": ("write", "mutating peer_exempt lock_free"),
    "mempalace_kg_supersede": ("write", "mutating peer_exempt lock_free"),
    "mempalace_kg_timeline": ("read", "lock_free"),
    "mempalace_kg_stats": ("read", "lock_free"),
    "mempalace_traverse": ("read", ""),
    "mempalace_find_tunnels": ("read", ""),
    "mempalace_graph_stats": ("read", ""),
    "mempalace_mesh_peers": ("read", "lock_free integrity_allowed"),
    "mempalace_create_tunnel": ("write", "mutating"),
    "mempalace_list_tunnels": ("read", ""),
    "mempalace_delete_tunnel": ("write", "mutating"),
    "mempalace_list_hallways": ("read", ""),
    "mempalace_delete_hallway": ("write", "mutating"),
    "mempalace_follow_tunnels": ("read", ""),
    "mempalace_search": ("read", "embedding_release"),
    "mempalace_check_duplicate": ("read", "embedding_release"),
    "mempalace_add_drawer": ("write", "mutating vector_write additive"),
    "mempalace_checkpoint": ("write", "mutating vector_write embedding_release additive"),
    "mempalace_delete_drawer": ("write", "mutating vector_write"),
    "mempalace_delete_drawers": ("write", "mutating vector_write"),
    "mempalace_mine": ("maintenance", "mutating vector_write yielding"),
    "mempalace_delete_by_source": ("write", "mutating vector_write"),
    "mempalace_sync": ("maintenance", "mutating vector_write"),
    "mempalace_get_drawer": ("read", ""),
    "mempalace_get_drawers": ("read", ""),
    "mempalace_list_drawers": ("read", ""),
    "mempalace_update_drawer": ("write", "mutating vector_write"),
    "mempalace_diary_write": ("write", "mutating vector_write embedding_release additive"),
    "mempalace_diary_read": ("read", ""),
    "mempalace_hook_settings": ("write", ""),
    "mempalace_memories_filed_away": ("write", ""),
    "mempalace_reconnect": ("maintenance", "integrity_allowed read_only_allowed additive"),
    "mempalace_event_append": (
        "write",
        "mutating peer_exempt lock_free integrity_allowed additive",
    ),
    "mempalace_task_create": ("write", "mutating peer_exempt lock_free integrity_allowed additive"),
    "mempalace_event_list": ("read", "lock_free integrity_allowed"),
    "mempalace_event_wait": ("read", "lock_free integrity_allowed"),
    "mempalace_event_ack": ("write", "mutating peer_exempt lock_free integrity_allowed"),
    "mempalace_artifact_put": (
        "write",
        "mutating peer_exempt lock_free integrity_allowed additive",
    ),
    "mempalace_artifact_get": ("read", "lock_free integrity_allowed"),
    "mempalace_patch_submit": (
        "write",
        "mutating peer_exempt lock_free integrity_allowed additive",
    ),
}


# Access control (docs/acl.md): ``(kind, wing_arg)`` for every tool; a missing tool is denied.
# ``scoped`` acts on the wing in ``wing_arg`` (none: denied, so lifting it off ACL_PENDING
# cannot open it unchecked), ``static`` touches no palace data, ``kg`` is denied for locked
# keys until per-group graphs land, ``deny`` answers like a tool that does not exist. Any
# other kind is denied too.
def _classify(kind, names, wing_arg=None):
    return {f"mempalace_{n}": (kind, wing_arg) for n in names.split()}


ACL_POLICY = {
    **_classify(
        "deny",
        "status get_taxonomy traverse find_tunnels graph_stats mesh_peers create_tunnel "
        "list_tunnels delete_tunnel list_hallways delete_hallway follow_tunnels "
        "check_duplicate checkpoint delete_drawer delete_drawers mine delete_by_source sync "
        "update_drawer hook_settings memories_filed_away reconnect event_append task_create "
        "event_list event_wait event_ack artifact_put artifact_get patch_submit",
    ),
    **_classify("kg", "kg_query kg_add kg_invalidate kg_supersede kg_timeline kg_stats"),
    **_classify("static", "get_aaak_spec"),
    **_classify("scoped", "list_wings get_drawer get_drawers"),
    **_classify(
        "scoped", "list_rooms search add_drawer list_drawers diary_write diary_read", "wing"
    ),
}

# Classified above, denied until their leak-free enforcement lands (see docs/acl.md).
ACL_PENDING = frozenset(
    f"mempalace_{n}"
    for n in (
        "list_wings list_rooms search get_drawer get_drawers list_drawers diary_read "
        "kg_query kg_add kg_invalidate kg_supersede kg_timeline kg_stats"
    ).split()
)

_KNOWN_FLAGS = {
    "mutating",
    "peer_exempt",
    "vector_write",
    "read_only_allowed",
    "integrity_allowed",
    "lock_free",
    "embedding_release",
    "yielding",
    "additive",
}
_FLAGS = {name: frozenset(flags.split()) for name, (_, flags) in TOOL_CAPABILITIES.items()}


def _check_registry() -> None:
    for name, (capability, _) in TOOL_CAPABILITIES.items():
        flags = _FLAGS[name]
        if capability not in ("read", "write", "maintenance"):
            raise RuntimeError(f"{name}: unknown capability {capability!r}")
        if flags - _KNOWN_FLAGS:
            raise RuntimeError(f"{name}: unknown flags {sorted(flags - _KNOWN_FLAGS)}")
        if flags & {"peer_exempt", "vector_write"} and "mutating" not in flags:
            raise RuntimeError(f"{name}: peer_exempt and vector_write imply mutating")


_check_registry()


def _tools(capability=None, flag=None) -> frozenset:
    return frozenset(
        name
        for name, (cap, _) in TOOL_CAPABILITIES.items()
        if (capability is None or cap == capability) and (flag is None or flag in _FLAGS[name])
    )


READ_TOOLS = _tools(capability="read")
WRITE_TOOLS = _tools(capability="write")
MUTATING_TOOLS = _tools(flag="mutating")
PEER_WRITER_EXEMPT_TOOLS = _tools(flag="peer_exempt")
VECTOR_WRITE_TOOLS = _tools(flag="vector_write")
READ_ONLY_REFUSED_TOOLS = (
    frozenset(TOOL_CAPABILITIES) - READ_TOOLS - _tools(flag="read_only_allowed")
)
SQLITE_INTEGRITY_ALLOWED_TOOLS = _tools(flag="integrity_allowed")
HTTP_LOCK_FREE_TOOLS = _tools(flag="lock_free")
HTTP_EMBEDDING_RELEASE_TOOLS = _tools(flag="embedding_release")
HTTP_YIELDING_TOOLS = _tools(flag="yielding")
ADDITIVE_TOOLS = _tools(flag="additive")


def classify_tool(name: str) -> str:
    """Return ``read``, ``write``, ``maintenance``, or ``unknown`` for an MCP tool."""
    entry = TOOL_CAPABILITIES.get(name)
    return entry[0] if entry else "unknown"
