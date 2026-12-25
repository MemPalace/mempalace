# MemPalace

AI memory system. Store everything, find anything. Local, free, no API key.

---

## Slash Commands

| Command              | Description                    |
|----------------------|--------------------------------|
| /mempalace:init      | Install and set up MemPalace   |
| /mempalace:search    | Search your memories           |
| /mempalace:mine      | Mine projects and conversations|
| /mempalace:status    | Palace overview and stats      |
| /mempalace:help      | This help message              |

---

## 47 MCP Tools

### Palace (read)
- mempalace_status -- Palace status and stats
- mempalace_list_wings -- List all wings
- mempalace_list_rooms -- List rooms in a wing
- mempalace_get_taxonomy -- Get the full taxonomy tree
- mempalace_search -- Search memories by query
- mempalace_check_duplicate -- Check if a memory already exists
- mempalace_get_aaak_spec -- Get the AAAK specification

### Palace (write)
- mempalace_add_drawer -- Add a new memory (drawer)
- mempalace_checkpoint -- Save a whole session in one call (dedup + file + diary)
- mempalace_delete_drawer -- Delete a memory (drawer)
- mempalace_delete_drawers -- Delete many drawers by ID in one call
- mempalace_mine -- Mine a directory into the palace
- mempalace_delete_by_source -- Delete every drawer mined from one source file (dry run by default)
- mempalace_sync -- Prune drawers whose source file is gone or gitignored (dry run by default)
- mempalace_get_drawer -- Fetch one drawer by ID with its full content
- mempalace_get_drawers -- Fetch many drawers by ID in one call
- mempalace_list_drawers -- List drawers by wing, room or date, in pages
- mempalace_update_drawer -- Change a drawer's content, wing or room

### Knowledge Graph
- mempalace_kg_query -- Query the knowledge graph
- mempalace_kg_add -- Add a knowledge graph entry
- mempalace_kg_invalidate -- Invalidate a knowledge graph entry
- mempalace_kg_supersede -- Replace a fact with its successor in one step
- mempalace_kg_timeline -- View knowledge graph timeline
- mempalace_kg_stats -- Knowledge graph statistics

### Navigation
- mempalace_traverse -- Traverse the palace structure
- mempalace_find_tunnels -- Find cross-wing connections
- mempalace_graph_stats -- Graph connectivity statistics
- mempalace_create_tunnel -- Link two locations in different wings
- mempalace_list_tunnels -- List explicit cross-wing tunnels
- mempalace_delete_tunnel -- Delete an explicit tunnel by ID
- mempalace_list_hallways -- List entity links within a wing
- mempalace_delete_hallway -- Delete a hallway record by ID
- mempalace_follow_tunnels -- See what a room connects to in other wings

### Agent Diary
- mempalace_diary_write -- Write a diary entry
- mempalace_diary_read -- Read diary entries

### System
- mempalace_hook_settings -- View or change how the save hooks behave
- mempalace_memories_filed_away -- Check whether a recent checkpoint was saved
- mempalace_reconnect -- Reopen the palace after another process changed it

### Agent Coordination (logstream)
- mempalace_task_create -- Create a task for another agent and get its handoff line
- mempalace_event_append -- Append a coordination event
- mempalace_event_list -- List coordination events with filters
- mempalace_event_wait -- Wait for a matching event or a timeout
- mempalace_event_ack -- Acknowledge an event
- mempalace_artifact_put -- Store a patch, file, log or note for a handoff
- mempalace_artifact_get -- Fetch an artifact by ID
- mempalace_patch_submit -- Store a patch and announce it in one call
- mempalace_mesh_peers -- Show this replica and its sync peers

---

## CLI Commands

    mempalace init <dir>                  Initialize a new palace
    mempalace mine <dir>                  Mine a project (default mode)
    mempalace mine <dir> --mode convos    Mine conversation exports
    mempalace search "query"              Search your memories
    mempalace split <dir>                 Split large transcript files
    mempalace wake-up                     Load palace into context
    mempalace compress                    Write lossy AAAK copies (drawers unchanged)
    mempalace status                      Show palace status
    mempalace repair                      Rebuild vector index
    mempalace mcp                         Show MCP setup command
    mempalace hook run                    Run hook logic (for harness integration)
    mempalace instructions <name>         Output skill instructions

---

## Auto-Save Hooks

- Stop hook -- Automatically saves memories every 15 messages. Counts human
  messages in the session transcript (skipping command-messages). When the
  threshold is reached, blocks the AI with a save instruction. Uses
  ~/.mempalace/hook_state/ to track save points per session. If
  stop_hook_active is true, passes through to prevent infinite loops.

- PreCompact hook -- Emergency save before context compaction. Always blocks
  with a comprehensive save instruction because compaction means the AI is
  about to lose detailed context.

Hooks read JSON from stdin and output JSON to stdout. They can be invoked via:

    echo '{"session_id":"abc","stop_hook_active":false,"transcript_path":"..."}' | mempalace hook run --hook stop --harness claude-code

---

## Architecture

    Wings (projects/people)
      +-- Rooms (topics)
            +-- Closets (index lines that point to drawers)
                  +-- Drawers (verbatim memories)

    Halls connect rooms within a wing.
    Tunnels connect rooms across wings.

The palace is stored locally using ChromaDB for vector search and SQLite for
metadata. No cloud services or API keys required.

---

## Getting Started

1. /mempalace:init -- Set up your palace
2. /mempalace:mine -- Mine a project or conversation
3. /mempalace:search -- Find what you stored
