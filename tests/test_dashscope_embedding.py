"""Tests for the native DashScope multimodal embedding provider."""

from __future__ import annotations

import base64
import io
import json
import types
from urllib.error import HTTPError, URLError

import numpy as np
import pytest

import mempalace.embedding as embedding
from mempalace import _once
from mempalace.config import MempalaceConfig

ENDPOINT_PATH = "/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
BASE_URL = "http://127.0.0.1:8420"
MODEL = "tongyi-embedding-vision-plus"


@pytest.fixture(autouse=True)
def isolate_provider_state(monkeypatch):
    monkeypatch.setattr(embedding, "_EF_CACHE", {})
    monkeypatch.setattr(embedding, "_DIM_CACHE", {})
    monkeypatch.delenv("MEMPALACE_DASHSCOPE_DIMENSION", raising=False)
    monkeypatch.delenv("MEMPALACE_DASHSCOPE_TPM", raising=False)
    _once.reset()


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _fake_urlopen(
    *,
    captured=None,
    responses=None,
    one_hot=False,
    shuffle=False,
    usage=None,
):
    """HTTP stand-in returning DashScope-shaped responses."""

    def fake(req, timeout=None):
        if captured is not None:
            captured.append(req)
        if responses is not None:
            item = responses.pop(0)
            if callable(item):
                item = item(req)
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, tuple) and item and item[0] == "status":
                code = item[1]
                raise HTTPError(
                    req.full_url,
                    code,
                    f"HTTP {code}",
                    hdrs=None,
                    fp=io.BytesIO(json.dumps({"code": "Throttling", "message": "slow"}).encode()),
                )
            if isinstance(item, bytes):
                return _FakeResp(item)
            return _FakeResp(json.dumps(item).encode())
        body = json.loads(req.data.decode())
        contents = body["input"]["contents"]
        dim = body.get("parameters", {}).get("dimension", 1152)
        rows = []
        for index in range(len(contents)):
            if one_hot:
                vec = [0.0] * dim
                vec[index % dim] = 1.0
            else:
                vec = [float(index + 1)] * dim
            rows.append({"index": index, "embedding": vec, "type": "text"})
        if shuffle:
            rows = list(reversed(rows))
        payload = {"output": {"embeddings": rows}}
        if usage is not None:
            payload["usage"] = usage
        return _FakeResp(json.dumps(payload).encode())

    return fake


def _fake_cfg(
    *,
    url=BASE_URL,
    model=MODEL,
    key="sk-test",
    dimension=1152,
    tpm=200000,
    embedding_model="dashscope-multimodal",
):
    return types.SimpleNamespace(
        embedding_model=embedding_model,
        embedding_api_url=url,
        embedding_api_model=model,
        embedding_api_key=key,
        embedding_device="auto",
        dashscope_dimension=dimension,
        dashscope_tpm=tpm,
    )


# ── Request shape, batching, normalization ───────────────────────────────


def test_request_target_body_and_bearer_header(monkeypatch):
    captured = []
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(captured=captured))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(
        "https://dashscope.example", MODEL, api_key="sk-secret"
    )
    out = ef(["hello", "world"])

    assert len(out) == 2
    assert len(out[0]) == 1152
    for vec in out:
        assert abs(sum(x * x for x in vec) ** 0.5 - 1.0) < 1e-6
    req = captured[0]
    assert req.full_url == "https://dashscope.example" + ENDPOINT_PATH
    assert req.get_header("Authorization") == "Bearer sk-secret"
    assert req.get_header("Content-type") == "application/json"
    assert req.get_header("User-agent", "").startswith("mempalace/")
    assert json.loads(req.data) == {
        "model": MODEL,
        "input": {"contents": [{"text": "hello"}, {"text": "world"}]},
        "parameters": {"dimension": 1152},
    }


def test_url_resolution_variants():
    ctor = embedding.DashScopeMultiModalEmbeddingFunction
    expected = BASE_URL + ENDPOINT_PATH
    assert ctor(BASE_URL, MODEL)._url == expected
    assert ctor(BASE_URL + "/", MODEL)._url == expected
    assert ctor(BASE_URL + "/api/v1", MODEL)._url == expected
    assert ctor(BASE_URL + "/api/v1/", MODEL)._url == expected
    assert ctor(expected, MODEL)._url == expected


