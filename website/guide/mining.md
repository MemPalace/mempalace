# Mining Your Data

MemPalace ingests your data by **mining** — scanning files and filing their content as verbatim drawers in the palace.

## Mining Modes

### Projects Mode (default)

Scans code, docs, and notes. Respects `.gitignore` by default.

```bash
mempalace mine ~/projects/myapp
```

Each file becomes a drawer, tagged with a wing (project name) and room (topic). Rooms are auto-detected from your folder structure during `mempalace init`.

Options:
```bash
# Override wing name
mempalace mine ~/projects/myapp --wing myapp

# Ignore .gitignore rules
mempalace mine ~/projects/myapp --no-gitignore

# Include specific ignored paths
mempalace mine ~/projects/myapp --include-ignored dist,build

# Limit number of files
mempalace mine ~/projects/myapp --limit 100

# Preview without filing
mempalace mine ~/projects/myapp --dry-run
```

### Conversations Mode

Indexes conversation exports from Claude, ChatGPT, Slack, and other tools. Chunks by exchange pair (human + assistant turns).

```bash
mempalace mine ~/chats/ --mode convos
```

Repeated runs pick up appended or rewritten transcripts. Files that change or fail
during reading keep their stored data and are retried on the next run. Existing
transcripts without a verified source fingerprint are reprocessed once; subsequent
runs skip unchanged, verified files.

Supports five chat formats automatically:
- Claude JSON exports
- ChatGPT exports
- Slack exports
- Markdown conversations
- Plain text transcripts

### Claude Code tool output

By default a Claude Code session is filed with its tool traffic: a one-line
summary of each tool call and a capped copy of each result (Bash output keeps
its first and last 20 lines, Grep and Glob their first 20 matches, other tools
their first 2 KB). That keeps findings that only ever appeared in a command's
output searchable, but on long agentic sessions the tool traffic can be most of
what gets filed.

To file only the conversation, set `tool_output` to `omit`:

```bash
mempalace mine ~/.claude/projects/ --mode convos --tool-output omit
```

or in `config.json`, which is what the save hooks read since they don't pass
CLI flags:

```json
{
  "convo": {
    "tool_output": "omit"
  }
}
```

The flag wins over the config key, and `MEMPALACE_CONVO_TOOL_OUTPUT` wins over
the config key too. With `omit` the miner keeps your messages, the assistant's
replies, your answers to `AskUserQuestion`, and the plans `ExitPlanMode` puts
to you along with your approval. It drops every other tool call and result,
thinking blocks, and the summaries Claude Code writes when it compacts a
session. The tradeoff is that anything that only showed up in tool output
can no longer be found.

Only Claude Code JSONL transcripts are affected. Other formats are filed the
same way under either setting.

Changing the setting re-mines transcripts that were filed under the other one
on the next run, so an existing palace switches over without a manual purge.
Transcripts in other formats are re-mined once too, with the same result.

Because a switch re-mines, a one-off `--tool-output omit` without the config
key or the environment variable doesn't stick: the next hook mine runs under
`capped` and files the transcript's tool output again. To keep tool output
out, set the config key.

`mempalace sweep` has its own parser and files tool calls and results
whatever this setting says.

### General Extraction

Auto-classifies conversation content into five memory types:

```bash
mempalace mine ~/chats/ --mode convos --extract general
```

Memory types:
- **Decisions** — choices made, options rejected
- **Preferences** — habits, likes, opinions
- **Milestones** — sessions completed, goals reached
- **Problems** — bugs, blockers, issues encountered
- **Emotional context** — reactions, concerns, excitement

## Splitting Mega-Files

Some transcript exports concatenate multiple sessions into one huge file. Split them first:

```bash
# Preview what would be split
mempalace split ~/chats/ --dry-run

# Split files with 2+ sessions (default)
mempalace split ~/chats/

# Only split files with 3+ sessions
mempalace split ~/chats/ --min-sessions 3

# Output to a different directory
mempalace split ~/chats/ --output-dir ~/chats-split/
```

::: tip
Always run `mempalace split` before mining conversation files. It's a no-op if files don't need splitting.
:::

## Multi-Project Setup

Mine each project into its own wing:

```bash
mempalace mine ~/chats/orion/  --mode convos --wing orion
mempalace mine ~/chats/nova/   --mode convos --wing nova
mempalace mine ~/chats/helios/ --mode convos --wing helios
```

Six months later:
```bash
# Project-specific search
mempalace search "database decision" --wing orion

# Cross-project search
mempalace search "rate limiting approach"
# → finds your approach in Orion AND Nova, shows the differences
```

## Team Usage

Mine Slack exports and AI conversations for team history:

```bash
mempalace mine ~/exports/slack/ --mode convos --wing driftwood
mempalace mine ~/.claude/projects/ --mode convos
```

Then search across people and projects:
```bash
mempalace search "Soren sprint" --wing driftwood
# → 14 closets: OAuth refactor, dark mode, component library migration
```

## Agent Tag

Every drawer is tagged with the agent that filed it:

```bash
# Default agent name
mempalace mine ~/data/ --agent mempalace

# Custom agent name
mempalace mine ~/data/ --agent reviewer
```

This is used by [Specialist Agents](/concepts/agents) to partition memories.
