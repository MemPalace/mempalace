"""Offline tests for GenericONNXEmbedding and its e5-small preset.

Real models are pulled from HuggingFace on first use, so these tests mock
huggingface_hub.hf_hub_download, tokenizers.Tokenizer, and
onnxruntime.InferenceSession to keep CI fast and network-free - same
approach as test_embeddinggemma.py.

Skipped when the multilingual deps aren't installed (huggingface_hub/
tokenizers/numpy) - CI runs only core deps by default.
"""

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("huggingface_hub")
pytest.importorskip("tokenizers")

import mempalace.embedding as embedding  # noqa: E402  (after importorskip)
from mempalace.generic_onnx_embedding import (  # noqa: E402
    GenericONNXEmbedding,
    _derived_ef_name,
    build_generic_onnx_ef,
    e5_small_ef,
)


@pytest.fixture(autouse=True)
def isolate_embedding_state(monkeypatch):
    monkeypatch.setattr(embedding, "_EF_CACHE", {})


class _FakeSession:
    """Stand-in for onnxruntime.InferenceSession.

    Returns a per-token tensor of shape (batch, seq, hidden) whose values
    are the 1-based token position, so masked-mean and cls pooling produce
    different, predictable numbers.
    """

    def __init__(self, *args, input_names=("input_ids", "attention_mask"), hidden=8, **kwargs):
        self._input_names = input_names
        self._hidden = hidden
        self.seen_feeds = []

    def get_inputs(self):
        class _In:
            def __init__(self, name):
                self.name = name

        return [_In(n) for n in self._input_names]

    def run(self, _output_names, feed):
        self.seen_feeds.append(feed)
        ids = feed["input_ids"]
        batch, seq = ids.shape
        pos = np.arange(1, seq + 1, dtype=np.float32)  # 1-based position per token
        hidden = np.tile(pos[None, :, None], (batch, 1, self._hidden))
        return [hidden]


class _FakeTokenizer:
    """Stand-in for tokenizers.Tokenizer that records the texts it encodes.

    Token count equals the text length in characters, capped at the enabled
    truncation length; every row is padded to the longest row in the batch
    with attention-mask zeros, mirroring enable_padding().
    """

    def __init__(self):
        self.encoded_texts = []
        self._max = None

    def enable_padding(self):
        pass

    def enable_truncation(self, max_length):
        self._max = max_length

    def encode_batch(self, texts):
        self.encoded_texts.extend(texts)
        lengths = [min(len(t), self._max or len(t)) for t in texts]
        width = max(lengths) if lengths else 0

        class _Enc:
            def __init__(self, n):
                self.ids = [1] * n + [0] * (width - n)
                self.attention_mask = [1] * n + [0] * (width - n)

        return [_Enc(n) for n in lengths]


@pytest.fixture
def offline_model(monkeypatch):
    """Patch network/model deps; returns the shared fake session and tokenizer."""
    session = _FakeSession()
    tokenizer = _FakeTokenizer()
    monkeypatch.setattr(
        "huggingface_hub.hf_hub_download", lambda repo, filename, **kw: f"/fake/{filename}"
    )
    monkeypatch.setattr("tokenizers.Tokenizer.from_file", staticmethod(lambda path: tokenizer))
    monkeypatch.setattr("onnxruntime.InferenceSession", lambda *a, **kw: session)
    return session, tokenizer


def _make_ef(**overrides):
    kwargs = dict(repo="acme/test-model", onnx_file="model.onnx", ef_name="test_ef")
    kwargs.update(overrides)
    return GenericONNXEmbedding(**kwargs)


_CUDA_PROVIDERS = ["CUDAExecutionProvider", "CPUExecutionProvider"]


@pytest.fixture
def session_events(offline_model, monkeypatch):
    session, _ = offline_model
    events = []

    def create_session(*args, **kwargs):
        events.append("session")
        return session

    monkeypatch.setattr(embedding, "_CUDA_PRELOAD_DONE", False)
    monkeypatch.setattr("onnxruntime.preload_dlls", lambda: events.append("preload"), raising=False)
    monkeypatch.setattr("onnxruntime.InferenceSession", create_session)
    return events


