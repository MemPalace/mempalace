"""Opt-in int8 vector cache of the sqlite_exact backend, compared with the float32 one."""

import numpy as np
import pytest

from mempalace.backends.base import PalaceRef
from mempalace.backends.sqlite_exact import SQLiteExactBackend

DIM = 32


@pytest.fixture(autouse=True)
def _int8_cache(monkeypatch):
    monkeypatch.setenv("MEMPALACE_SQLITE_EXACT_CACHE", "int8")


def _open(path, read_only=False):
    backend = SQLiteExactBackend()
    options = {"read_only": True} if read_only else None
    col = backend.get_collection(
        palace=PalaceRef(id=str(path), local_path=str(path)),
        collection_name="mempalace_drawers",
        create=not read_only,
        options=options,
    )
    return backend, col


def _fill(col, n=600, seed=3):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, DIM)).astype(np.float32)
    col.add(
        ids=[f"d{i}" for i in range(n)],
        documents=[f"doc {i}" for i in range(n)],
        metadatas=[{"wing": f"w{i % 3}"} for i in range(n)],
        embeddings=X.tolist(),
    )
    return X


def _cached_matrix(col):
    return next(iter(col._handle._vector_cache.values()))[1]


def _expected(X, q, k, mask=None):
    Xn = X / np.linalg.norm(X, axis=1, keepdims=True)
    s = Xn @ (q / np.linalg.norm(q))
    if mask is not None:
        s = np.where(mask, s, -np.inf)
    return [f"d{i}" for i in np.argsort(-s, kind="mergesort")[:k]]