def test_no_auth_header_without_key_and_string_input_is_one_document(monkeypatch):
    captured = []
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(captured=captured))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL)
    out = ef("single string")
    assert len(out) == 1
    assert captured[0].get_header("Authorization") is None
    body = json.loads(captured[0].data)
    assert body["input"]["contents"] == [{"text": "single string"}]


def test_empty_input_makes_no_request(monkeypatch):
    def fail(req, timeout=None):
        pytest.fail("empty input must not call the endpoint")

    monkeypatch.setattr("mempalace.llm_client.urlopen", fail)
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL)
    assert ef([]) == []
    assert ef(None) == []


def test_embed_query_delegates_to_call(monkeypatch):
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    assert ef.embed_query(["q"]) == ef(["q"])


def test_batches_are_capped_at_ten_items(monkeypatch):
    captured = []
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(captured=captured))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=128)
    out = ef([f"text {i}" for i in range(25)])
    assert len(out) == 25
    assert len(captured) == 3
    sizes = [len(json.loads(req.data)["input"]["contents"]) for req in captured]
    assert sizes == [10, 10, 5]


def test_response_rows_are_reordered_by_index(monkeypatch):
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(one_hot=True, shuffle=True))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    out = ef(["x", "y", "z"])
    for i, vec in enumerate(out):
        assert max(range(len(vec)), key=lambda j: vec[j]) == i


def test_name_identity_and_external_warning(caplog):
    with caplog.at_level("WARNING"):
        a = embedding.DashScopeMultiModalEmbeddingFunction(
            "https://dashscope.aliyuncs.com", MODEL, dimension=1152
        )
        embedding.DashScopeMultiModalEmbeddingFunction(
            "https://dashscope.aliyuncs.com", MODEL, dimension=1152
        )
    warnings = [r.message for r in caplog.records if "dashscope.aliyuncs.com" in r.message]
    assert len(warnings) == 1
    b = embedding.DashScopeMultiModalEmbeddingFunction("http://127.0.0.1", MODEL, dimension=512)
    assert MODEL in a.name() and "1152" in a.name()
    assert a.name() != b.name()
    assert a.identity == f"dashscope-multimodal:{MODEL}:1152"
    assert b.identity == f"dashscope-multimodal:{MODEL}:512"
    assert a.modalities == "text+vision"


# ── Validation ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("dimension", [64, 128, 256, 512, 1024, 1152])
def test_supported_dimensions(monkeypatch, dimension):
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=dimension)
    assert len(ef(["a"])[0]) == dimension


@pytest.mark.parametrize("dimension", [0, 1, 768, "1152", True])
def test_invalid_dimensions_rejected(dimension):
    with pytest.raises(ValueError, match="dimension"):
        embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=dimension)


def test_flash_model_dimensions_and_defaults(monkeypatch):
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())
    flash = "tongyi-embedding-vision-flash"
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, flash)
    assert ef.dimension == 768
    assert len(ef(["a"])[0]) == 768
    assert (
        embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, flash, dimension=768).dimension
        == 768
    )
    with pytest.raises(ValueError, match="64, 128, 256, 512, 768"):
        embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, flash, dimension=1152)
    assert (
        embedding.DashScopeMultiModalEmbeddingFunction(
            BASE_URL, "tongyi-embedding-vision-flash-2026-03-06"
        ).dimension
        == 768
    )
    assert (
        embedding.DashScopeMultiModalEmbeddingFunction(
            BASE_URL, "tongyi-embedding-vision-plus-2026-03-06"
        ).dimension
        == 1152
    )


def test_plus_model_rejects_flash_dimension_with_valid_values():
    with pytest.raises(ValueError, match="64, 128, 256, 512, 1024, 1152"):
        embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=768)


@pytest.mark.parametrize(
    "model", ["qwen2.5-vl-embedding", "qwen3-vl-embedding", "multimodal-embedding-v1", "other"]
)
def test_unsupported_models_are_refused_with_supported_list(model):
    with pytest.raises(ValueError, match="supported models:") as raised:
        embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, model)
    message = str(raised.value)
    assert "tongyi-embedding-vision-plus" in message
    assert "tongyi-embedding-vision-flash" in message


