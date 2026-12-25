# Memory Stack

MemPalace uses a 4-layer memory stack. Each layer loads progressively more data only when needed.

## The Layers

| Layer | What | Size | When |
|-------|------|------|------|
| **L0** | Identity — who is this AI? | ~50-100 tokens | Always loaded |
| **L1** | Essential Story — top moments | ~500-800 tokens | Always loaded |
| **L2** | Room Recall — filtered retrieval | ~200–500 each | When topic comes up |
| **L3** | Deep Search — full semantic query | Variable | When explicitly asked |

In the current implementation, a typical wake-up is roughly **~600-900 tokens** for L0 + L1. Searches only fire when needed.

## Layer 0: Identity

A plain text file at `~/.mempalace/identity.txt`. Always loaded as the AI's self-concept.

```text
I am Atlas, a personal AI assistant for Alice.
Traits: warm, direct, remembers everything.
People: Alice (creator), Bob (Alice's partner).
Project: A journaling app that helps people process emotions.
```

~50 tokens. Tells the AI who it is and who it works with.

## Layer 1: Essential Story

Auto-generated from the highest-importance drawers in the palace. Groups by room, picks the top moments, and keeps the output bounded.

The generation process:
1. Fetches a candidate window of the 2,000 most recently filed drawers
2. Ranks them by importance/emotional weight, then by filing time, and takes the
   first 60 as candidates
3. Looks at the text of those candidates and picks up to 15 moments: importance
   first, then salience, then filing time
4. Groups by room for readability, the room of the best drawer first
5. Cuts the lowest-ranked moments at a limit of about 3,200 characters

Step 1 asks the storage backend for the newest drawers directly when it can
push the ordering into storage (pgvector does; it advertises
`supports_recency_order`). Backends without that capability page through the
collection in storage order and sort the window locally, so on a palace larger
than the window the newest drawers may not all be in the running.

```
## L1 — ESSENTIAL STORY

[auth-migration]
  - Team decided to migrate from Auth0 to Clerk — pricing + DX  (session_2026-01-15.md)
  - Kai debugged the OAuth token refresh issue  (session_2026-01-20.md)

[deploy-process]
  - Switched to blue-green deploys after the January outage  (session_2026-02-01.md)
```

### Which moments Layer 1 picks

Importance comes first. Salience decides among drawers of equal importance, and
most drawers have none set. It is a few text checks, with no LLM call:

- A drawer with a word that reports a result (shipped, fixed, decided, root cause)
  comes before one without. The word list is short and English; a result in other
  words or in another language is ranked by the next check.
- A drawer that starts with a lowercase letter ranks lower, and so does one that
  does not read as prose: many digits and signs, as in most JSON, logs and tables,
  or a marker of tool output or a harness message.

Exactly the same text in the same room of the same wing takes one line, the one
of the copy that ranks highest. No other candidate is filtered out; its text only
changes its rank.

A drawer that is not among the 60 candidates is not considered. Copies count
among the 60, so a palace with many of them can show fewer than 15 moments. What
Layer 1 does not show stays in the palace.

## Layer 2: On-Demand Recall

Loaded when a specific topic or wing comes up in conversation. Retrieves drawers filtered by wing and/or room — typically ~200–500 tokens.

```python
stack = MemoryStack()
stack.recall(wing="driftwood", room="auth")
# → returns recent drawers about auth in the driftwood project
```

## Layer 3: Deep Search

Full semantic search against the entire palace. This is what fires when you or the AI explicitly asks a question.

```python
stack.search("why did we switch to GraphQL")
# → returns top-5 matching drawers with similarity scores
```

## Wake-Up Budget

The point of the stack is bounded startup context, not a fixed universal token count. The exact size depends on your identity file and what Layer 1 selects, but the implementation keeps wake-up meaningfully smaller than loading the full corpus into the prompt.

## Using the Stack

### CLI

```bash
# Wake-up context (L0 + L1)
mempalace wake-up

# Project-specific wake-up
mempalace wake-up --wing driftwood
```

### Python API

```python
from mempalace.layers import MemoryStack

stack = MemoryStack()

# L0 + L1: wake-up (~600-900 tokens in typical use)
print(stack.wake_up())

# L2: on-demand recall
print(stack.recall(wing="myapp"))

# L3: deep search
print(stack.search("pricing change"))

# Status
print(stack.status())
```