@pytest.mark.parametrize("value", [None, "fp32", "something-else"])
def test_cache_is_float32_unless_int8_is_asked_for(tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("MEMPALACE_SQLITE_EXACT_CACHE")
    else:
        monkeypatch.setenv("MEMPALACE_SQLITE_EXACT_CACHE", value)
    backend, col = _open(tmp_path)
    X = _fill(col, n=20)
    assert col.query(query_embeddings=[X[5].tolist()], n_results=1).ids[0] == ["d5"]
    assert _cached_matrix(col).dtype == np.float32
    backend.close()


@pytest.mark.parametrize("mode", ["int8", "fp32"])
def test_int8_and_fp32_cache_return_the_exact_top_k(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("MEMPALACE_SQLITE_EXACT_CACHE", mode)
    backend, col = _open(tmp_path)
    X = _fill(col)
    rng = np.random.default_rng(11)
    wings = np.array([f"w{i % 3}" for i in range(len(X))])
    for i in range(20):
        q = X[i * 7] + rng.normal(0, 0.3, DIM).astype(np.float32)
        res = col.query(query_embeddings=[q.tolist()], n_results=10, include=["distances"])
        assert res.ids[0] == _expected(X, q, 10)
        # Distances are the exact float32 ones, not the int8 approximation.
        exact = 1 - (X[[int(d[1:]) for d in res.ids[0]]] @ q) / (
            np.linalg.norm(X[[int(d[1:]) for d in res.ids[0]]], axis=1) * np.linalg.norm(q)
        )
        assert np.allclose(res.distances[0], exact, atol=1e-5)
        filtered = col.query(query_embeddings=[q.tolist()], n_results=10, where={"wing": "w1"})
        assert filtered.ids[0] == _expected(X, q, 10, wings == "w1")
    assert _cached_matrix(col).dtype == (np.float32 if mode == "fp32" else np.int8)
    backend.close()


def test_int8_cache_returns_float32_embeddings(tmp_path):
    backend, col = _open(tmp_path)
    X = _fill(col, n=80)
    res = col.query(query_embeddings=[X[5].tolist()], n_results=3, include=["embeddings"])
    assert res.ids[0][0] == "d5"
    assert np.allclose(res.embeddings[0][0], X[5])
    assert _cached_matrix(col).dtype == np.int8
    backend.close()


def test_int8_cache_follows_writes_after_it_was_built(tmp_path):
    backend, col = _open(tmp_path)
    X = _fill(col)
    q = X[0]
    assert col.query(query_embeddings=[q.tolist()], n_results=1).ids[0] == ["d0"]
    # A write drops the cache, so a much longer row is packed with the others.
    big = (q * 1000).tolist()
    col.add(ids=["big"], documents=["big"], metadatas=[{"wing": "w1"}], embeddings=[big])
    col.delete(ids=["d0"])
    res = col.query(query_embeddings=[q.tolist()], n_results=5, include=["distances"])
    assert res.ids[0][0] == "big" and "d0" not in res.ids[0]
    assert res.distances[0][0] == pytest.approx(0.0, abs=1e-5)
    filtered = col.query(query_embeddings=[q.tolist()], n_results=1, where={"wing": "w1"})
    assert filtered.ids[0] == ["big"]
    assert _cached_matrix(col).dtype == np.int8
    backend.close()


def test_int8_cache_skips_rows_deleted_by_another_handle(tmp_path):
    backend, col = _open(tmp_path)
    X = _fill(col, n=120)
    reader_backend, reader = _open(tmp_path, read_only=True)
    q = X[9]
    assert reader.query(query_embeddings=[q.tolist()], n_results=1).ids[0] == ["d9"]
    col.delete(ids=["d9"])
    assert "d9" not in reader.query(query_embeddings=[q.tolist()], n_results=10).ids[0]
    reader_backend.close()
    backend.close()


# Distances this close are float32 rounding, which depends on where a row sits.
_ROUNDING = 2e-6


def _answers(path, monkeypatch, queries, k, mode, **kwargs):
    """Query a fresh handle with the given cache mode."""
    monkeypatch.setenv("MEMPALACE_SQLITE_EXACT_CACHE", mode)
    backend, col = _open(path)
    try:
        results = [
            col.query(query_embeddings=[q.tolist()], n_results=k, include=["distances"], **kwargs)
            for q in queries
        ]
        dtype = _cached_matrix(col).dtype
    finally:
        backend.close()
    assert dtype == (np.int8 if mode == "int8" else np.float32)
    return [r.ids[0] for r in results], [r.distances[0] for r in results]


def _assert_same_as_fp32(path, monkeypatch, X, queries, k, **kwargs):
    """The int8 answer is as near as the fp32 one, rank by rank, and ties keep row order.

    Wherever fp32 separates rows by more than rounding, this pins ids and order.
    """
    ids, distances = _answers(path, monkeypatch, queries, k, "int8", **kwargs)
    all_ids, all_distances = _answers(path, monkeypatch, queries, len(X), "fp32", **kwargs)
    for got, got_dist, ranked, ranked_dist in zip(ids, distances, all_ids, all_distances):
        want_dist = ranked_dist[:k]
        by_id = dict(zip(ranked, ranked_dist))
        assert len(set(got)) == len(got) == len(want_dist)
        np.testing.assert_allclose(got_dist, want_dist, rtol=0, atol=_ROUNDING)
        np.testing.assert_allclose([by_id[i] for i in got], want_dist, rtol=0, atol=_ROUNDING)
        # Of several identical vectors, the earliest rows come back, in row order.
        copies: dict[bytes, list[str]] = {}
        for row in sorted(int(i[1:]) for i in ranked):
            copies.setdefault(X[row].tobytes(), []).append(f"d{row}")
        for group in copies.values():
            returned = [i for i in got if i in set(group)]
            assert returned == group[: len(returned)]
    return ids


def _store(path, X):
    backend, col = _open(path)
    names = [f"d{i}" for i in range(len(X))]
    col.add(
        ids=names,
        documents=names,
        metadatas=[{"wing": f"w{i % 3}"} for i in range(len(X))],
        embeddings=X.tolist(),
    )
    backend.close()


def _random(n, seed=5, dim=DIM):
    return np.random.default_rng(seed).normal(size=(n, dim)).astype(np.float32)


@pytest.mark.parametrize("tied", [300, 303])
def test_more_tied_rows_than_any_fixed_rerank_count(tmp_path, monkeypatch, tied):
    X = _random(10000, dim=384)
    X[1000 : 1000 + tied] = X[1000]
    _store(tmp_path, X)
    ids = _assert_same_as_fp32(tmp_path, monkeypatch, X, [X[1000], X[3]], 4)
    assert ids[0] == ["d1000", "d1001", "d1002", "d1003"]


@pytest.mark.parametrize("count", [301, 302, 303])
def test_identical_rows_stay_tied_wherever_they_sit(tmp_path, monkeypatch, count):
    # A matrix product may round the last few rows differently from the rest.
    X = np.tile(_random(1, dim=384), (count, 1))
    _store(tmp_path, X)
    ids, distances = _answers(tmp_path, monkeypatch, _random(40, seed=9, dim=384), 4, "int8")
    assert ids == [["d0", "d1", "d2", "d3"]] * 40
    assert all(len(set(d)) == 1 for d in distances)


@pytest.mark.parametrize("noise", [0.1, 0.01])
def test_near_copies_closer_than_the_int8_rounding_error(tmp_path, monkeypatch, noise):
    rng = np.random.default_rng(7)
    base = rng.normal(size=DIM)
    base /= np.linalg.norm(base)
    copies = base + rng.normal(size=(1000, DIM)) * noise / np.sqrt(DIM)
    X = np.concatenate([_random(500), copies]).astype(np.float32)
    _store(tmp_path, X)
    queries = [base.astype(np.float32), X[700], _random(1, seed=8)[0]]
    _assert_same_as_fp32(tmp_path, monkeypatch, X, queries, 10)


def test_one_much_longer_row_does_not_change_the_others(tmp_path, monkeypatch):
    X = _random(2000)
    X[17] *= 1000
    _store(tmp_path, X)
    _assert_same_as_fp32(tmp_path, monkeypatch, X, _random(10, seed=9), 10)


@pytest.mark.parametrize("magnitude", [1e20, 1e-30])
def test_very_large_and_very_small_vectors(tmp_path, monkeypatch, magnitude):
    X = _random(2000) * np.float32(magnitude)
    _store(tmp_path, X)
    queries = _random(10, seed=9)
    _assert_same_as_fp32(tmp_path, monkeypatch, X, queries, 10)
    _assert_same_as_fp32(tmp_path, monkeypatch, X, queries * np.float32(magnitude), 10)


@pytest.mark.parametrize("magnitude", [1e20, 1e-30, 2**-149])
@pytest.mark.parametrize("count", [4, 10004])
def test_int8_finite_extremes_with_ties(tmp_path, monkeypatch, magnitude, count):
    X = np.zeros((count, 2), dtype=np.float32)
    X[0, 0] = X[1, 1] = magnitude
    X[3:, 0] = -magnitude
    _store(tmp_path, X)
    for query, want in [([magnitude, 0], [0, 1, 1, 2]), ([0, 0], [1, 1, 1, 1])]:
        ids, distances = _answers(
            tmp_path, monkeypatch, [np.array(query, dtype=np.float32)], 4, "int8"
        )
        assert ids == [["d0", "d1", "d2", "d3"]]
        assert distances[0] == pytest.approx(want, abs=1e-6)


def _mixed_data(rng):
    """Random vectors with duplicates, near-copies, zero rows and uneven lengths."""
    n = int(rng.integers(1, 1500))
    dim = int(rng.choice([2, 3, 8, 33, 64]))
    X = rng.normal(size=(n, dim))
    if rng.random() < 0.3:
        X = np.rint(X)  # many exact ties between different vectors
    some = rng.random(n)
    X[some < 0.25] = X[0]
    near = (some >= 0.25) & (some < 0.5)
    X[near] = X[0] + rng.normal(size=(int(near.sum()), dim)) * 10.0 ** rng.integers(-7, -1)
    X[(some >= 0.5) & (some < 0.55)] = 0
    if rng.random() < 0.5:
        X *= 10.0 ** rng.uniform(-3, 3, size=(n, 1))
    # 1e-20 is where float32 norms lose precision.
    X *= rng.choice([1.0, 1e20, 1e-20, 1e-30])
    odd = rng.random(n) < 0.02
    X[odd] *= rng.choice([1e-15, 1e15])
    return np.clip(X, -3e38, 3e38).astype(np.float32)


@pytest.mark.parametrize("seed", range(40))
def test_int8_matches_fp32_on_random_mixed_data(tmp_path, monkeypatch, seed):
    rng = np.random.default_rng(seed)
    X = _mixed_data(rng)
    _store(tmp_path, X)
    n, dim = X.shape
    row = X[int(rng.integers(n))]
    queries = [
        X[0],
        (row * rng.uniform(0.999, 1.001, size=dim)).astype(np.float32),
        rng.normal(size=dim).astype(np.float32),
        np.zeros(dim, dtype=np.float32),
    ]
    k = int(rng.choice([1, 4, 10, 60, 1000]))
    _assert_same_as_fp32(tmp_path, monkeypatch, X, queries, k)
    _assert_same_as_fp32(tmp_path, monkeypatch, X, queries, k, where={"wing": "w1"})


def test_int8_ranks_non_finite_vectors_like_fp32(tmp_path, monkeypatch):
    X = _random(200)
    X[3, 0] = np.inf
    X[9, 1] = np.nan
    _store(tmp_path, X)
    queries = [X[0], _random(1, seed=8)[0]]  # finite queries, non-finite rows
    for k in (5, len(X)):
        got = _answers(tmp_path, monkeypatch, queries, k, "int8")
        want = _answers(tmp_path, monkeypatch, queries, k, "fp32")
        assert got[0] == want[0]
        np.testing.assert_allclose(got[1], want[1], rtol=0, atol=_ROUNDING, equal_nan=True)


@pytest.mark.parametrize("zero_rows", [0, 3])
@pytest.mark.parametrize("bad", [np.inf, np.nan])
@pytest.mark.parametrize("k", [3, 5, 50])
def test_int8_answers_a_non_finite_query_like_fp32(tmp_path, monkeypatch, k, bad, zero_rows):
    X = _random(50)
    X[10 : 10 + zero_rows] = 0
    _store(tmp_path, X)
    query = X[3].copy()
    query[0] = bad
    answers = {}
    for mode in ("fp32", "int8"):
        monkeypatch.setenv("MEMPALACE_SQLITE_EXACT_CACHE", mode)
        backend, col = _open(tmp_path)
        res = col.query(query_embeddings=[query.tolist()], n_results=k, include=["distances"])
        answers[mode] = (res.ids[0], [str(d) for d in res.distances[0]])
        backend.close()
    assert answers["int8"] == answers["fp32"]