def test_model_id_is_stripped_and_lowercased_in_payload_and_identity(monkeypatch):
    captured = []
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(captured=captured))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(
        BASE_URL, "  Tongyi-Embedding-Vision-Plus  "
    )
    assert ef.identity == f"dashscope-multimodal:{MODEL}:1152"
    ef(["hello"])
    assert json.loads(captured[0].data)["model"] == MODEL


def test_dimension_and_tpm_config_file_and_env_precedence(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "dashscope_dimension": 512,
                "dashscope_tpm": 42000,
            }
        )
    )
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.dashscope_dimension == 512
    assert cfg.dashscope_tpm == 42000

    monkeypatch.setenv("MEMPALACE_DASHSCOPE_DIMENSION", " 256 ")
    monkeypatch.setenv("MEMPALACE_DASHSCOPE_TPM", " 4200 ")
    assert cfg.dashscope_dimension == 256
    assert cfg.dashscope_tpm == 4200


def test_dimension_and_tpm_defaults(monkeypatch, tmp_path):
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    assert cfg.dashscope_dimension is None
    assert cfg.dashscope_tpm == 200000
    monkeypatch.setenv("MEMPALACE_DASHSCOPE_DIMENSION", " ")
    monkeypatch.setenv("MEMPALACE_DASHSCOPE_TPM", " ")
    assert cfg.dashscope_dimension is None
    assert cfg.dashscope_tpm == 200000


def test_invalid_config_values_raise(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"dashscope_dimension": "nope", "dashscope_tpm": 0})
    )
    cfg = MempalaceConfig(config_dir=str(tmp_path))
    with pytest.raises(ValueError, match="dashscope_dimension"):
        _ = cfg.dashscope_dimension
    with pytest.raises(ValueError, match="dashscope_tpm"):
        _ = cfg.dashscope_tpm
    monkeypatch.setenv("MEMPALACE_DASHSCOPE_DIMENSION", "nope")
    with pytest.raises(ValueError, match="MEMPALACE_DASHSCOPE_DIMENSION"):
        _ = cfg.dashscope_dimension
    monkeypatch.setenv("MEMPALACE_DASHSCOPE_TPM", "-1")
    with pytest.raises(ValueError, match="MEMPALACE_DASHSCOPE_TPM"):
        _ = cfg.dashscope_tpm


def test_config_rejects_model_dimension_mismatch_via_embedding(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "embedding_model": "dashscope-multimodal",
                "embedding_api_url": BASE_URL,
                "embedding_api_model": MODEL,
                "dashscope_dimension": 768,
            }
        )
    )
    real_config = MempalaceConfig
    monkeypatch.setattr(
        "mempalace.config.MempalaceConfig",
        lambda *a, **k: real_config(config_dir=str(tmp_path)),
    )
    with pytest.raises(ValueError, match="valid dimensions: 64, 128, 256, 512, 1024, 1152"):
        embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")


def test_config_file_dimension_is_used_by_factory(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "embedding_model": "dashscope-multimodal",
                "embedding_api_url": BASE_URL,
                "embedding_api_model": "tongyi-embedding-vision-flash",
                "dashscope_dimension": 512,
                "dashscope_tpm": 12345,
            }
        )
    )
    real_config = MempalaceConfig
    monkeypatch.setattr(
        "mempalace.config.MempalaceConfig",
        lambda *a, **k: real_config(config_dir=str(tmp_path)),
    )
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())
    ef = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert ef.dimension == 512
    assert ef._tpm == 12345
    assert ef.identity == "dashscope-multimodal:tongyi-embedding-vision-flash:512"


def test_estimate_tokens_counts_chinese_as_one_each():
    assert embedding._estimate_dashscope_text_tokens("hello world!") == 3
    assert embedding._estimate_dashscope_text_tokens("你好世界") == 4
    assert embedding._estimate_dashscope_text_tokens("hello你好") == 4


