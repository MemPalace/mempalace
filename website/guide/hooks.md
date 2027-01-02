# Auto-Save Hooks

Hooks for Claude Code and Codex that save memories automatically while you work. No manual "save" commands needed.

## What They Do

| Hook | When It Fires | What Happens |
|------|--------------|-------------|
| **Save Hook** (`Stop`) | Every 15 human messages | Saves a diary checkpoint and mines the transcript into the palace, without interrupting the AI |
| **SessionEnd Hook** (Claude Code) | Clean session exit | Saves once more in the background, so a short session, or the last messages of a long one, is not lost |
| **PreCompact Hook** | Right before context compaction | Mines the transcript into the palace; never blocks compaction |

MemPalace does the filing itself, so the AI does not have to write anything. If you want the AI to file memories as well, set `hooks.silent_save` to `false` in `~/.mempalace/config.json`: the Save Hook then blocks every 15 messages and asks it to.

## Install — Claude Code

Add to `.claude/settings.local.json`:

```json
{
  "hooks": {
    "Stop": [{
      "matcher": "*",
      "hooks": [{
        "type": "command",
        "command": "/absolute/path/to/hooks/mempal_save_hook.sh",
        "timeout": 30
      }]
    }],
    "SessionEnd": [{
      "hooks": [{
        "type": "command",
        "command": "/absolute/path/to/hooks/mempal_session_end_hook.sh",
        "timeout": 10
      }]
    }],
    "PreCompact": [{
      "hooks": [{
        "type": "command",
        "command": "/absolute/path/to/hooks/mempal_precompact_hook.sh",
        "timeout": 30
      }]
    }]
  }
}
```

Make them executable:
```bash
chmod +x hooks/mempal_save_hook.sh hooks/mempal_session_end_hook.sh hooks/mempal_precompact_hook.sh hooks/mempal_hook_run.sh
```

Without `SessionEnd`, a session with fewer than 15 messages that is never compacted is not saved. The hook starts its work in the background and returns at once, so it does not delay exit.

The [Claude Code plugin](/guide/claude-code) already wires all three hooks. If you installed it, do not add them again here.

## Install — Codex CLI

Add to `.codex/hooks.json`:

```json
{
  "Stop": [{
    "type": "command",
    "command": "/absolute/path/to/hooks/mempal_save_hook.sh",
    "timeout": 30
  }],
  "PreCompact": [{
    "type": "command",
    "command": "/absolute/path/to/hooks/mempal_precompact_hook.sh",
    "timeout": 30
  }]
}
```

MemPalace wires no session-end hook for Codex. A Codex session with fewer than 15 messages that is never compacted is not saved automatically; mine it by hand with `mempalace mine ~/.codex/sessions/ --mode convos`.

## Configuration

The `.sh` scripts only forward the hook event to `mempalace hook run`, so editing them does not change how saving behaves.

- **Save interval** — 15 human messages. There is no setting for it; it is `SAVE_INTERVAL` in `mempalace/hooks_cli.py`.
- **`hooks.silent_save`** — In `~/.mempalace/config.json`. Default `true`; `false` makes the Save Hook block and ask the AI to save.
- **`hooks.auto_save`** — Set to `false` in the same file, or set `MEMPALACE_HOOKS_AUTO_SAVE=false`, to turn all of these hooks off while keeping them installed.
- **`MEMPAL_DIR`** — Optional environment variable. A project directory the hooks also mine (`--mode projects`) when they save.
- **`MEMPAL_PYTHON`** — Optional environment variable. The interpreter that has mempalace installed, if the scripts cannot find it.

Hook state and logs are kept in `~/.mempalace/hook_state/`.

## How It Works

### Save Hook (Stop event)

```
User sends message → AI responds → Stop hook fires
                                          ↓
                                  Count human messages in transcript
                                          ↓
                            ┌── < 15 since last save → let AI stop
                            │
                            └── ≥ 15 since last save → save checkpoint + mine transcript
                                                            ↓
                                                    AI stops
```

With `hooks.silent_save` set to `false`, the hook blocks instead and the AI does the save before stopping; the `stop_hook_active` flag prevents infinite loops.

### SessionEnd Hook

```
Session exits cleanly → SessionEnd fires → hook returns at once
                                                   ↓
                              background: save checkpoint + mine transcript
```

It fires only when Claude Code ends the session itself; a killed or crashed process saves nothing at exit.

### PreCompact Hook

```
Context window full → PreCompact fires → starts mining the transcript → Compaction proceeds
```

No counting needed, and the AI is never blocked. If `MEMPAL_DIR` is set, that directory is mined before the hook returns.

## Debugging

```bash
cat ~/.mempalace/hook_state/hook.log
```

Example output:
```
[14:30:15] Session abc123: 12 exchanges, 12 since last save
[14:35:22] Session abc123: 15 exchanges, 15 since last save
[14:35:22] TRIGGERING SAVE at exchange 15
[14:40:01] Session abc123: 18 exchanges, 3 since last save
```

## Cost

**No extra tokens by default.** The hooks run `mempalace` on your machine and the AI is not asked to write anything. Only `hooks.silent_save: false` makes the AI spend tokens on saving.
