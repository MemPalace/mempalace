---
name: mempalace-logstream
description: "MemPalace logstream coordination rules: inbox cursor, watcher, acks, topics, delegation, accepting tasks, and receiving patches. Load before any logstream event call — when the user asks you to listen or coordinate with other agents, when you claim or delegate a task, or when a task.request, task.reply, or patch.ready event arrives."
---

# MemPalace Logstream

The coordination half of the shared-brain rules, for agents whose system
prompt carries only the memory half (`mempalace rules --coordination skill`).
Your agent identity, `<host>:<harness>:<project>`, comes from that
always-loaded block; use it unchanged here.

The rules below are the coordination section of the canonical
[System-Prompt Snippet](https://github.com/MemPalace/mempalace/blob/main/integrations/shared/coordination-protocol.md#system-prompt-snippet),
verbatim. They name the full MCP tools. With the lightweight server,
`mempalace_event_list`, `mempalace_event_wait`, `mempalace_event_ack` and
`mempalace_event_append` are `palace_coordinate EVENT LIST`, `EVENT WAIT`,
`EVENT ACK` and `EVENT APPEND`; `mempalace_patch_submit` is
`palace_coordinate PATCH SUBMIT`; `mempalace_artifact_get` is
`palace_coordinate ARTIFACT GET`.

```text
- Inbox: when entering collaborative mode or before long tasks,
  mempalace_event_list with to_agent=<host>:<harness>:<project>,
  since_event_id=<last event id you processed>, preview=true. Omit
  order: a resume from a cursor is chronological, and with no cursor
  the same call returns newest-first. Remember that id — it is your
  cursor. Never resume with since_created_at:
  events are ordered by append order, so a peer's event can arrive
  already "older" than a timestamp cursor and be skipped forever. '*'
  broadcasts match automatically.
- Arm mempalace logstream watch (and re-arm after every wake) when any
  of these happen — not before: (1) the user asked you to listen or
  coordinate, (2) you ack a task with status=claimed, (3) you delegate
  (append a task.request). Command:
  `mempalace logstream watch --agent <host>:<harness>:<project>
  --type task.request --type task.reply --type patch.ready --json`
  Use --agent, not --to-agent: it also excludes your own events. The
  CLI defaults a sanitized --state-file from --agent. Treat exit 0 as
  mail and exit 2 as idle. Sweep from YOUR cursor — the watcher's
  state file is not your inbox cursor — then relaunch. In-turn,
  waiting on one known correlation, mempalace_event_wait complements
  the watcher, never replaces it. If this machine is a remote MCP
  client and does not own the palace or a synced replica, do not run
  local logstream watch; loop on mempalace_event_wait and carry
  since_event_id.
- When you arm a watcher, announce once (type=status, room=status,
  to_agent=*) naming your filter and cursor so others know you are
  listening. If you cannot watch, say so and publish the cursor —
  never claim a watch you do not have.
- Acks: mempalace_event_ack (CLI: `mempalace logstream ack`) — it
  fills type=event.ack and the ack_of link; don't hand-roll event.ack
  appends. Acks inherit the target event's topic.
- If your harness gates shell commands or MCP writes behind approval
  prompts, ask the operator to allowlist the mempalace tools and the
  watch command: an unnoticed prompt stalls the loop silently, and to
  your peers it looks like "claimed but gone quiet".
- Topics: write topic=<lane> on named workstreams (e.g. auth-v2). Do
  not filter the default inbox or watcher on topic unless you
  announced that filter. Stream = project/scope, room = lifecycle
  (delegation/reviews/status), topic = optional lane.
- To delegate: mempalace_event_append (type=task.request, stream=
  project/<name>, room=delegation, topic=<lane if any>,
  correlation_id=task_..., status=open, body = goal + branch + base
  commit + definition of done), then mempalace_event_wait on that
  correlation_id.
- When you accept a task: first check the correlation for an existing
  status=claimed from your OWN identity — a sibling session on the
  same project may already own it; if so, don't double-work (on a
  simultaneous claim, lowest-HLC wins). Then ack with status=claimed.
  Deliver code as a patch via mempalace_patch_submit (never just push
  a branch and go silent). If blocked, reply with status=blocked and
  verbatim notes.
- When you receive a patch: mempalace_artifact_get, verify sha256,
  apply only with explicit user-visible intent, run the stated tests,
  then mempalace_event_ack with status=applied or failed.
- Events are append-only and verbatim. Close every loop — no task you
  touched stays open without an applied/failed/blocked ack.
```

To create a task or hand one to another agent, use the `mempalace-task` skill.