@pytest.mark.parametrize(
    "response, match, n_inputs",
    [
        ([1, 2, 3], "non-object response", 1),
        ({"error": {"message": "bad"}}, "no 'output' object", 1),
        ({"output": "nope"}, "no 'output' object", 1),
        ({"output": {}}, "no 'output.embeddings' array", 1),
        ({"output": {"embeddings": "nope"}}, "no 'output.embeddings' array", 1),
        (
            {"output": {"embeddings": [{"index": 0, "embedding": [1.0] * 64}]}},
            "embeddings for",
            2,
        ),
        (
            {
                "output": {
                    "embeddings": [
                        {"index": 1, "embedding": [1.0] * 64},
                        {"index": 2, "embedding": [0.0] * 63 + [1.0]},
                    ]
                }
            },
            "non-contiguous",
            2,
        ),
        (
            {"output": {"embeddings": [{"index": 0}]}},
            "malformed embeddings",
            1,
        ),
        (
            {"output": {"embeddings": [{"index": 0, "embedding": 1.0}]}},
            "non-vector embeddings",
            1,
        ),
        (
            {"output": {"embeddings": [{"index": 0, "embedding": [1.0]}]}},
            "width",
            1,
        ),
        (
            {
                "output": {
                    "embeddings": [
                        {"index": 0, "embedding": [float("nan")] + [1.0] * 63},
                        {"index": 1, "embedding": [1.0] * 64},
                    ]
                }
            },
            "NaN or infinite",
            2,
        ),
        (
            {
                "output": {
                    "embeddings": [
                        {"index": 0, "embedding": [0.0] * 64},
                        {"index": 1, "embedding": [1.0] + [0.0] * 63},
                    ]
                }
            },
            "zero or invalid",
            2,
        ),
    ],
)
def test_malformed_responses_raise_safe_embedding_api_error(monkeypatch, response, match, n_inputs):
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(responses=[response]))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    with pytest.raises(embedding.EmbeddingAPIError, match=match) as raised:
        ef([f"input {i}" for i in range(n_inputs)])
    assert "sk-" not in str(raised.value)
    assert len(str(raised.value)) < 1500


def test_error_response_body_is_redacted_and_truncated(monkeypatch):
    secret = "sk-ECHOEDSECRET123"
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(
            responses=[
                {
                    "message": f"Incorrect key {secret} " + "x" * 5000,
                }
            ]
        ),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    with pytest.raises(embedding.EmbeddingAPIError) as raised:
        ef(["a"])
    assert secret not in str(raised.value)
    assert len(str(raised.value)) < 1000