@pytest.mark.parametrize("factory", [_make_ef, e5_small_ef], ids=["generic", "e5-small"])
def test_cuda_preloads_before_session(session_events, factory):
    factory(preferred_providers=_CUDA_PROVIDERS)(["text"])
    assert session_events == ["preload", "session"]


@pytest.mark.parametrize("factory", [_make_ef, e5_small_ef], ids=["generic", "e5-small"])
def test_cpu_session_skips_cuda_preload(session_events, factory):
    factory(preferred_providers=["CPUExecutionProvider"])(["text"])
    assert session_events == ["session"]


def test_cuda_preload_is_shared_with_embeddinggemma(session_events):
    import onnxruntime as ort

    _make_ef(preferred_providers=_CUDA_PROVIDERS)(["text"])
    e5_small_ef(preferred_providers=_CUDA_PROVIDERS)(["text"])
    embedding._new_embeddinggemma_session(ort, "model.onnx", None, 0, _CUDA_PROVIDERS)
    assert session_events == ["preload", "session", "session", "session"]


# --- construction-time validation (no model load needed) ---


def test_empty_repo_rejected():
    with pytest.raises(ValueError, match="repo"):
        GenericONNXEmbedding(repo="", onnx_file="model.onnx")


def test_bad_pooling_rejected():
    with pytest.raises(ValueError, match="pooling"):
        _make_ef(pooling="max")


def test_bad_batch_size_rejected():
    with pytest.raises(ValueError, match="batch_size"):
        _make_ef(batch_size=0)


@pytest.mark.parametrize("threads", [0, 3])
@pytest.mark.parametrize("preset", [False, True])
def test_sessions_disable_cpu_arena(offline_model, monkeypatch, threads, preset):
    session, _ = offline_model
    seen = []

    def create_session(*args, sess_options=None, providers=None):
        seen.append((sess_options, providers))
        return session

    monkeypatch.setattr("onnxruntime.InferenceSession", create_session)
    factory = e5_small_ef if preset else _make_ef
    ef = factory(intra_op_num_threads=threads, preferred_providers=["CPUExecutionProvider"])
    ef(["first"])
    ef(["second", "third"])
    assert len(seen) == 1
    options, providers = seen[0]
    assert options.enable_cpu_mem_arena is False
    assert options.intra_op_num_threads == threads
    assert providers == ["CPUExecutionProvider"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("repo", "acme/other"),
        ("file", "other.onnx"),
        ("subfolder", "export"),
        ("max_len", "256"),
        ("pooling", "cls"),
        ("doc_prefix", "passage: "),
        ("query_prefix", "query: "),
        ("ef_name", "other_space"),
    ],
)
@pytest.mark.parametrize("model", ["generic-onnx", "e5-small"])
def test_fingerprint_scopes_onnx_settings(tmp_path, monkeypatch, field, value, model):
    from mempalace.config import MempalaceConfig
    from mempalace.hub_client import SEARCH_SETTINGS

    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", model)
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    before = cfg.search_config_fingerprint
    env = f"MEMPALACE_EMBEDDING_ONNX_{field.upper()}"
    monkeypatch.setenv(env, value)
    after = cfg.search_config_fingerprint
    assert (after != before) == (model == "generic-onnx")
    assert (f"embedding_onnx_{field}", (env,), ("embedding", "generic-onnx")) in SEARCH_SETTINGS


