"""int8 vector cache of the sqlite_exact backend: approximate rank, exact float32 rerank."""

import numpy as np
import pytest

from mempalace.backends.base import PalaceRef
from mempalace.backends.sqlite_exact import SQLiteExactBackend

DIM = 32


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


@pytest.mark.parametrize("mode", ["", "fp32"])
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
    # Far outside the scale fixed at load time: the int8 row clips, the rerank is exact.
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


def _assert_same_as_fp32(path, monkeypatch, queries, k, **kwargs):
    ids, distances = _answers(path, monkeypatch, queries, k, "int8", **kwargs)
    want_ids, want_distances = _answers(path, monkeypatch, queries, k, "fp32", **kwargs)
    assert ids == want_ids
    for got, want in zip(distances, want_distances):
        np.testing.assert_allclose(got, want, rtol=0, atol=2e-6)


def _store(path, X):
    backend, col = _open(path)
    names = [f"d{i}" for i in range(len(X))]
    col.add(ids=names, documents=names, embeddings=np.asarray(X, dtype=np.float32).tolist())
    backend.close()


def _random(n, seed=5, dim=DIM):
    return np.random.default_rng(seed).normal(size=(n, dim)).astype(np.float32)


@pytest.mark.parametrize("tied", [300, 303])
def test_more_tied_rows_than_any_fixed_rerank_count(tmp_path, monkeypatch, tied):
    X = _random(10000, dim=384)
    X[1000 : 1000 + tied] = X[1000]
    _store(tmp_path, X)
    _assert_same_as_fp32(tmp_path, monkeypatch, [X[1000], X[3]], 4)
    assert _answers(tmp_path, monkeypatch, [X[1000]], 4, "int8")[0] == [
        ["d1000", "d1001", "d1002", "d1003"]
    ]


@pytest.mark.parametrize("noise", [0.1, 0.01])
def test_near_copies_closer_than_the_int8_rounding_error(tmp_path, monkeypatch, noise):
    rng = np.random.default_rng(7)
    base = rng.normal(size=DIM)
    base /= np.linalg.norm(base)
    copies = base + rng.normal(size=(1000, DIM)) * noise / np.sqrt(DIM)
    X = np.concatenate([_random(500), copies]).astype(np.float32)
    _store(tmp_path, X)
    queries = [base.astype(np.float32), X[700], _random(1, seed=8)[0]]
    _assert_same_as_fp32(tmp_path, monkeypatch, queries, 10)


def test_one_much_longer_row_does_not_change_the_others(tmp_path, monkeypatch):
    X = _random(2000)
    X[17] *= 1000
    _store(tmp_path, X)
    _assert_same_as_fp32(tmp_path, monkeypatch, _random(10, seed=9), 10)


@pytest.mark.parametrize("magnitude", [1e20, 1e-30])
def test_very_large_and_very_small_vectors(tmp_path, monkeypatch, magnitude):
    X = _random(2000) * np.float32(magnitude)
    _store(tmp_path, X)
    queries = _random(10, seed=9)
    _assert_same_as_fp32(tmp_path, monkeypatch, queries, 10)
    _assert_same_as_fp32(tmp_path, monkeypatch, queries * np.float32(magnitude), 10)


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
