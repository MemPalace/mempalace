# MemPalace - Codex CLI Plugin

Give your AI a persistent memory -- mine projects and conversations into a searchable palace backed by ChromaDB, with 47 MCP tools, auto-save hooks, and guided skills.

## Prerequisites

- Python 3.10+
- Codex CLI installed and configured
- `uv tool install mempalace` (recommended) or `pip install mempalace`

## Installation

1. Add the repo to the Codex marketplaces:

```bash
codex plugin marketplace add MemPalace/mempalace
```

2. Install the plugin:

```bash
codex plugin add mempalace@mempalace
```

3. Initialize your palace in the Codex TUI:

```bash
codex
> $mempalace:mempalace init
```

## Available Skills

| Skill | Description |
|-------|-------------|
| `$mempalace:mempalace` | Install, configure, and operate MemPalace, including a private local palace, a shared-brain hub, or a client joining an existing hub |
| `$mempalace:mempalace-recall` | Recall protocol for MemPalace — search the palace before answering about past work, people, projects, or prior decisions |
| `$mempalace:mempalace-task` | Create, hand off, claim, execute, and close agent tasks through the MemPalace logstream |

### Skill Commands

The main `$mempalace:mempalace` skill can be invoked with six different subcommands. `$mempalace <command>` can be used as a short form invocation.

| Command | Description |
|---------| ------------|
| `$mempalace help` | Show available commands and usage tips |
| `$mempalace init` | Initialize a new memory palace |
| `$mempalace search` | Semantic search across all mined memories |
| `$mempalace mine` | Mine a project or conversation into your palace |
| `$mempalace status` | Show palace status, room counts, and health |
| `$mempalace audit` | Score palace organization, then a guided repair session |

## Hooks

The plugin includes auto-save hooks that run on session stop (every 15 messages), before context compaction and when a session ends, automatically preserving conversation context into your palace. `SessionEnd` needs Codex 0.145 or newer.

A session that was killed, or that ended in an older Codex, is saved when a later session starts: the `SessionStart` hook mines, in the background, up to 5 transcripts of the last 7 days that changed since they were last mined this way. Sessions from before the hook first ran are not touched, and neither are sessions started with auto-save turned off.

Set the `MEMPAL_DIR` environment variable to a directory path to automatically run `mempalace mine` on that directory during each save trigger.

## Support

- Repository: https://github.com/MemPalace/mempalace
- Issues: https://github.com/MemPalace/mempalace/issues