@pytest.mark.parametrize("model", ["e5-small", "generic-onnx"])
@pytest.mark.parametrize(
    "field,value", [("repo", "acme/other"), ("doc_prefix", ""), ("query_prefix", " ")]
)
def test_file_config_onnx_overrides_route_cli_and_proxies(
    tmp_path, monkeypatch, model, field, value
):
    import argparse
    import json
    from unittest.mock import Mock

    from mempalace import cli, mcp_light_server, mcp_proxy
    from mempalace.config import MempalaceConfig
    from mempalace.hub_client import SEARCH_OVERRIDE_ENV_VARS, search_settings_overridden

    for name in SEARCH_OVERRIDE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config_dir = tmp_path / ".mempalace"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps({"embedding_model": model, "embedding_onnx_repo": "acme/model"})
    )
    monkeypatch.setenv(f"MEMPALACE_EMBEDDING_ONNX_{field.upper()}", value)
    local = model == "generic-onnx"
    assert search_settings_overridden() is local
    args = argparse.Namespace(query="needle", results=5, backend=None, global_backend=None)
    assert cli._search_args_forwardable(args) is (not local)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "mempalace_search", "arguments": {"query": "needle"}},
    }
    assert mcp_proxy._search_stays_local(request, None) is local

    # Exercise the light proxy's actual decision before either backend runs.
    palace = str(tmp_path / "palace")
    fingerprint = MempalaceConfig(palace_path=palace).search_config_fingerprint
    hub = Mock(base_url="http://127.0.0.1:9", info={"search_config_fingerprint": fingerprint})
    proxy = mcp_light_server._LightHubProxy(hub, palace)
    fallback = Mock(return_value={"local": True})
    monkeypatch.setattr(proxy, "_fallback_local", fallback)

    class Forwarded(Exception):
        pass

    forward = Mock(side_effect=Forwarded)
    monkeypatch.setattr(proxy, "_dispatch_to_hub", forward)
    light = {**request, "params": {"name": "palace_query", "arguments": "FIND needle"}}
    if local:
        assert proxy.handle(light) == {"local": True}
        forward.assert_not_called()
    else:
        with pytest.raises(Forwarded):
            proxy.handle(light)
        fallback.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("repo", "other/model"),
        ("onnx_file", "other.onnx"),
        ("revision", "a" * 40),
        ("subfolder", "exports"),
        ("tokenizer_file", "other.json"),
        ("max_len", 256),
        ("pooling", "cls"),
        ("doc_prefix", "doc: "),
        ("query_prefix", "query: "),
        ("normalize", False),
        ("ef_name", "other"),
    ],
)
def test_identity_captures_every_vector_setting(field, value):
    baseline = _make_ef()
    assert _make_ef(**{field: value}).identity != baseline.identity
    assert _make_ef(batch_size=1, intra_op_num_threads=3).identity == baseline.identity


# --- embedding behavior against the fake model ---


def test_tokenizers_1_compiles_with_truncation_and_padding(offline_model, monkeypatch):
    from types import SimpleNamespace

    session, compiled = offline_model
    compiled._max = 3

    class TokenizerV1:
        def compile(self):
            assert self.truncation.max_length == 3
            assert vars(self.padding) == {}
            return compiled

    tokenizer = TokenizerV1()
    monkeypatch.setattr("tokenizers.Tokenizer.from_file", staticmethod(lambda path: tokenizer))
    monkeypatch.setattr("tokenizers.Truncation", SimpleNamespace, raising=False)
    monkeypatch.setattr("tokenizers.Padding", SimpleNamespace, raising=False)
    assert _make_ef(max_len=3)(["abcdef", "x"])
    assert session.seen_feeds[0]["attention_mask"].tolist() == [[1, 1, 1], [1, 0, 0]]


@pytest.mark.parametrize("pooling", ["mean", "cls"])
def test_rank_two_output_rejected_even_when_batch_equals_sequence(
    offline_model, monkeypatch, pooling
):
    session, _ = offline_model

    def run(_, feed):
        assert feed["input_ids"].shape == (3, 3)
        return [np.arange(24, dtype=np.float32).reshape(3, 8)]

    monkeypatch.setattr(session, "run", run)
    with pytest.raises(ValueError, match=r"expected.*\(batch, seq, hidden\).*\(3, 8\)"):
        _make_ef(pooling=pooling, normalize=False)(["a", "bb", "ccc"])


def test_rank_three_output_pools_each_text(offline_model):
    vectors = _make_ef(normalize=False)(["a", "bb", "ccc"])
    assert vectors == [[1.0] * 8, [1.5] * 8, [2.0] * 8]