def test_transport_error_masks_url_credentials(monkeypatch):
    def boom(req, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr("mempalace.llm_client.urlopen", boom)
    ef = embedding.DashScopeMultiModalEmbeddingFunction(
        "https://user:hunter2pass@dash.example?key=SECRETKEY", MODEL
    )
    with pytest.raises(embedding.EmbeddingAPIError) as raised:
        ef(["a"])
    text = str(raised.value)
    assert "hunter2pass" not in text
    assert "SECRETKEY" not in text
    assert "dash.example" in text


# ── Retries ──────────────────────────────────────────────────────────────


def test_retries_429_and_5xx_with_bounded_exponential_delay(monkeypatch):
    sleeps = []
    captured = []
    fake_time = types.SimpleNamespace(
        monotonic=lambda: 0.0, sleep=lambda value: sleeps.append(value)
    )
    monkeypatch.setattr(embedding, "time", fake_time)
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(
            captured=captured,
            responses=[("status", 429), ("status", 503), _success_for_dim(64)],
        ),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    out = ef(["a"])
    assert len(out) == 1
    assert len(out[0]) == 64
    assert sleeps == [2.0, 4.0]
    assert len(captured) == 3


def _success_for_dim(dim):
    return {"output": {"embeddings": [{"index": 0, "embedding": [1.0] * dim, "type": "text"}]}}


def test_retry_is_bounded_on_persistent_429(monkeypatch):
    sleeps = []
    captured = []
    fake_time = types.SimpleNamespace(
        monotonic=lambda: 0.0, sleep=lambda value: sleeps.append(value)
    )
    monkeypatch.setattr(embedding, "time", fake_time)
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(
            captured=captured,
            responses=[("status", 429)] * 10,
        ),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    with pytest.raises(embedding.EmbeddingAPIError, match="failed"):
        ef(["a"])
    assert embedding._DASHSCOPE_MAX_RETRIES == 5
    assert len(captured) == embedding._DASHSCOPE_MAX_RETRIES + 1
    assert sleeps == [2.0, 4.0, 8.0, 16.0, 30.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_non_retryable_4xx_is_not_retried(monkeypatch, status):
    sleeps = []
    fake_time = types.SimpleNamespace(
        monotonic=lambda: 0.0, sleep=lambda value: sleeps.append(value)
    )
    monkeypatch.setattr(embedding, "time", fake_time)
    captured = []
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(captured=captured, responses=[("status", status)]),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    with pytest.raises(embedding.EmbeddingAPIError, match="failed"):
        ef(["a"])
    assert len(captured) == 1
    assert sleeps == []


def test_transport_error_is_not_retried(monkeypatch):
    sleeps = []
    fake_time = types.SimpleNamespace(
        monotonic=lambda: 0.0, sleep=lambda value: sleeps.append(value)
    )
    monkeypatch.setattr(embedding, "time", fake_time)
    captured = []

    def boom(req, timeout=None):
        captured.append(req)
        raise URLError("connection refused")

    monkeypatch.setattr("mempalace.llm_client.urlopen", boom)
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64)
    with pytest.raises(embedding.EmbeddingAPIError, match="failed"):
        ef(["a"])
    assert len(captured) == 1
    assert sleeps == []


# ── TPM sliding window ───────────────────────────────────────────────────


def _text_for_tokens(tokens: int) -> str:
    return "a" * (tokens * 4 - 3)


def test_tpm_sliding_window_waits_until_oldest_request_expires(monkeypatch):
    clock = [100.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(embedding, "time", fake_time)
    captured = []
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(captured=captured, usage={"input_tokens": 60}),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64, tpm=100)
    text = _text_for_tokens(60)
    ef([text])
    assert sleeps == []
    clock[0] += 59.0
    ef([text])
    assert sleeps == [1.0]
    assert len(captured) == 2


def test_tpm_uses_usage_input_tokens_when_present(monkeypatch):
    clock = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(embedding, "time", fake_time)
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(usage={"input_tokens": 90}),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64, tpm=90)
    text = _text_for_tokens(5)
    ef([text])
    ef([text])
    # The first response billed 90 tokens even though the local estimate was 5;
    # the second request must wait until the 60-second window clears.
    assert sleeps == [60.0]


def test_oversized_request_fails_fast_without_http_or_sleep(monkeypatch):
    sleeps = []
    fake_time = types.SimpleNamespace(
        monotonic=lambda: 0.0, sleep=lambda value: sleeps.append(value)
    )
    monkeypatch.setattr(embedding, "time", fake_time)
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        lambda *a, **k: pytest.fail("oversized request must not be sent"),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64, tpm=10)
    with pytest.raises(embedding.EmbeddingAPIError, match="TPM"):
        ef(["x" * 1000])
    assert sleeps == []


def test_thread_safe_window_reservations_respect_tpm(monkeypatch):
    import threading

    clock = [0.0]
    lock = threading.Lock()
    sleeps = []

    def sleep(seconds):
        with lock:
            sleeps.append(seconds)
            clock[0] += seconds

    fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    monkeypatch.setattr(embedding, "time", fake_time)
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        _fake_urlopen(usage={"input_tokens": 60}),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=64, tpm=100)
    text = _text_for_tokens(60)
    errors = []

    def worker():
        try:
            ef([text])
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    assert sleeps == [60.0]


# ── Factory, identity, describe_device ───────────────────────────────────


