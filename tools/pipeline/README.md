# MemPalace Multi-Layer Integration Train Pipeline

Maintainer tooling for triaging, auditing, and batching high-volume community PRs and issues into atomic-commit **Integration Train PRs** without burning CI runner-minutes or frontier LLM tokens on PR-by-PR loops.

## Architecture (4 Defense-in-Depth Layers)

```
Layer 0 — 0-Token Deterministic Static Engine
  • Bulk GitHub GraphQL sync -> local SQLite cache (.review-logs/backlog_state.sqlite)
  • Incremental local PR ref fetch (refs/remotes/pr/<n>)
  • In-memory git merge-tree --write-tree against origin/develop + pairwise PR conflict matrix
  • Python AST symbol/import graph + impacted pytest selector (excludes tests/benchmarks/)
  • Merged-tree ruff check/format + AST security/CLAUDE.md invariants + test_no_pr_history check
  • PublicSurfaceRouter: separates pure bugfix/perf/test/docs from feat:/CLI/MCP/config/governance PRs

Layer 1 — Local Semantic Index (embedding server /v1/embeddings, $0)
  • Embeds all production symbols, repo files, open PRs, open issues, and recent develop commits
  • Semantic duplicate PR clustering + issue->file retrieval
  • Existing-helper & sibling-handler lookup for PR diffs (surfaces helper duplication in audits)

Layer 2 — Local Cross-Encoder Reranker (/v1/rerank, $0)
  • Precision re-scoring for PR<->Issue linking and recent-commit ALREADY_FIXED detection

Layer 3 — Surgical Veto/Flag-Only Gate (POST /v1/systemone, 0 output tokens, $0)
  • STRICT POLICY: System One ONLY vetoes/flags defects — it NEVER approves a PR.
  • Narrow surgical noul checks (verbatim, local-first, security/Windows, silent swallow/gamed test)
    + calibrated quality_score + docs cited-path & stale-base prose-deletion checks.

Layer 4 — Local Train Assembly, Blind Audit & Human Merge Gate
  • Atomic-commit wave branches off origin/develop preserving non-merge Co-authored-by trailers
  • Safe default `Refs #N` trailers (never auto-closing unverified issues)
  • Per-commit file-scope guard + parallel impacted pytest + auto-quarantine
  • Generates a Blind Wave Audit Packet (.review-logs/audit_packets/<wave_id>.md)
  • Human merges Train PR with "Create a merge commit" -> close-subsumed credits & closes source PRs
```

## Local LLM configuration

Layers 1-3 call a local NInfer (or other OpenAI-compatible) server. Nothing about
it is built in: set the base URLs and models in the environment, or pass
`--ninfer-url` / `--embed-url`. Any layer left unconfigured is skipped and the
pipeline runs in static mode.

| Variable | Used for |
| --- | --- |
| `MEMPALACE_PIPELINE_LLM_URL` | chat, rerank and System One base URL, e.g. `http://127.0.0.1:<port>/v1` |
| `MEMPALACE_PIPELINE_EMBED_URL` | embeddings base URL |
| `MEMPALACE_PIPELINE_CHAT_MODEL` | chat model (default: first model the server lists) |
| `MEMPALACE_PIPELINE_RERANK_MODEL` | rerank model (rerank is off when unset) |
| `MEMPALACE_PIPELINE_SYSTEMONE_MODEL` | System One model (the gate is off when unset) |
| `MEMPALACE_PIPELINE_EMBED_MODEL` | embedding model (default: first model the server lists) |
| `MEMPALACE_PIPELINE_AGENT_ID` | logstream identity for posted events (default: `pipeline:mempalace`) |

## Quick Start

All commands default to `--dry-run` (read-only against GitHub) unless `--no-dry-run` is explicitly passed.

```bash
# 1. Bulk-sync all open PRs + issues + local git PR refs and generate full wave plan
python -m tools.pipeline backlog-report --base-ref origin/develop --workers 4

# Re-run wave planning from local SQLite cache (no GitHub API fetch)
python -m tools.pipeline backlog-report --use-cache --base-ref origin/develop --workers 4

# Run in 0-LLM static-only mode (no local NInfer required)
python -m tools.pipeline plan-waves --no-ninfer --base-ref origin/develop

# 2. Assemble one local atomic-commit wave branch + Blind Wave Audit Packet
python -m tools.pipeline build-train t1-core_misc-01 --base-ref origin/develop

# 3. Eject one or more commits cleanly (by SHA or #PR selector) after audit or cross-OS CI
python -m tools.pipeline eject-commit train/t1-core_misc-01 "#2039" --base-ref origin/develop

# 4. Track 2: AST context-packed local patch compilation for an open issue (max 2 retries)
python -m tools.pipeline compile-issue 1234 --base-ref origin/develop

# 5. Post-merge: preview attribution comments & close subsumed PRs (dry-run by default)
python -m tools.pipeline close-subsumed 3149
python -m tools.pipeline close-subsumed 3149 --no-dry-run
```

## Key Safety Invariants
- **Human-in-the-loop gate**: The pipeline never pushes branches or merges to `develop` autonomously.
- **Veto-only local screening**: `SystemOneDefectGate` exposes only `VETO_HARD_DEFECT`, `FLAG_FOR_REVIEW`, and `NO_DEFECT_FLAGGED` — no approval state exists.
- **Bugfix-only batch trains**: `PublicSurfaceRouter` routes `feat:`, new CLI flags, MCP schema additions, config keys, HTTP Hub bypasses, third-party doc plugs, and governance/release files (`CHANGELOG.md`, `ROADMAP.md`, `.github/workflows/*`) to standalone Maintainer Product / Governance queues.
- **True contributor attribution**: `Co-authored-by:` is extracted from `git log --no-merges` content commits, never maintainer merge-update commits.
- **Offline CI safety**: All unit tests (`tests/test_pipeline_*.py`) run fully offline with zero network or local NInfer server dependency.