def test_split_hub_shards_are_colocated_before_session(offline_model, monkeypatch, tmp_path):
    from pathlib import Path

    hub = tmp_path / "hub"
    snapshot = hub / "models--acme--test-model" / "snapshots" / "rev" / "onnx"
    snapshot.mkdir(parents=True)
    for filename, shard, content in (
        ("model.onnx", "aa", b"graph"),
        ("model.onnx_data", "bb", b"weights"),
    ):
        blob = hub / "blobs" / shard / "digest"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(content)
        try:
            (snapshot / filename).symlink_to(blob)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlink unavailable: {exc}")

    def open_session(path, **kwargs):
        model = Path(path)
        assert model.name == "model.onnx"
        data = model.with_name("model.onnx_data")
        assert model.resolve().parent == data.resolve().parent
        assert model.read_bytes() == b"graph"
        assert data.read_bytes() == b"weights"
        return offline_model[0]

    monkeypatch.setattr(
        "huggingface_hub.hf_hub_download", lambda repo, filename, **kw: str(snapshot / filename)
    )
    monkeypatch.setattr("onnxruntime.InferenceSession", open_session)
    assert _make_ef()(["x"])


@pytest.mark.parametrize(
    "error_name,absence_cached,expect_warning",
    [
        ("EntryNotFoundError", False, False),
        ("LocalEntryNotFoundError", True, False),
        ("LocalEntryNotFoundError", False, True),
        ("GatedRepoError", False, True),
        ("OSError", False, True),
    ],
)
def test_optional_data_errors_preserve_single_file_models(
    offline_model, monkeypatch, caplog, error_name, absence_cached, expect_warning
):
    from unittest.mock import Mock

    from huggingface_hub import _CACHED_NO_EXIST, utils

    error_type = getattr(utils, error_name) if error_name != "OSError" else OSError
    error_kwargs = {"response": Mock(headers={})} if error_name == "GatedRepoError" else {}

    def download(repo, filename, **kwargs):
        if filename == "model.onnx_data":
            raise error_type("cause of external data lookup failure", **error_kwargs)
        return f"/cached/{filename}"

    def cache(repo, filename, *, revision):
        assert (repo, filename, revision) == ("acme/test-model", "onnx/model.onnx_data", "test-rev")
        return _CACHED_NO_EXIST if absence_cached else None

    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", cache)
    assert _make_ef(revision="test-rev")(["x"])
    assert ("cause of external data lookup failure" in caplog.text) is expect_warning


@pytest.mark.parametrize("cache_result", ["known-absent", None, "/cached/unnamed-tokenizer"])
def test_offline_root_tokenizer_requires_exact_negative_cache_entry(
    offline_model, monkeypatch, cache_result
):
    from huggingface_hub import _CACHED_NO_EXIST
    from huggingface_hub.utils import LocalEntryNotFoundError

    calls = []

    def download(repo, filename, *, revision, subfolder=None):
        calls.append((repo, filename, revision, subfolder))
        if filename == "custom.json" and subfolder:
            raise LocalEntryNotFoundError("offline")
        return f"/cached/{filename}"

    def cache(repo, filename, *, revision):
        assert (repo, filename, revision) == ("acme/test-model", "nested/onnx/custom.json", "rev")
        return _CACHED_NO_EXIST if cache_result == "known-absent" else cache_result

    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    monkeypatch.setattr("huggingface_hub.try_to_load_from_cache", cache)
    ef = _make_ef(subfolder="nested/onnx", tokenizer_file="custom.json", revision="rev")
    root_call = ("acme/test-model", "custom.json", "rev", None)
    if cache_result == "known-absent":
        assert ef(["x"])
        assert calls[-1] == root_call
    else:
        with pytest.raises(LocalEntryNotFoundError, match="offline"):
            ef(["x"])
        assert root_call not in calls


def test_e5_downloads_all_files_at_pinned_revision(offline_model, monkeypatch):
    calls = []

    def download(repo, filename, **kwargs):
        calls.append((repo, filename, kwargs))
        return f"/cached/{filename}"

    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    ef = embedding.get_embedding_function(model="e5-small", device="cpu")
    assert ef(["x"])
    kwargs = {"subfolder": "onnx", "revision": "614241f622f53c4eeff9890bdc4f31cfecc418b3"}
    assert calls == [
        ("intfloat/multilingual-e5-small", filename, kwargs)
        for filename in ("model.onnx", "model.onnx_data", "tokenizer.json")
    ]