def test_factory_builds_and_caches_with_key_fingerprint_and_settings(monkeypatch):
    cfg = _fake_cfg(key="sk-first", dimension=512, tpm=100000)
    monkeypatch.setattr("mempalace.config.MempalaceConfig", lambda *a, **k: cfg)
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())
    a = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    b = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert isinstance(a, embedding.DashScopeMultiModalEmbeddingFunction)
    assert a is b
    assert a.dimension == 512
    assert a.identity == f"dashscope-multimodal:{MODEL}:512"

    cfg.embedding_api_key = "sk-rotated"
    c = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert c is not a
    assert "sk-" not in repr(c.name())

    cfg.embedding_api_key = "sk-rotated"
    cfg.dashscope_dimension = 1024
    d = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert d is not c
    assert d.dimension == 1024

    cfg.dashscope_tpm = 50000
    e = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert e is not d


def test_factory_requires_url_and_model(monkeypatch):
    monkeypatch.setattr(
        "mempalace.config.MempalaceConfig",
        lambda *a, **k: _fake_cfg(url=None),
    )
    with pytest.raises(ValueError, match="requires an endpoint"):
        embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")

    monkeypatch.setattr(
        "mempalace.config.MempalaceConfig",
        lambda *a, **k: _fake_cfg(model=None),
    )
    with pytest.raises(ValueError, match="requires a model"):
        embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")


def test_factory_honors_dimension_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMPALACE_DASHSCOPE_DIMENSION", "256")
    real_config = MempalaceConfig
    monkeypatch.setattr(
        "mempalace.config.MempalaceConfig",
        lambda *a, **k: real_config(config_dir=str(tmp_path)),
    )
    monkeypatch.setenv("MEMPALACE_EMBEDDING_API_URL", BASE_URL)
    monkeypatch.setenv("MEMPALACE_EMBEDDING_API_MODEL", MODEL)
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())
    ef = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert ef.dimension == 256
    assert ef.identity == f"dashscope-multimodal:{MODEL}:256"


def test_clear_cache_keeps_live_instance_usable(monkeypatch):
    cfg = _fake_cfg(dimension=512)
    monkeypatch.setattr("mempalace.config.MempalaceConfig", lambda *a, **k: cfg)
    captured = []
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(captured=captured))
    ef = embedding.get_embedding_function(device="cpu", model="dashscope-multimodal")
    assert ef.identity == f"dashscope-multimodal:{MODEL}:512"
    assert embedding.clear_embedding_cache() == 1
    assert ef.identity == f"dashscope-multimodal:{MODEL}:512"
    out = ef(["after clear"])
    assert len(out) == 1 and len(out[0]) == 512
    assert len(captured) == 1


def test_describe_device_reports_dashscope(monkeypatch):
    cfg = _fake_cfg(url="http://10.0.0.1:8420")
    monkeypatch.setattr("mempalace.config.MempalaceConfig", lambda *a, **k: cfg)
    assert embedding.describe_device() == "dashscope-multimodal (http://10.0.0.1:8420)"
    cfg.embedding_api_url = None
    assert embedding.describe_device() == "dashscope-multimodal"


def test_current_model_name_and_identity_do_not_make_http_call(monkeypatch):
    cfg = _fake_cfg(dimension=512)
    monkeypatch.setattr("mempalace.config.MempalaceConfig", lambda *a, **k: cfg)
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        lambda *a, **k: pytest.fail("identity must not probe the endpoint"),
    )
    assert embedding.current_model_name("dashscope-multimodal") == (
        f"dashscope-multimodal:{MODEL}:512"
    )
    ident = embedding.get_embedder_identity(model="dashscope-multimodal")
    assert ident.model_name == f"dashscope-multimodal:{MODEL}:512"
    assert ident.dimension == 512


def test_whitelist_guard_and_legacy_identity_normalization():
    assert embedding._resolve_embedding_model("dashscope-multimodal") == ("dashscope-multimodal")
    assert (
        embedding._normalize_stored_model_name(f"dashscope-multimodal:{MODEL}:1152")
        == f"dashscope-multimodal:{MODEL}:1152"
    )
    assert embedding._normalize_stored_model_name("dashscope-multimodal") == "minilm"
    assert embedding._normalize_stored_model_name("minilm") == "minilm"
    with pytest.raises(embedding.UnknownEmbeddingModelError, match="dashscope-multimodal"):
        embedding._resolve_embedding_model("dashscope-multimodalx")


