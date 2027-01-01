# MemPalace Benchmarks — Reproduction Guide

Run the exact same benchmarks we report. Clone, install, run.

## Setup

```bash
git clone https://github.com/MemPalace/mempalace.git
cd mempalace
uv sync --extra dev   # or: pip install -e ".[dev]"
```

## Exact search memory and latency

Run each backend in a fresh process against the same local SQLite snapshot.
Use a wing and room with matching drawers. For a live WAL database, use
SQLite's backup API to make a consistent snapshot. Copying the main file
alone can miss committed changes.

```bash
python -m benchmarks.profile_exact --palace /path/to/snapshot --backend sqlite_exact --wing projects --room notes
python -m benchmarks.profile_exact --palace /path/to/snapshot --backend rust_exact --wing projects --room notes --require-shared
python -m benchmarks.profile_exact --palace /path/to/snapshot --backend rust_exact --wing projects --room notes --require-shared --room-first --return-embeddings
python -m benchmarks.profile_exact --palace /path/to/snapshot --backend rust_exact --collection mempalace_closets --wing projects --room notes --lexical-only --lexical-file queries.txt --repeat 96
```

To isolate SQLite text search, use `--lexical-only` with a single
`--lexical` query or a UTF-8 `--lexical-file` containing one query per line.
The profiler cycles through nonblank lines in order. Repeat the run on
`mempalace_drawers` to cover both collections. Compare `records_sha256`
for identical runs. It covers the ordered IDs, documents, metadata and
scores, including the first call. Hashing happens outside the timed section.
The report omits the query text and stored records. A text-only run should
show zero cached vector bytes in every scope.

The profiler opens the collection read-only. It uses the server's BLAS
thread defaults, seeded vectors of the collection's dimension and optional
`--lexical` terms. It measures the backend including top-k hydration.
Embedding, MCP transport and reranking are outside these timings.
The first call in each stage is reported separately from the warm median
and p95. Run both query orders in separate processes to catch a second
allocation on the first switch of engines. `--return-embeddings` also
exercises unfiltered NumPy ranking and discards the returned embeddings.
`--require-shared` checks every stage for a single native index and one
NumPy view over exactly `rows × dimension × 4` bytes. It fails if the
extension is absent, the data has invalid vectors, or the engines load
distinct matrices.
Compare the ordered ID fingerprints with identical inputs and check that
the hit counts are nonzero. Matching fingerprints show agreement on these
probes only. For labeled recall, use the [private palace benchmark](PRIVATE_PALACE.md).

RSS is the resident set at each sample. On macOS the report also shows
peak RSS and physical footprint, which accounts for compressed memory.
The `cache` counters also appear under `exact_cache` in MCP status. They
describe the current process and palace, across both read and write handles.

- `native_available` on `rust_exact` indicates whether the Rust extension imported.
- `native_indexes` and `numpy_matrices` count loaded indexes, including fallbacks.
- `shared_matrices` on `rust_exact` counts Rust allocations also exposed as
  NumPy views. These appear in both counts above.
- `vector_bytes` counts each float32 vector payload once. IDs, norms, filter metadata,
  model weights, allocated spare capacity and temporary buffers add overhead.
- `partial: true` means a busy cache was skipped. Check again after the query.

## Benchmark 1: LongMemEval (500 questions)

Tests retrieval across ~53 conversation sessions per question. The standard benchmark for AI memory.

```bash
# Download data
mkdir -p /tmp/longmemeval-data
curl -fsSL -o /tmp/longmemeval-data/longmemeval_s_cleaned.json \
  https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json

# Run in raw mode
python benchmarks/longmemeval_bench.py /tmp/longmemeval-data/longmemeval_s_cleaned.json

# Run with AAAK compression
python benchmarks/longmemeval_bench.py /tmp/longmemeval-data/longmemeval_s_cleaned.json --mode aaak

# Run with room-based boosting
python benchmarks/longmemeval_bench.py /tmp/longmemeval-data/longmemeval_s_cleaned.json --mode rooms

# Quick test on 20 questions first
python benchmarks/longmemeval_bench.py /tmp/longmemeval-data/longmemeval_s_cleaned.json --limit 20

# Turn-level granularity
python benchmarks/longmemeval_bench.py /tmp/longmemeval-data/longmemeval_s_cleaned.json --granularity turn
```