@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
def test_e5_palace_write_and_query_keep_symmetric_prefix(
    offline_model, tmp_path, monkeypatch, backend
):
    from mempalace import palace

    _, tokenizer = offline_model
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "e5-small")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_DEVICE", "cpu")
    path = str(tmp_path / "palace")
    col = palace.get_collection(path, backend=backend, create=True)
    col.add(ids=["a"], documents=["документ"], metadatas=[{}])
    assert tokenizer.encoded_texts == ["query: документ"]
    col = palace.get_collection(path, backend=backend, create=False)
    assert col.query(query_texts=["запрос"], n_results=1).ids == [["a"]]
    assert tokenizer.encoded_texts == ["query: документ", "query: запрос"]


def test_prefixes_split_by_path(offline_model):
    _, tokenizer = offline_model
    ef = _make_ef(doc_prefix="passage: ", query_prefix="query: ")
    ef(["alpha"])
    ef.embed_query(["alpha"])
    assert tokenizer.encoded_texts == ["passage: alpha", "query: alpha"]


def test_call_accepts_bare_string_and_empty(offline_model):
    ef = _make_ef()
    assert len(ef("alpha")) == 1
    assert ef([]) == []
    assert ef(None) == []
    assert ef.embed_query(None) == []


def test_vectors_l2_normalized(offline_model):
    ef = _make_ef()
    vecs = np.asarray(ef(["alpha", "beta longer text"]))
    norms = np.linalg.norm(vecs, axis=1)
    assert np.allclose(norms, 1.0, atol=1e-5)


def test_mean_pooling_ignores_padding(offline_model):
    """The short row of a padded batch must equal the same row embedded alone."""
    ef = _make_ef(normalize=False)
    padded = ef(["ab", "abcdefghij"])[0]
    alone = ef(["ab"])[0]
    assert np.allclose(padded, alone, atol=1e-6)
    assert np.allclose(padded, 1.5)


def test_cls_pooling_takes_first_token(offline_model):
    ef = _make_ef(pooling="cls", normalize=False)
    vec = np.asarray(ef(["abcd"])[0])
    # Fake hidden state holds the 1-based token position; CLS is position 1.
    assert np.allclose(vec, 1.0)


def test_token_type_ids_fed_only_when_declared(monkeypatch):
    session = _FakeSession(input_names=("input_ids", "attention_mask", "token_type_ids"))
    tokenizer = _FakeTokenizer()
    monkeypatch.setattr("huggingface_hub.hf_hub_download", lambda repo, filename, **kw: "/fake/f")
    monkeypatch.setattr("tokenizers.Tokenizer.from_file", staticmethod(lambda path: tokenizer))
    monkeypatch.setattr("onnxruntime.InferenceSession", lambda *a, **kw: session)
    ef = _make_ef()
    ef(["alpha"])
    assert "token_type_ids" in session.seen_feeds[0]

    plain = _FakeSession()  # declares no token_type_ids
    monkeypatch.setattr("onnxruntime.InferenceSession", lambda *a, **kw: plain)
    ef2 = _make_ef(ef_name="other")
    ef2(["alpha"])
    assert "token_type_ids" not in plain.seen_feeds[0]


def test_batching_preserves_order_and_count(offline_model):
    ef = _make_ef(batch_size=2, normalize=False)
    texts = ["a" * length for length in (4, 1, 7, 2, 5)]
    vecs = ef(texts)
    assert len(vecs) == 5
    assert np.allclose(vecs, np.repeat([[2.5], [1.0], [4.0], [1.5], [3.0]], 8, axis=1))


def test_legacy_chroma_protocol_is_explicit():
    assert _make_ef().is_legacy() is True
    assert e5_small_ef().name() == "e5_small_384"


@pytest.mark.parametrize("subfolder", ["onnx", "", "."])
def test_tokenizer_download_paths(offline_model, monkeypatch, subfolder):
    from huggingface_hub.utils import EntryNotFoundError

    calls = []

    def download(repo, filename, **kwargs):
        calls.append((filename, kwargs.get("subfolder")))
        if filename == "tokenizer.json" and kwargs.get("subfolder"):
            raise EntryNotFoundError("tokenizer lives in the repo root")
        return f"/fake/{filename}"

    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    _make_ef(subfolder=subfolder)(["a"])
    directory = subfolder if subfolder not in ("", ".") else None
    expected = [
        ("model.onnx", directory),
        ("model.onnx_data", directory),
        ("tokenizer.json", directory),
    ]
    if directory:
        expected.append(("tokenizer.json", None))
    assert calls == expected