# ── Native media path ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "suffix, expected_mime",
    [(".png", "image/png"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg")],
)
def test_embed_media_sends_local_image_data_uri(monkeypatch, tmp_path, suffix, expected_mime):
    image = tmp_path / f"photo{suffix}"
    payload = b"not-decoded-image-bytes"
    image.write_bytes(payload)
    captured = []
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen(captured=captured))
    ef = embedding.DashScopeMultiModalEmbeddingFunction(
        BASE_URL, MODEL, api_key="sk-key", dimension=512
    )
    out = ef.embed_media(image, "image")
    assert len(out) == 512
    assert abs(sum(x * x for x in out) ** 0.5 - 1.0) < 1e-6
    body = json.loads(captured[0].data)
    expected_uri = f"data:{expected_mime};base64," + base64.b64encode(payload).decode("ascii")
    assert body["input"]["contents"] == [{"image": expected_uri}]
    assert body["parameters"] == {"dimension": 512}
    assert captured[0].get_header("Authorization") == "Bearer sk-key"


def test_embed_media_rejects_audio_and_video_before_sending(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        lambda *a, **k: pytest.fail("rejected media must not be sent"),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=512)
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"audio")
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    with pytest.raises(ValueError, match="audio"):
        ef.embed_media(audio, "audio")
    with pytest.raises(ValueError, match="video"):
        ef.embed_media(video, "video")


