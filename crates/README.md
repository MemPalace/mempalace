# MemPalace native exact-vector engine

The optional Rust accelerator shares `sqlite_exact.sqlite3` with the Python
`sqlite_exact` backend. No database migration is needed. Python still handles
writes, document hydration, and complex filters. Rust loads the float32 vectors
and compact wing, room and source labels in one SQLite read transaction.
NumPy gets a read-only, row-major view of the same vector buffer. A view keeps
its frozen native owner alive even after cache eviction. A write invalidates
the snapshot so subsequent searches see the new vectors and filter values.

The loader reserves space for the matrix, IDs, norms and filter codes from
the row count in that transaction. On macOS matrices of at least 1 MiB use
anonymous memory pages. Dropping the last reference releases those pages
directly to the OS, even when a growing collection needs a slightly larger
buffer on the next load. The SQLite file and float32 representation stay
unchanged. Smaller matrices and other platforms use a Rust vector.

Rust scans the union of wing aliases in one pass and breaks distance ties by
row order. On macOS, the adapter scores unfiltered collections of at least
10,000 rows with NumPy so Accelerate can handle the matrix product. Rust ranks
the resulting float32 distances. Other native scans use the Rust cosine
implementation. Complex filters and embedding returns use NumPy on the shared
buffer with the same reduction order as `sqlite_exact`.

- `mempalace-core`: safe little-endian SQLite decoding, collection-scoped loading,
  deterministic top-k ranking, and Rayon parallel scans.
- `mempalace-py`: PyO3 bindings for loading and scanning. The backend reads
  bounded pages on the same Python SQLite snapshot as the query. SQLite can
  run the page query without the GIL, but unpacking it and building the native
  index from Python rows still hold the GIL. Native scans release it.
- `mempalace-cli`: standalone executable for vector search, stats, and benchmarks.
  It needs no Python, but platform runtime libraries may be required; the Linux
  GNU build is not a static executable suitable for a scratch container.

## Install without a Rust compiler

Install MemPalace normally. From the matching GitHub release, download the
`mempalace_native_core` wheel for your OS and CPU, then install the downloaded
wheel with `python -m pip install <wheel-file>`. Release builds attach wheels and
executables directly to the release; manual workflow runs retain Actions
artifacts. Wheels are distributed separately from the ordinary Python package.

Verify `python -c "import mempalace_core_rs"`, then select `--backend rust_exact`
or set `MEMPALACE_BACKEND=rust_exact`. The disk format continues to autodetect as
`sqlite_exact`. If the extension is unavailable or the native load fails,
the adapter can use the Python backend. When an older wheel cannot share
storage, a mixed workload switches to the Python cache for that snapshot.
Use the [exact search profiler](../benchmarks/README.md#exact-search-memory-and-latency)
with `--require-shared` to verify the installed pair. Each collection and
connection lifetime has its own snapshot. Separate processes and separate
read-only and writable handles can have independent buffers.

## Build and test from source

```sh
python -m pip install ./crates/mempalace-py
cargo test -p mempalace-core -p mempalace-cli --locked
cargo build --release --locked --bin mempalace-native
```

Run the Python backend suites with `MEMPALACE_REQUIRE_NATIVE=1` to require the
installed extension instead of accepting fallback-only coverage. CI does this
on Linux, Windows, and macOS.

## Use the executable

```sh
mempalace-native stats --db /path/to/sqlite_exact.sqlite3
mempalace-native bench --db /path/to/sqlite_exact.sqlite3
mempalace-native search --db /path/to/sqlite_exact.sqlite3 --vector '[1,0]' -k 5
mempalace-native search --db /path/to/sqlite_exact.sqlite3 --vector - < query.json
```

Supply a JSON float array with the collection's embedding dimension, produced by
the same embedding model used for ingestion. The example `[1,0]` is for a
2-dimensional fixture. This executable does not embed text. The default collection
is `mempalace_drawers`; use `--collection` to select another explicitly.

## Performance

No benchmark figures are published for this revision. Earlier measurements predate the correctness hardening and have been withdrawn. To measure the engine on your own data, run
`mempalace-native bench --db /path/to/sqlite_exact.sqlite3`. Correctness tests use synthetic
data.