def test_tokenizer_fallback_uses_compatible_hub_import(offline_model, monkeypatch):
    import sys
    import types

    # huggingface_hub 0.20 exports this through utils, but has no errors module.
    from huggingface_hub.utils import EntryNotFoundError

    utils = types.ModuleType("huggingface_hub.utils")
    utils.EntryNotFoundError = EntryNotFoundError
    from huggingface_hub.utils import LocalEntryNotFoundError

    utils.LocalEntryNotFoundError = LocalEntryNotFoundError
    monkeypatch.setitem(sys.modules, "huggingface_hub.utils", utils)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", None)
    calls = []

    def download(repo, filename, **kwargs):
        calls.append((filename, kwargs.get("subfolder")))
        if filename == "tokenizer.json" and kwargs.get("subfolder"):
            raise EntryNotFoundError("not in subfolder")
        return f"/fake/{filename}"

    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    e5_small_ef()(["a"])
    assert calls[-2:] == [("tokenizer.json", "onnx"), ("tokenizer.json", None)]


@pytest.mark.parametrize("error_type", [OSError, PermissionError])
def test_tokenizer_network_and_auth_errors_propagate(offline_model, monkeypatch, error_type):
    calls = []

    def download(repo, filename, **kwargs):
        calls.append((filename, kwargs.get("subfolder")))
        if filename == "tokenizer.json":
            raise error_type("cannot fetch tokenizer")
        return f"/fake/{filename}"

    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    with pytest.raises(error_type, match="cannot fetch tokenizer"):
        _make_ef()(["a"])
    assert ("tokenizer.json", None) not in calls


@pytest.mark.parametrize(
    "error_name",
    ["LocalEntryNotFoundError", "HfHubHTTPError", "RepositoryNotFoundError", "GatedRepoError"],
)
def test_tokenizer_hub_network_and_auth_errors_never_fall_back(
    offline_model, monkeypatch, error_name
):
    from unittest.mock import Mock

    from huggingface_hub import utils

    error_type = getattr(utils, error_name)
    error_kwargs = {} if error_name == "LocalEntryNotFoundError" else {"response": Mock(headers={})}
    calls = []

    def download(repo, filename, **kwargs):
        calls.append((filename, kwargs.get("subfolder")))
        if filename == "tokenizer.json" and kwargs.get("subfolder"):
            raise error_type("network or authentication failure", **error_kwargs)
        return f"/cached-root/{filename}"

    session_factory = Mock(return_value=offline_model[0])
    monkeypatch.setattr("huggingface_hub.hf_hub_download", download)
    monkeypatch.setattr("onnxruntime.InferenceSession", session_factory)
    with pytest.raises(error_type):
        _make_ef()(["a"])
    assert ("tokenizer.json", None) not in calls
    session_factory.assert_not_called()


@pytest.mark.parametrize(
    "provider,expected", [("DmlExecutionProvider", 1), ("CPUExecutionProvider", 2)]
)
def test_shared_session_run_concurrency(offline_model, provider, expected):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    session, _ = offline_model
    ef = _make_ef(preferred_providers=[provider])
    ef._lazy_load()
    start = threading.Barrier(2)
    second_entered = threading.Event()
    lock = threading.Lock()
    active = maximum = 0
    original_run = session.run

    def run(*args):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                second_entered.set()
        try:
            second_entered.wait(timeout=0.3)
            return original_run(*args)
        finally:
            with lock:
                active -= 1

    session.run = run

    def embed(text):
        start.wait(timeout=5)
        return ef([text])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(embed, ["alpha", "beta"]))
    assert all(len(result) == 1 for result in results)
    assert maximum == expected


# --- identity names ---


def test_e5_preset_identity_and_symmetric_prefix(offline_model):
    _, tokenizer = offline_model
    ef = e5_small_ef()
    assert ef.name() == "e5_small_384"
    ef(["документ"])
    ef.embed_query(["запрос"])
    assert tokenizer.encoded_texts == ["query: документ", "query: запрос"]


