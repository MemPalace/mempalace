# How to Use MemPalace Hooks (Auto-Save)

MemPalace hooks act as an "Auto-Save" feature. They help your AI keep a permanent memory without you needing to run manual commands.

### 1. What are these hooks?
* **Save Hook** (`mempal_save_hook.sh`): Saves new facts and decisions every 15 messages.
* **SessionEnd Hook** (`mempal_session_end_hook.sh`): Saves once more when you exit, so sessions shorter than 15 messages are kept too.
* **PreCompact Hook** (`mempal_precompact_hook.sh`): Saves your context right before the AI's memory window fills up.

### 2. Setup for Claude Code
Add this to `~/.claude/settings.local.json` (global) or `.claude/settings.local.json` (project-scoped) to enable automatic background saving:

```json
{
  "hooks": {
    "Stop": [
      {
        "matcher": "*", 
        "hooks": [{
          "type": "command",
          "command": "/absolute/path/to/hooks/mempal_save_hook.sh",
          "timeout": 30
        }]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [{
          "type": "command",
          "command": "/absolute/path/to/hooks/mempal_session_end_hook.sh",
          "timeout": 10
        }]
      }
    ],
    "PreCompact": [
      {
        "hooks": [{
          "type": "command",
          "command": "/absolute/path/to/hooks/mempal_precompact_hook.sh",
          "timeout": 30
        }]
      }
    ]
  }
}
```

Make the hooks executable:
```bash
chmod +x /absolute/path/to/hooks/mempal_save_hook.sh
chmod +x /absolute/path/to/hooks/mempal_session_end_hook.sh
chmod +x /absolute/path/to/hooks/mempal_precompact_hook.sh
chmod +x /absolute/path/to/hooks/mempal_hook_run.sh
```

**Note:** Replace `/absolute/path/to/hooks/` with the actual path where you cloned the MemPalace repository (e.g., `~/projects/mempalace/hooks/`).

### 3. What the hooks do

The hooks mine the JSONL transcript directly into the palace, including tool output (Bash results, search findings, build errors). By default they do this without interrupting the AI.

If you also want the AI to file memories itself, set `hooks.silent_save` to `false` in `~/.mempalace/config.json`: the Save Hook then blocks every 15 messages and asks it to. The other two hooks never block.

### 4. Backfill past conversations (one-time)

The hooks capture conversations going forward, but you probably have months of past sessions. Run this once to mine them all:

```bash
mempalace mine ~/.claude/projects/ --mode convos
```

### 5. Configuration

- **Save interval** — 15 human messages. There is no setting for it; it is `SAVE_INTERVAL` in `mempalace/hooks_cli.py`, and editing the `.sh` scripts does not change it.
- **`MEMPAL_PYTHON`** — Interpreter with mempalace installed. Resolution: `MEMPAL_PYTHON`, then `mempalace` on `PATH`, then `python3`, then `python`
- **`MEMPAL_DIR`** — Optional project directory the hooks also mine with `mempalace mine --mode projects`