**Reading the results.** Session `Recall@k` requires **all** supplied
`answer_session_ids` in the top k. `Hit@k` requires **any** of them.
The summary excludes the 30 abstention questions (`_abs`) in the 500-question
dataset. The JSONL log retains these rows and records both `recall_all@k` and
`recall_any@k` alongside `ndcg_any@k`.

The earlier raw figures of 0.966 at 5 and 0.982 at 10 measured any hit across
all 500 questions, including abstentions.
MemPalace uses the supplied session labels directly. Its turn targets include
every indexed item in those sessions, so they can differ from LongMemEval's
targets derived from `has_answer` annotations.

## Benchmark 2: LoCoMo (1,986 QA pairs)

Measures retrieval of labelled evidence across 10 long conversations (19-32 sessions each, 400-600 dialog turns), rather than generated-answer accuracy.

**LoCoMo reranking:** `--llm-rerank` reorders IDs after retrieval has already
been cut to top-k. `Avg Recall` checks membership and ignores ordering, so the
flag cannot improve this metric for the same retrieved set. It adds LLM latency
and any provider cost when executed. Omit it for recall-only comparisons and
keep mode, top-k, granularity and embedding model fixed. At top-50 in unfiltered
raw or hybrid session retrieval, every session fits in the retrieved set,
making recall structurally saturated.

```bash
# Clone LoCoMo
git clone https://github.com/snap-research/locomo.git /tmp/locomo

# Run (session granularity, top-10 — our 60.3% result)
python benchmarks/locomo_bench.py /tmp/locomo/data/locomo10.json --granularity session --top-k 10

# Dialog granularity (harder — 48.0%)
python benchmarks/locomo_bench.py /tmp/locomo/data/locomo10.json --granularity dialog --top-k 10

# Higher top-k (session granularity; every session fits under top-50)
python benchmarks/locomo_bench.py /tmp/locomo/data/locomo10.json --granularity session --top-k 50

# Quick test on 1 conversation
python benchmarks/locomo_bench.py /tmp/locomo/data/locomo10.json --granularity session --top-k 10 --limit 1
```

**Expected output (session, top-10, full 10 conversations):**
```
Avg Recall: 0.603
Temporal:   0.692
Time:       ~2 minutes
```

The earlier guide reported 77.8% at top-50 without recording its granularity;
that historical value is not the expected result of the session top-50 command
above. The CLI defaults to top-50, so top-10 comparisons require `--top-k 10`.

## Benchmark 3: ConvoMem (Salesforce, 75K+ QA pairs)

Tests six categories of conversational memory. Downloads from HuggingFace automatically.

```bash
# Run all categories, 50 items each (our 92.9% result)
python benchmarks/convomem_bench.py --category all --limit 50

# Single category
python benchmarks/convomem_bench.py --category user_evidence --limit 100

# Quick test
python benchmarks/convomem_bench.py --category user_evidence --limit 10
```

**Categories available:** `user_evidence`, `assistant_facts_evidence`, `changing_evidence`, `abstention_evidence`, `preference_evidence`, `implicit_connection_evidence`

**Expected output (all categories, 50 each):**
```
Avg Recall: 0.929
Assistant Facts: 1.000
User Facts:      0.980
Time:            ~2 minutes
```

## What Each Benchmark Tests

| Benchmark | What it measures | Why it matters |
|---|---|---|
| **LongMemEval** | Can you find a fact buried in 53 sessions? | Tests basic retrieval quality — the "needle in a haystack" |
| **LoCoMo** | Can you retrieve labelled evidence across conversations over weeks? | Measures evidence coverage for multi-hop and temporal questions |
| **ConvoMem** | Does your memory system work at scale? | Tests all memory types: facts, preferences, changes, abstention |

## Results Files

Raw results are in `benchmarks/results_*.jsonl` and `benchmarks/results_*.json`. Each file contains every question, every retrieved document, and every score — fully auditable.

## Requirements

- Python 3.10+
- `chromadb` (the only dependency)
- ~300MB disk for LongMemEval data
- ~5 minutes for each full benchmark run
- No API key. No internet during benchmark (after data download). No GPU.

## Next Benchmarks (Planned)

- **Scale testing** — ConvoMem at 50/100/300 conversations per item
- **Hybrid AAAK** — search raw text, deliver AAAK-compressed results
- **End-to-end QA** — retrieve + generate answer + measure F1 (needs LLM API key)