def test_derived_ef_name_stable_and_model_sensitive():
    a = _derived_ef_name("intfloat/multilingual-e5-small", "model.onnx")
    b = _derived_ef_name("intfloat/multilingual-e5-small", "model_O4.onnx")
    assert a == "onnx_intfloat_multilingual_e5_small_model_onnx"
    assert a != b  # a different export must trip the identity check


# --- config plumbing (MempalaceConfig unit level) ---


def test_config_onnx_fields_from_file(tmp_path):
    import json

    from mempalace.config import MempalaceConfig

    with open(tmp_path / "config.json", "w") as f:
        json.dump(
            {
                "embedding_onnx_repo": "acme/enc",
                "embedding_onnx_file": "model_q8.onnx",
                "embedding_onnx_pooling": "CLS",
                "embedding_onnx_max_len": 256,
                "embedding_onnx_doc_prefix": "passage: ",
                "embedding_onnx_ef_name": "acme_enc_768",
            },
            f,
        )
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.embedding_onnx_repo == "acme/enc"
    assert cfg.embedding_onnx_file == "model_q8.onnx"
    assert cfg.embedding_onnx_pooling == "cls"
    assert cfg.embedding_onnx_max_len == 256
    # Trailing space of the prefix must survive resolution.
    assert cfg.embedding_onnx_doc_prefix == "passage: "
    assert cfg.embedding_onnx_ef_name == "acme_enc_768"


def test_config_onnx_defaults(tmp_path):
    from mempalace.config import MempalaceConfig

    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.embedding_onnx_repo is None
    assert cfg.embedding_onnx_file == "model.onnx"
    assert cfg.embedding_onnx_subfolder == "onnx"
    assert cfg.embedding_onnx_pooling == "mean"
    assert cfg.embedding_onnx_max_len == 512
    assert cfg.embedding_onnx_doc_prefix == ""
    assert cfg.embedding_onnx_query_prefix == ""
    assert cfg.embedding_onnx_ef_name is None


def test_config_onnx_prefix_env_not_stripped(tmp_path, monkeypatch):
    from mempalace.config import MempalaceConfig

    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_DOC_PREFIX", "query: ")
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.embedding_onnx_doc_prefix == "query: "


# --- config-driven resolution (env layer; file config isolated via conftest HOME) ---


def test_build_e5_preset_ignores_config(monkeypatch):
    monkeypatch.delenv("MEMPALACE_EMBEDDING_ONNX_REPO", raising=False)
    ef = build_generic_onnx_ef("e5-small")
    assert ef.name() == "e5_small_384"


def test_build_generic_requires_repo(monkeypatch):
    monkeypatch.delenv("MEMPALACE_EMBEDDING_ONNX_REPO", raising=False)
    with pytest.raises(ValueError, match="embedding_onnx_repo"):
        build_generic_onnx_ef("generic-onnx")


def test_build_generic_reads_env(monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_REPO", "acme/enc")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_DOC_PREFIX", "query: ")
    ef = build_generic_onnx_ef("generic-onnx")
    assert ef.name() == _derived_ef_name("acme/enc", "model.onnx")
    # Trailing space of the prefix must survive resolution.
    assert ef._doc_prefix == "query: "


def test_build_generic_explicit_ef_name_wins(monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_REPO", "acme/enc")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_EF_NAME", "my_space_768")
    ef = build_generic_onnx_ef("generic-onnx")
    assert ef.name() == "my_space_768"


# --- factory integration ---


def test_factory_resolves_e5_small_and_caches(offline_model, monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "e5-small")
    ef1 = embedding.get_embedding_function(device="cpu")
    ef2 = embedding.get_embedding_function(device="cpu")
    assert isinstance(ef1, GenericONNXEmbedding)
    assert ef1.name() == "e5_small_384"
    assert ef1 is ef2  # cached per (providers, model)


def test_factory_resolves_generic_onnx(offline_model, monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "generic-onnx")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_REPO", "acme/enc")
    ef = embedding.get_embedding_function(device="cpu")
    assert isinstance(ef, GenericONNXEmbedding)
