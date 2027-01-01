# Private Palace search benchmark

This harness compares retrieval algorithms against a real Palace without
copying drawer text into benchmark reports. Queries and judgments stay in a
local JSONL dataset; reports contain case IDs, ranked logical drawer IDs,
metrics, timings, and non-content corpus state only.

Keep datasets and reports outside the repository, for example under:

```text
~/.mempalace/benchmarks/search/my-suite/
```

## 1. Create the query set

```powershell
uv run python benchmarks/private_palace_bench.py init `
  --dataset "$HOME/.mempalace/benchmarks/search/my-suite/cases.jsonl"
```

Each JSONL row has this shape:

```json
{"id":"q-001","query":"Which database did we choose?","judgments":{},"filters":{"wing":"project"},"tags":["dev","decision"],"expect_no_results":false}
```

Use at least 50 development questions and 100 held-out questions. Include
exact names, paraphrases, dates, preferences, cross-session questions,
Portuguese and English, ambiguity, and expected misses. Add `dev` or `test`
to `tags`; do not tune on the held-out set. For an expected miss, set
`"expect_no_results": true` and keep every judgment at grade 0.

## 2. Build a blinded judgment pool

```powershell
uv run python benchmarks/private_palace_bench.py pool `
  --dataset "$HOME/.mempalace/benchmarks/search/my-suite/cases.jsonl" `
  --out "$HOME/.mempalace/benchmarks/search/my-suite/pool.json" `
  --tag dev `
  --pool-depth 20
```

The pool is the shuffled union of every algorithm's top candidates. It hides
which algorithm retrieved each drawer and does not contain drawer text. Open
each candidate locally with `mempalace_get_drawer`, then add its grade to the
case's `judgments` object:

- `0`: irrelevant
- `1`: related context, but not useful evidence
- `2`: useful answer evidence
- `3`: exact or direct evidence

Re-grade a hidden 10% sample to check judgment consistency. Because pooled
judgments are not necessarily exhaustive, the report calls its recall metric
`pooled_recall@k` rather than claiming corpus-wide recall.

## 3. Run the benchmark

Start with a small development smoke run:

```powershell
uv run python benchmarks/private_palace_bench.py run `
  --dataset "$HOME/.mempalace/benchmarks/search/my-suite/cases.jsonl" `
  --out "$HOME/.mempalace/benchmarks/search/my-suite/dev-report.json" `
  --tag dev `
  --limit 10 `
  --ks 1,5,10 `
  --warmups 1 `
  --repeats 2
```

Use at least seven repeats for a real run. Algorithm/query order is seeded and
interleaved. Reported latency includes query sanitization, embeddings where
needed, retrieval, fusion, and final ranking. Report serialization is outside
the timed section. The `current` profile additionally includes local MCP HTTP
transport and JSON serialization; its end-to-end latency is reported in the
separate `product_boundary` scope and must not be compared directly with the
in-process algorithms. If `current` is explicitly allowed to fall back to a
direct call because no hub is available, the report labels it
`direct_product_path` instead.

The default matrix is:

- `vector`: raw vector-distance order
- `bm25`: backend lexical order
- `current`: exact MCP product replay, including the live safety probe and retry
- `rrf`: equal Reciprocal Rank Fusion over vector and BM25 rankings
- `weighted_rrf`: weighted RRF, defaulting to 60% vector and 40% BM25

`union` is also implemented, but MCP does not expose it. Run that profile only
in a write-quiescent window with the hub stopped and both flags explicit:

```powershell
uv run python benchmarks/private_palace_bench.py run `
  --dataset "$HOME/.mempalace/benchmarks/search/my-suite/cases.jsonl" `
  --out "$HOME/.mempalace/benchmarks/search/my-suite/union-dev.json" `
  --tag dev `
  --algorithms union `
  --max-distance 0 `
  --allow-direct-product-path
```

RRF uses `sum(weight / (rank_constant + one_based_rank))`, with a default
rank constant of 60. It never compares backend score scales.

For the final held-out run:

```powershell
uv run python benchmarks/private_palace_bench.py run `
  --dataset "$HOME/.mempalace/benchmarks/search/my-suite/cases.jsonl" `
  --out "$HOME/.mempalace/benchmarks/search/my-suite/test-report.json" `
  --tag test `
  --warmups 1 `
  --repeats 7
```

## Safety and interpretation

The controlled vector and BM25 paths currently require the `sqlite_exact`
backend, the only built-in backend with an enforced read-only open. They call
`get_collection(..., create=False, read_only=True)`. The `current` profile
calls the live local MCP hub, so it exercises the product boundary without
opening another write-capable handle. Direct current/union replay is disabled
unless `--allow-direct-product-path` is explicit. The report reopens the
read-only collection and compares public backend maintenance state, including
SQLite's non-content consistency token, before and after a run. It marks a
changed corpus invalid and exits nonzero. For a publishable comparison, still
use a write-quiescent window; never raw-copy an active SQLite database without
its WAL.

Primary quality metric: macro `nDCG@10`. Secondary metrics are hit rate, MRR,
pooled recall, judgment coverage, and expected-no-result accuracy at each
configured cutoff. Relevance grades 2 and 3 count as positive by default.
Every scored run requires `--tag dev` or `--tag test`, and a case cannot carry
both tags. Compare latency only within the same `latency_scope` and after the
warmup because `sqlite_exact` caches its vector matrix after the first scan.

Adopt a new algorithm only if held-out known-target regressions are explained
or eliminated. Quality comes first; latency chooses among candidates on the
quality Pareto frontier.

## Experimental lexical expansion

Add `--algorithms bm25,evidence,evidence_expand --candidate-depth 50` to
both the pool and run commands above. Use the same cases and cutoffs for
all three. These profiles run locally on SQLite without an embedding model.

- `bm25` keeps the original lexical ranking.
- `evidence` keeps the first hit as a seed. It takes up to six of the longest
  new terms from the first 4,096 characters of that drawer and scores the
  candidate pool with BM25 against those terms.
- `evidence_expand` makes one additional lookup for those terms under the
  original filters. New logical drawers can replace up to half the candidate
  budget before the same scoring step. A second passage from the same file
  remains eligible if it has a distinct logical drawer ID.

The scoring budget is the larger of candidate depth and result limit. Sparse
pools can use fewer passages. Compare `scored_passages` across the two
experimental profiles to check actual usage across timed runs. A custom
Python `evidence_scorer(query, cues, documents)` receives private text and
must return one finite score per document, higher first. Use a trusted local
scorer. Failed scoring restores the original ranking and increments
`degraded_runs`. Neither counter includes warmups.

For multi-drawer questions, compare `hit_rate@k` (any positive judgment)
with `recall_all@k` (every known positive judgment). Both depend on pool
coverage. This experiment measures retrieval, not answer accuracy. Long
terms are a heuristic and may be poor cues for short names or CJK text.