def test_embed_media_validates_local_image_before_sending(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        lambda *a, **k: pytest.fail("invalid media must not be sent"),
    )
    ef = embedding.DashScopeMultiModalEmbeddingFunction(BASE_URL, MODEL, dimension=512)
    with pytest.raises(FileNotFoundError):
        ef.embed_media(tmp_path / "missing.png", "image")
    with pytest.raises(ValueError, match="remote image"):
        ef.embed_media("https://example.com/a.png", "image")
    for suffix in (".gif", ".bmp", ".webp"):
        unsupported = tmp_path / f"a{suffix}"
        unsupported.write_bytes(b"not-jpeg-or-png")
        with pytest.raises(ValueError, match="JPEG and PNG"):
            ef.embed_media(unsupported, "image")
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        ef.embed_media(empty, "image")
    huge = tmp_path / "huge.png"
    huge.write_bytes(b"x" * (3 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="3 MB"):
        ef.embed_media(huge, "image")


class _FakeCollection:
    def __init__(self):
        self.upserts = []

    def get(self, *, ids, include):
        return types.SimpleNamespace(ids=[], metadatas=[])

    def upsert(self, **kwargs):
        self.upserts.append(kwargs)


def test_media_storage_real_dashscope_path_metadata_and_rejections(monkeypatch, tmp_path):
    from mempalace import palace
    from mempalace.media import MediaAssetError, asset_from_path, store_media_asset

    image = tmp_path / "photo.png"
    image.write_bytes(b"png-bytes")
    asset = asset_from_path(image, source_root=tmp_path, media_type="image", project="demo")
    cfg = _fake_cfg(dimension=512)
    collection = _FakeCollection()
    monkeypatch.setattr("mempalace.config.MempalaceConfig", lambda *a, **k: cfg)
    monkeypatch.setattr(
        palace,
        "get_collection",
        lambda palace_path, collection_name=None: collection,
    )
    monkeypatch.setattr("mempalace.llm_client.urlopen", _fake_urlopen())

    assert store_media_asset(asset, str(tmp_path / "palace")) == 1
    upsert = collection.upserts[0]
    vector = upsert["embeddings"][0]
    assert len(vector) == 512
    assert np.linalg.norm(vector) == pytest.approx(1.0)
    metadata = upsert["metadatas"][0]
    assert metadata["embedding_identity"] == f"dashscope-multimodal:{MODEL}:512"
    assert metadata["embedding_model"] == metadata["embedding_identity"]
    assert metadata["embedding_dimension"] == 512
    assert metadata["embedding_modalities"] == "text+vision"
    assert metadata["media_type"] == "image"
    assert metadata["room"] == "media"
    assert metadata["filed_at"] == metadata["indexed_at"]

    # Local audio/video are rejected clearly, before any HTTP request.
    monkeypatch.setattr(
        "mempalace.llm_client.urlopen",
        lambda *a, **k: pytest.fail("audio/video must not be sent"),
    )
    for suffix, media_type in ((".wav", "audio"), (".mp4", "video")):
        path = tmp_path / f"clip{suffix}"
        path.write_bytes(b"media")
        bad_asset = asset_from_path(
            path, source_root=tmp_path, media_type=media_type, project="demo"
        )
        with pytest.raises(MediaAssetError, match="local image assets only"):
            store_media_asset(bad_asset, str(tmp_path / "palace"))


def test_failed_dashscope_build_keeps_media_gate_setup_error(monkeypatch, tmp_path):
    from mempalace import palace
    from mempalace.media import MediaAssetSetupError, asset_from_path, store_media_asset

    image = tmp_path / "photo.png"
    image.write_bytes(b"png")
    asset = asset_from_path(image, source_root=tmp_path, media_type="image", project="demo")
    cfg = _fake_cfg(url=None)
    monkeypatch.setattr("mempalace.config.MempalaceConfig", lambda *a, **k: cfg)
    monkeypatch.setattr(
        palace, "get_collection", lambda *a, **k: pytest.fail("must not open collection")
    )
    with pytest.raises(MediaAssetSetupError, match="DashScope multimodal provider"):
        store_media_asset(asset, str(tmp_path / "palace"))


def test_set_embedder_cli_records_full_dashscope_identity(monkeypatch, tmp_path, capsys):
    import sys

    from mempalace import palace
    from mempalace.backends.base import EmbedderIdentity
    from mempalace.cli import main

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    palace_path = tmp_path / "palace"
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "palace_path": str(palace_path),
                "embedding_model": "dashscope-multimodal",
                "embedding_api_url": BASE_URL,
                "embedding_api_model": MODEL,
                "dashscope_dimension": 512,
            }
        )
    )
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("MEMPALACE_BACKEND", "sqlite_exact")
    monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("MEMPALACE_DASHSCOPE_DIMENSION", raising=False)
    monkeypatch.delenv("MEMPALACE_DASHSCOPE_TPM", raising=False)
    monkeypatch.setattr(embedding, "_EF_CACHE", {})

    collection = palace.get_collection(str(palace_path), create=True)
    # Simulate a palace produced by the local patch that recorded only the bare
    # provider name while embedding with this model and dimension.
    collection.set_embedder_identity(EmbedderIdentity("dashscope-multimodal", 512))
    palace.clear_validated_embedder_identity(str(palace_path))

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mempalace",
            "--palace",
            str(palace_path),
            "palace",
            "set-embedder",
            "--model",
            "dashscope-multimodal",
            "--force",
        ],
    )
    assert main() in (None, 0)
    captured = capsys.readouterr()
    assert f"dashscope-multimodal:{MODEL}:512" in captured.out
    assert "(dim=512)" in captured.out

    stored = collection.get_stored_embedder_identity()
    assert stored.model_name == f"dashscope-multimodal:{MODEL}:512"


def test_opening_palace_with_bare_dashscope_identity_raises(monkeypatch, tmp_path):
    from mempalace import palace
    from mempalace.backends.base import EmbedderIdentity, EmbedderIdentityMismatchError

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    palace_path = tmp_path / "palace"
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "palace_path": str(palace_path),
                "embedding_model": "dashscope-multimodal",
                "embedding_api_url": BASE_URL,
                "embedding_api_model": MODEL,
                "dashscope_dimension": 512,
            }
        )
    )
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("MEMPALACE_BACKEND", "sqlite_exact")
    monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("MEMPALACE_DASHSCOPE_DIMENSION", raising=False)
    monkeypatch.delenv("MEMPALACE_DASHSCOPE_TPM", raising=False)
    monkeypatch.setattr(embedding, "_EF_CACHE", {})

    collection = palace.get_collection(str(palace_path), create=True)
    collection.set_embedder_identity(EmbedderIdentity("dashscope-multimodal", 512))
    palace.clear_validated_embedder_identity(str(palace_path))

    with pytest.raises(EmbedderIdentityMismatchError, match="dashscope-multimodal"):
        palace.get_collection(str(palace_path), create=False)
