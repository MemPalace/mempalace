import logging
import re
import sys
from types import SimpleNamespace

import pytest

import mempalace.embedding as embedding


@pytest.fixture(autouse=True)
def isolate_embedding_state(monkeypatch):
    monkeypatch.setattr(embedding, "_EF_CACHE", {})
    # Tests that fake CUDA must not run the real onnxruntime.preload_dlls();
    # the preload tests below turn it back on.
    monkeypatch.setattr(embedding, "_CUDA_PRELOAD_DONE", True)


def test_embeddinggemma2_factory_is_lazy_cached_and_identity_tracks_settings(monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "embeddinggemma2")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_DEVICE", "cpu")
    monkeypatch.setenv("MEMPALACE_EMBEDDINGGEMMA2_DIMENSION", "768")
    monkeypatch.setenv("MEMPALACE_EMBEDDINGGEMMA2_MODALITIES", "text")
    first = embedding.get_embedding_function()
    assert first is embedding.get_embedding_function()
    assert first._model is None
    assert embedding.probe_dimension() == 768
    identity = embedding.get_embedder_identity()
    assert identity.model_name == first.identity
    assert "google/embeddinggemma-2@" in identity.model_name
    monkeypatch.setenv("MEMPALACE_EMBEDDINGGEMMA2_DIMENSION", "256")
    second = embedding.get_embedding_function()
    assert second is not first
    assert embedding.get_embedder_identity().dimension == 256
    assert embedding.current_model_name() != identity.model_name
    monkeypatch.setenv("MEMPALACE_EMBEDDINGGEMMA2_MODALITIES", "all")
    assert embedding.get_embedding_function().identity != second.identity


class _FakeMiniLM:
    """Stands in for the MiniLM ONNX class so no model is loaded."""

    built = []

    def __init__(self, preferred_providers=None, intra_op_num_threads=0):
        self.preferred_providers = preferred_providers
        _FakeMiniLM.built.append(self)


def _fake_minilm(monkeypatch):
    _FakeMiniLM.built = []
    monkeypatch.setattr(embedding, "_build_ef_class", lambda: _FakeMiniLM)


def _fallback_warnings(caplog):
    return [r for r in caplog.records if "Unknown embedding_model" in r.getMessage()]


@pytest.mark.parametrize(
    "model",
    ["all-minilm-l6-v2", "minilm-l6", "", "none", "open", "gemma", "gemma2"],
    ids=["non-canonical", "other-name", "empty", "null", "open", "gemma", "gemma2"],
)
def test_unknown_embedding_model_falls_back_to_minilm_with_one_warning(monkeypatch, caplog, model):
    """An unrecognized model keeps the historical MiniLM fallback, and every
    call resolves to the same cached function that ``"minilm"`` gets."""
    _fake_minilm(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        first = embedding.get_embedding_function(device="cpu", model=model)
        second = embedding.get_embedding_function(device="cpu", model=model)
        minilm = embedding.get_embedding_function(device="cpu", model="minilm")

    assert isinstance(first, _FakeMiniLM)
    assert first is second is minilm
    assert len(_FakeMiniLM.built) == 1
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1
    assert repr(model) in warnings[0].getMessage()
    assert "falling back to 'minilm'" in warnings[0].getMessage()
    assert "`mempalace repair rebuild-index`" in warnings[0].getMessage()
    assert "did you mean" not in warnings[0].getMessage()


@pytest.mark.parametrize(
    "model",
    [
        "embeddinggemm2",
        "embeddinggema",
        "embedinggemma",
        "embeddingemma2",
        "EmbeddingGema2",
        "embeddinggemma-300m",
        "embeddinggemma3",
    ],
)
def test_embeddinggemma_near_miss_raises_instead_of_falling_back(monkeypatch, caplog, model):
    """A misspelled EmbeddingGemma name would file MiniLM vectors that only a
    full re-embed can replace, so it stops with a hint instead."""
    _fake_minilm(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        with pytest.raises(embedding.UnknownEmbeddingModelError) as excinfo:
            embedding.get_embedding_function(device="cpu", model=model)
    message = str(excinfo.value)
    assert repr(model.strip().lower()) in message
    assert "did you mean 'embeddinggemma' or 'embeddinggemma2'?" in message
    assert "Valid values: embeddinggemma, embeddinggemma2, minilm, openai-compat" in message
    assert isinstance(excinfo.value, ValueError)
    assert not _FakeMiniLM.built
    assert not _fallback_warnings(caplog)


@pytest.mark.parametrize(
    "model",
    ["openai", "openai_compat", "openaicompat", "OpenAI", "opnai-compat", "openai-compatible"],
)
def test_openai_compat_near_miss_raises_instead_of_falling_back(monkeypatch, caplog, model):
    """Someone who meant remote embeddings would get local MiniLM vectors that
    only a full re-embed can replace, so a near miss of ``openai-compat`` stops
    with a hint instead, like an EmbeddingGemma typo does."""
    _fake_minilm(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        with pytest.raises(embedding.UnknownEmbeddingModelError) as excinfo:
            embedding.get_embedding_function(device="cpu", model=model)
    message = str(excinfo.value)
    assert repr(model.strip().lower()) in message
    assert "did you mean 'openai-compat'?" in message
    assert "embeddinggemma' or" not in message
    assert "Valid values: embeddinggemma, embeddinggemma2, minilm, openai-compat" in message
    assert "Not falling back to 'minilm'" in message
    assert not _FakeMiniLM.built
    assert not _fallback_warnings(caplog)


@pytest.mark.parametrize(
    "model, expected",
    [
        ("OpenAI-Compat", "openai-compat"),
        (" openai-compat ", "openai-compat"),
        ("EmbeddingGemma2", "embeddinggemma2"),
        (" EmbeddingGemma ", "embeddinggemma"),
        ("embeddinggemma", "embeddinggemma"),
        ("embeddinggemma2", "embeddinggemma2"),
        ("MiniLM", "minilm"),
    ],
)
def test_known_models_resolve_case_insensitively(model, expected):
    """Names are compared stripped and lowercased, as config.embedding_model
    already normalizes them, so a capitalized known name is that model."""
    assert embedding._resolve_embedding_model(model) == expected


@pytest.mark.parametrize(
    "a, b, distance",
    [
        ("", "", 0),
        ("embeddinggemma", "embeddinggemma", 0),
        ("embeddinggemm2", "embeddinggemma2", 1),
        ("embeddinggema", "embeddinggemma", 1),
        ("kitten", "sitting", 3),
        ("", "abc", 3),
    ],
)
def test_edit_distance(a, b, distance):
    assert embedding._edit_distance(a, b) == distance
    assert embedding._edit_distance(b, a) == distance


def test_configured_embeddinggemma_typo_raises_through_the_chroma_backend(monkeypatch, tmp_path):
    """The Chroma backend used to swallow factory errors and open with
    chromadb's default function; the typo error must get through it."""
    import json

    from mempalace.backends.chroma import ChromaBackend

    (tmp_path / "config.json").write_text(json.dumps({"embedding_model": "embeddinggemm2"}))
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
    _fake_minilm(monkeypatch)

    with pytest.raises(embedding.UnknownEmbeddingModelError):
        embedding.get_embedding_function()
    with pytest.raises(embedding.UnknownEmbeddingModelError):
        ChromaBackend._resolve_embedding_function()
    with pytest.raises(embedding.UnknownEmbeddingModelError):
        embedding.describe_device()


@pytest.mark.parametrize(
    "configured, raw",
    [
        ("notamodel", "'notamodel'"),
        ("all-minilm-l6-v2", "'all-minilm-l6-v2'"),
        ("", "'' (empty)"),
        (None, "null"),
    ],
    ids=["unknown", "non-canonical", "empty", "null"],
)
def test_configured_unknown_model_falls_back_and_records_minilm(
    monkeypatch, tmp_path, caplog, configured, raw
):
    """The same fallback through ``config.json``, the path mine, search and
    the MCP server take. The config resolves the name, so the identity a
    fresh palace records and checks is the model that embeds it, ``minilm``,
    and correcting the config to ``minilm`` later is not a model swap."""
    import json

    from mempalace.config import MempalaceConfig

    (tmp_path / "config.json").write_text(json.dumps({"embedding_model": configured}))
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
    monkeypatch.setenv("MEMPALACE_EMBEDDING_DEVICE", "cpu")
    _fake_minilm(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        assert MempalaceConfig().embedding_model == "minilm"
        ef = embedding.get_embedding_function()
        assert embedding.get_embedding_function() is ef
        assert embedding.describe_device() == "cpu"
        assert embedding.current_model_name() == "minilm"
        assert MempalaceConfig().embedding_model == "minilm"
    assert ef is embedding.get_embedding_function(device="cpu", model="minilm")
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1
    # How the configured value appears: quoted strings, an empty string
    # flagged as such, and a JSON null as null rather than the string 'none'.
    assert f"Unknown embedding_model {raw}" in warnings[0].getMessage()
    assert "'none'" not in warnings[0].getMessage()


def test_unknown_model_from_the_environment_falls_back(monkeypatch, caplog):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "all-MiniLM-L6-v2")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_DEVICE", "cpu")
    _fake_minilm(monkeypatch)
    from mempalace.config import MempalaceConfig

    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        ef = embedding.get_embedding_function()
        assert MempalaceConfig().embedding_model == "minilm"
        assert embedding.current_model_name() == "minilm"
    assert ef is embedding.get_embedding_function(device="cpu", model="minilm")
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1
    assert "'all-minilm-l6-v2'" in warnings[0].getMessage()


@pytest.mark.parametrize("source", ["env", "config.json"])
@pytest.mark.parametrize(
    "configured, hint",
    [
        ("embeddinggemm2", "did you mean 'embeddinggemma' or 'embeddinggemma2'?"),
        ("openai", "did you mean 'openai-compat'?"),
    ],
)
def test_config_refuses_near_misses(monkeypatch, tmp_path, caplog, source, configured, hint):
    """A near miss raises from the config itself, before anything reads the
    model to stamp an identity or open a palace."""
    import json

    from mempalace.config import MempalaceConfig

    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    if source == "env":
        monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", configured)
    else:
        monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
        (tmp_path / "config.json").write_text(json.dumps({"embedding_model": configured}))
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        with pytest.raises(embedding.UnknownEmbeddingModelError, match=re.escape(hint)):
            MempalaceConfig().embedding_model
        with pytest.raises(embedding.UnknownEmbeddingModelError, match=re.escape(hint)):
            embedding.current_model_name()
    assert not _fallback_warnings(caplog)


@pytest.mark.parametrize(
    "configured, expected",
    [
        ("minilm", "minilm"),
        ("EmbeddingGemma", "embeddinggemma"),
        (" embeddinggemma2 ", "embeddinggemma2"),
        ("OpenAI-Compat", "openai-compat"),
    ],
)
def test_config_keeps_supported_names(monkeypatch, tmp_path, caplog, configured, expected):
    import json

    from mempalace.config import MempalaceConfig

    (tmp_path / "config.json").write_text(json.dumps({"embedding_model": configured}))
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        assert MempalaceConfig().embedding_model == expected
    assert not _fallback_warnings(caplog)


def test_search_config_fingerprint_stays_total_for_a_near_miss(monkeypatch, tmp_path):
    """The Hub fingerprint must never raise; a typo gets its own digest and the
    direct path reports the actionable error."""
    import json

    from mempalace.config import MempalaceConfig

    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_EMBEDDING_MODEL", raising=False)
    digests = {}
    for name in ("embeddinggemm2", "minilm", "notamodel"):
        (tmp_path / "config.json").write_text(
            json.dumps({"palace_path": str(tmp_path / "palace"), "embedding_model": name})
        )
        digests[name] = MempalaceConfig().search_config_fingerprint
    assert digests["notamodel"] == digests["minilm"]
    assert digests["embeddinggemm2"] != digests["minilm"]


def test_known_models_do_not_warn(monkeypatch, caplog):
    _fake_minilm(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        embedding.get_embedding_function(device="cpu", model=" MiniLM ")
    assert not _fallback_warnings(caplog)


def test_invalid_embeddinggemma2_dimension_still_raises(monkeypatch):
    """The fallback covers unknown model names only; a known model with an
    invalid setting still fails closed."""
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "embeddinggemma2")
    monkeypatch.setenv("MEMPALACE_EMBEDDINGGEMMA2_DIMENSION", "300")
    with pytest.raises(ValueError, match="embeddinggemma2_dimension"):
        embedding.get_embedding_function(device="cpu")


def test_embedding_wrapper_selects_query_and_metadata_document_methods(monkeypatch):
    from mempalace.backends import embedding_wrapper as ew

    class Provider:
        calls = []

        def __call__(self, input):
            raise AssertionError("asymmetric provider should use explicit methods")

        def embed_query(self, input):
            self.calls.append(("query", input))
            return [[1.0, 0.0]]

        def embed_documents(self, input, metadatas=None):
            self.calls.append(("documents", input, metadatas))
            return [[0.0, 1.0]]

    provider = Provider()
    monkeypatch.setattr(embedding, "get_embedding_function", lambda: provider)
    assert ew._embed_texts(["where is authentication?"], query=True) == [[1.0, 0.0]]
    assert ew._embed_texts(["def auth(): pass"], metadatas=[{"source_file": "auth.py"}]) == [
        [0.0, 1.0]
    ]
    assert provider.calls == [
        ("query", ["where is authentication?"]),
        ("documents", ["def auth(): pass"], [{"source_file": "auth.py"}]),
    ]


def test_auto_picks_cuda(monkeypatch):
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
    )

    assert embedding._resolve_providers("auto") == (
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        "cuda",
    )


def test_auto_falls_to_cpu(monkeypatch):
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])

    assert embedding._resolve_providers("auto") == (["CPUExecutionProvider"], "cpu")


def test_auto_skips_coreml_for_embeddinggemma(monkeypatch):
    """auto must not hand EmbeddingGemma to CoreML.

    CoreML supports only a fraction of that model's quantized graph and
    returns an all-NaN hidden state without erroring, so a Mac user with no
    explicit embedding_device would silently embed (and, under `repair
    rebuild-index`, persist) degenerate vectors.
    """
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["CoreMLExecutionProvider", "CPUExecutionProvider"],
    )

    assert embedding._resolve_providers("auto", "embeddinggemma") == (
        ["CPUExecutionProvider"],
        "cpu",
    )


@pytest.mark.parametrize("model", ["minilm", None])
def test_auto_skips_coreml_for_minilm(monkeypatch, model):
    """MiniLM's session builder removes CoreML, so do not advertise it."""
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["CoreMLExecutionProvider", "CPUExecutionProvider"],
    )

    assert embedding._resolve_providers("auto", model) == (
        ["CPUExecutionProvider"],
        "cpu",
    )


@pytest.mark.parametrize("has_coreml", [True, False])
def test_explicit_coreml_for_minilm_warns_once_and_uses_cpu(monkeypatch, caplog, has_coreml):
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: (["CoreMLExecutionProvider"] if has_coreml else []) + ["CPUExecutionProvider"],
    )
    for _ in range(2):
        assert embedding._resolve_providers("coreml", "minilm") == (
            ["CPUExecutionProvider"],
            "cpu",
        )
    warnings = [record.getMessage() for record in caplog.records if "MiniLM" in record.getMessage()]
    assert len(warnings) == 1
    assert "CPU" in warnings[0] and "CoreML" in warnings[0]


def test_auto_still_picks_cuda_for_embeddinggemma(monkeypatch):
    """Only CoreML is implicated; CUDA stays the preferred accelerator."""
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["CUDAExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"],
    )

    assert embedding._resolve_providers("auto", "embeddinggemma") == (
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        "cuda",
    )


def test_explicit_coreml_is_still_honored_for_embeddinggemma(monkeypatch):
    """An explicit embedding_device=coreml is a deliberate choice, so the
    denylist (which only guards *automatic* selection) leaves it alone. The
    witness probe in EmbeddinggemmaONNX._lazy_load is what keeps it safe."""
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["CoreMLExecutionProvider", "CPUExecutionProvider"],
    )

    assert embedding._resolve_providers("coreml", "embeddinggemma") == (
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        "coreml",
    )


def test_cuda_missing_warns_with_gpu_extra(monkeypatch, caplog):
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])

    assert embedding._resolve_providers("cuda") == (["CPUExecutionProvider"], "cpu")
    assert "mempalace[gpu]" in caplog.text


def test_coreml_missing_warns_with_coreml_extra(monkeypatch, caplog):
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])

    assert embedding._resolve_providers("coreml", "embeddinggemma") == (
        ["CPUExecutionProvider"],
        "cpu",
    )
    assert "mempalace[coreml]" in caplog.text


def test_dml_missing_warns_with_dml_extra(monkeypatch, caplog):
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])

    assert embedding._resolve_providers("dml") == (["CPUExecutionProvider"], "cpu")
    assert "mempalace[dml]" in caplog.text


def test_dml_missing_with_wheel_installed_explains_the_overlap(monkeypatch, caplog):
    """#2981: 'Install mempalace[dml]' cannot help when the DirectML wheel is
    already installed -- chromadb's CPU onnxruntime overwrites it."""
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])
    monkeypatch.setattr(
        embedding,
        "_distribution_installed",
        lambda name: name == "onnxruntime-directml",
    )

    assert embedding._resolve_providers("dml") == (["CPUExecutionProvider"], "cpu")
    assert (
        "onnxruntime-directml is installed but its execution provider is not active" in caplog.text
    )
    assert "same onnxruntime/ package directory" in caplog.text
    assert (
        "uv pip install --reinstall-package onnxruntime-directml onnxruntime-directml"
        in caplog.text
    )
    assert "pip install --force-reinstall --no-deps onnxruntime-directml" in caplog.text
    # A uv tool environment is not the active one, so the command names it.
    assert f'--python "{sys.executable}"' in caplog.text
    # The extra is installed: advising it again would contradict the hint.
    assert "Install mempalace[dml]" not in caplog.text


def test_cuda_missing_without_gpu_wheel_keeps_the_extra_hint_only(monkeypatch, caplog):
    """No extra guidance when the accelerator wheel is simply not installed."""
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])
    monkeypatch.setattr(embedding, "_distribution_installed", lambda name: False)

    assert embedding._resolve_providers("cuda") == (["CPUExecutionProvider"], "cpu")
    assert "mempalace[gpu]" in caplog.text
    assert "overwrite" not in caplog.text


def test_auto_with_an_overwritten_wheel_explains_the_overlap_once(monkeypatch, caplog):
    """``auto`` is the default device, so most affected installs only reach it."""
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])
    monkeypatch.setattr(
        embedding, "_distribution_installed", lambda name: name == "onnxruntime-directml"
    )

    for _ in range(2):
        assert embedding._resolve_providers("auto") == (["CPUExecutionProvider"], "cpu")
    assert caplog.text.count("onnxruntime-directml is installed but") == 1
    assert "onnxruntime-gpu" not in caplog.text


def test_auto_on_a_plain_cpu_install_stays_quiet_and_looks_once(monkeypatch, caplog):
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])
    looked_up = []
    monkeypatch.setattr(
        embedding, "_distribution_installed", lambda name: looked_up.append(name) or False
    )

    for _ in range(3):
        assert embedding._resolve_providers("auto") == (["CPUExecutionProvider"], "cpu")
    assert sorted(looked_up) == ["onnxruntime-directml", "onnxruntime-gpu"]
    assert caplog.text == ""


def test_auto_does_not_blame_the_wheel_when_the_model_skips_its_provider(monkeypatch, caplog):
    """The provider is active; ``auto`` avoids it for this model only."""
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    monkeypatch.setitem(embedding._AUTO_PROVIDER_DENYLIST, "minilm", {"DmlExecutionProvider"})
    monkeypatch.setattr(
        embedding, "_distribution_installed", lambda name: name == "onnxruntime-directml"
    )

    assert embedding._resolve_providers("auto", "minilm") == (["CPUExecutionProvider"], "cpu")
    assert caplog.text == ""


def test_unknown_device_warns_once(monkeypatch, caplog):
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: ["CPUExecutionProvider"])

    assert embedding._resolve_providers("bogus") == (["CPUExecutionProvider"], "cpu")
    assert embedding._resolve_providers("bogus") == (["CPUExecutionProvider"], "cpu")
    assert caplog.text.count("Unknown embedding_device") == 1


def test_onnxruntime_import_error_falls_back_to_cpu(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "onnxruntime":
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert embedding._resolve_providers("cuda") == (["CPUExecutionProvider"], "cpu")


def test_get_embedding_function_caches_by_resolved_provider_tuple(monkeypatch):
    class DummyEF:
        def __init__(self, preferred_providers, intra_op_num_threads=0):
            self.preferred_providers = preferred_providers

    monkeypatch.setattr(embedding, "_build_ef_class", lambda: DummyEF)
    monkeypatch.setattr(
        embedding,
        "_resolve_providers",
        lambda device, model=None: (["CPUExecutionProvider"], "cpu"),
    )

    first = embedding.get_embedding_function("cpu", "minilm")
    second = embedding.get_embedding_function("auto", "minilm")

    assert first is second
    assert first.preferred_providers == ["CPUExecutionProvider"]


def test_intra_op_session_options_caps_threads():
    so = embedding._intra_op_session_options(3)
    assert so is not None
    assert so.intra_op_num_threads == 3


def test_intra_op_session_options_uncapped_returns_none():
    assert embedding._intra_op_session_options(0) is None
    assert embedding._intra_op_session_options(-1) is None


def test_get_embedding_function_threads_cap_passed_to_minilm_ef(monkeypatch):
    captured = {}

    class DummyEF:
        def __init__(self, preferred_providers, intra_op_num_threads=0):
            captured["threads"] = intra_op_num_threads

    monkeypatch.setattr(embedding, "_build_ef_class", lambda: DummyEF)
    monkeypatch.setattr(
        embedding,
        "_resolve_providers",
        lambda device, model=None: (["CPUExecutionProvider"], "cpu"),
    )
    monkeypatch.setattr(embedding, "_resolve_intra_op_threads", lambda: 2)

    embedding.get_embedding_function("cpu", "minilm")

    assert captured["threads"] == 2


def test_get_embedding_function_threads_cap_passed_to_embeddinggemma(monkeypatch):
    captured = {}

    class DummyGemma:
        def __init__(self, preferred_providers=None, intra_op_num_threads=0, batch_size=32):
            captured["threads"] = intra_op_num_threads

    monkeypatch.setattr(embedding, "EmbeddinggemmaONNX", DummyGemma)
    monkeypatch.setattr(
        embedding,
        "_resolve_providers",
        lambda device, model=None: (["CPUExecutionProvider"], "cpu"),
    )
    monkeypatch.setattr(embedding, "_resolve_intra_op_threads", lambda: 4)

    embedding.get_embedding_function("cpu", "embeddinggemma")

    assert captured["threads"] == 4


def test_get_embedding_function_batch_size_passed_to_embeddinggemma(monkeypatch):
    """#2330: the configured sub-batch size must reach EmbeddinggemmaONNX, not
    just its constructor's default, or an override is silently inert."""
    captured = {}

    class DummyGemma:
        def __init__(self, preferred_providers=None, intra_op_num_threads=0, batch_size=32):
            captured["batch_size"] = batch_size

    monkeypatch.setattr(embedding, "EmbeddinggemmaONNX", DummyGemma)
    monkeypatch.setattr(
        embedding,
        "_resolve_providers",
        lambda device, model=None: (["CPUExecutionProvider"], "cpu"),
    )
    monkeypatch.setattr(embedding, "_resolve_embeddinggemma_batch_size", lambda: 8)

    embedding.get_embedding_function("cpu", "embeddinggemma")

    assert captured["batch_size"] == 8


def test_resolve_embeddinggemma_batch_size_reads_config(monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDINGGEMMA_BATCH_SIZE", "6")
    assert embedding._resolve_embeddinggemma_batch_size() == 6


def test_resolve_embeddinggemma_batch_size_falls_back_on_config_error(monkeypatch):
    class ExplodingConfig:
        def __init__(self, *a, **kw):
            raise RuntimeError("config load failed")

    monkeypatch.setattr("mempalace.config.MempalaceConfig", ExplodingConfig)

    assert embedding._resolve_embeddinggemma_batch_size() == embedding._EMBEDDINGGEMMA_BATCH_SIZE


def test_minilm_ef_model_override_applies_thread_cap(monkeypatch):
    """The ``_MempalaceONNX.model`` override must construct the ORT session
    with the configured ``intra_op_num_threads`` (#1068). We stub
    ``InferenceSession`` to capture the ``SessionOptions`` it receives, so the
    test never downloads or loads the real model."""
    import onnxruntime as ort

    captured = {}

    def fake_session(model_path, providers=None, sess_options=None):
        captured["sess_options"] = sess_options
        captured["providers"] = providers
        return object()

    monkeypatch.setattr(ort, "InferenceSession", fake_session)

    ef_cls = embedding._build_ef_class()
    ef = ef_cls(preferred_providers=["CPUExecutionProvider"], intra_op_num_threads=2)
    _ = ef.model  # triggers the cached_property build

    assert captured["sess_options"] is not None
    assert captured["sess_options"].intra_op_num_threads == 2
    assert "CoreMLExecutionProvider" not in captured["providers"]


def test_minilm_ef_model_override_leaves_threads_at_default_when_uncapped(monkeypatch):
    """With no cap (0), the session keeps ORT's default intra-op pool (#1068)."""
    import onnxruntime as ort

    captured = {}

    def fake_session(model_path, providers=None, sess_options=None):
        captured["sess_options"] = sess_options
        return object()

    monkeypatch.setattr(ort, "InferenceSession", fake_session)

    ef_cls = embedding._build_ef_class()
    ef = ef_cls(preferred_providers=["CPUExecutionProvider"], intra_op_num_threads=0)
    session = ef.model

    assert session is not None
    # 0 = unset: ORT picks its own pool size.
    assert captured["sess_options"].intra_op_num_threads == 0


def _max_concurrent_forwards(monkeypatch, providers, n_threads):
    """Run ``_forward`` from ``n_threads`` threads and return peak overlap.

    The upstream ``_forward`` is replaced by a stub that only counts how many
    calls are inside it at once, so no model is downloaded or loaded.
    """
    import threading
    import time

    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    state = {"in_flight": 0, "max": 0}
    lock = threading.Lock()

    def counting_forward(self, documents, batch_size=32):
        with lock:
            state["in_flight"] += 1
            state["max"] = max(state["max"], state["in_flight"])
        time.sleep(0.05)
        with lock:
            state["in_flight"] -= 1
        return [[0.0]] * len(documents)

    monkeypatch.setattr(ONNXMiniLM_L6_V2, "_forward", counting_forward)
    ef = embedding._build_ef_class()(preferred_providers=providers)
    start = threading.Barrier(n_threads)

    def worker():
        start.wait(timeout=5)
        ef._forward(["doc"])

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    return state["max"]


def test_minilm_ef_serializes_runs_on_dml(monkeypatch):
    """ONNX Runtime does not support concurrent Run() on a DirectML session;
    overlapping calls fault with an access violation and kill the MCP HTTP
    server, whose request threads share one cached EF instance."""
    providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert _max_concurrent_forwards(monkeypatch, providers, 4) == 1


def test_minilm_ef_does_not_serialize_cpu_runs(monkeypatch):
    """The DirectML guard must leave concurrent-safe providers parallel."""
    assert _max_concurrent_forwards(monkeypatch, ["CPUExecutionProvider"], 4) > 1


@pytest.mark.parametrize("threads", [0, 2])
def test_minilm_ef_model_override_disables_cpu_mem_arena(monkeypatch, threads):
    """#2685: the CPU arena keeps the high-water mark of the largest batch a
    mine embeds, so a long-lived server never gives that memory back. The
    session must be built with the arena off, capped or not."""
    import onnxruntime as ort

    captured = {}

    def fake_session(model_path, providers=None, sess_options=None):
        captured["sess_options"] = sess_options
        return object()

    monkeypatch.setattr(ort, "InferenceSession", fake_session)

    ef_cls = embedding._build_ef_class()
    ef = ef_cls(preferred_providers=["CPUExecutionProvider"], intra_op_num_threads=threads)
    _ = ef.model

    assert captured["sess_options"].enable_cpu_mem_arena is False


def test_minilm_ef_model_override_falls_back_to_upstream_build(monkeypatch):
    """If our session build raises, embedding still works through the parent
    build via ``super().model`` (#1068 review)."""
    import onnxruntime as ort

    calls = []

    def fake_session(model_path, providers=None, sess_options=None):
        calls.append(sess_options)
        if len(calls) == 1:
            raise RuntimeError("upstream internals shifted")
        return object()

    monkeypatch.setattr(ort, "InferenceSession", fake_session)

    ef_cls = embedding._build_ef_class()
    ef = ef_cls(preferred_providers=["CPUExecutionProvider"], intra_op_num_threads=0)

    assert ef.model is not None
    assert len(calls) == 2


def test_describe_device_uses_resolved_effective_device(monkeypatch):
    monkeypatch.setattr(
        embedding,
        "_resolve_providers",
        lambda device, model=None: (["CUDAExecutionProvider", "CPUExecutionProvider"], "cuda"),
    )

    assert embedding.describe_device("auto") == "cuda"


def test_describe_device_reports_the_model_aware_resolution(monkeypatch):
    """The status header must show the device that will actually be used —
    which now depends on the model, since CoreML is off the table for
    embeddinggemma."""
    monkeypatch.setattr(
        "onnxruntime.get_available_providers",
        lambda: ["CoreMLExecutionProvider", "CPUExecutionProvider"],
    )

    assert embedding.describe_device("auto", "minilm") == "cpu"
    assert embedding.describe_device("auto", "embeddinggemma") == "cpu"


@pytest.mark.parametrize("device", ["auto", "coreml", "mps"])
@pytest.mark.parametrize("threads", [0, 2])
@pytest.mark.parametrize("has_coreml", [False, True], ids=["cpu-only", "coreml-available"])
def test_minilm_device_label_matches_the_built_session(monkeypatch, device, threads, has_coreml):
    """Exercise both Chroma's session builder and the thread-capped override."""
    import onnxruntime as ort

    builds = []

    def session(_path, *, providers, sess_options):
        builds.append(list(providers))
        return SimpleNamespace(get_providers=lambda: list(providers))

    monkeypatch.setattr(ort, "InferenceSession", session)
    available = (["CoreMLExecutionProvider"] if has_coreml else []) + ["CPUExecutionProvider"]
    monkeypatch.setattr(ort, "get_available_providers", lambda: available)
    monkeypatch.setattr(embedding, "_resolve_intra_op_threads", lambda: threads)
    ef = embedding.get_embedding_function(device, "minilm")

    assert embedding.describe_device(device, "minilm") == "cpu"
    assert builds == []  # A status check must not load or download a model.
    assert ef.model.get_providers() == ["CPUExecutionProvider"]
    assert builds == [["CPUExecutionProvider"]]
    assert embedding.describe_device(device, "minilm") == "cpu"


@pytest.mark.parametrize("threads", [0, 2])
def test_device_label_observes_a_loaded_session_cpu_fallback(monkeypatch, threads):
    """ORT can load a CPU-only session even when CUDA was requested."""
    import onnxruntime as ort

    monkeypatch.setattr(
        ort, "get_available_providers", lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    monkeypatch.setattr(
        ort,
        "InferenceSession",
        lambda *args, **kwargs: SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"]),
    )
    monkeypatch.setattr(embedding, "_resolve_intra_op_threads", lambda: threads)
    ef = embedding.get_embedding_function("cuda", "minilm")
    assert embedding.describe_device("cuda", "minilm") == "cuda"
    assert ef.model.get_providers() == ["CPUExecutionProvider"]
    assert embedding.describe_device("cuda", "minilm") == "cpu"


def test_describe_device_uses_the_configured_model_with_an_explicit_device(monkeypatch):
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "embeddinggemma")
    seen = []

    def resolve(device, model=None):
        seen.append((device, model))
        return ["CPUExecutionProvider"], "cpu"

    monkeypatch.setattr(embedding, "_resolve_providers", resolve)
    assert embedding.describe_device("auto") == "cpu"
    assert seen == [("auto", "embeddinggemma")]


# ---------------------------------------------------------------------------
# embedding -> backend handoff
#
# These live in this module on purpose: conftest's autouse
# ``_stable_embedding_function_for_tests`` replaces
# ``embedding_wrapper._embed_texts`` outright for every other test module, so a
# defect in the real function is invisible there. ``test_embedding`` is in
# ``_REAL_EMBEDDING_TEST_MODULES`` and runs unstubbed.
# ---------------------------------------------------------------------------


class _NumpyEmbeddingFunction:
    """Mimics the real EF contract: a list of float32 ``np.ndarray`` rows.

    Both shipped embedders (ChromaDB's ONNX MiniLM and EmbeddingGemma) return
    numpy arrays, not Python lists — that difference is the whole point here.
    """

    def __init__(self, dim: int = 8):
        self.dim = dim

    def __call__(self, input):
        import numpy as np

        return [np.full(self.dim, 0.1, dtype=np.float32) for _ in list(input or [])]


def test_embed_texts_returns_plain_python_floats(monkeypatch):
    """``list(ndarray)`` yields ``np.float32`` scalars, which ChromaDB rejects.

    Regression for the default (chroma) backend failing every write with
    "Expected embeddings to be a list of floats or ints, a list of lists, a
    numpy array, or a list of numpy arrays" once chroma began declaring
    ``requires_explicit_embeddings`` and routing through EmbeddingCollection.
    """
    from mempalace.backends import embedding_wrapper as ew

    monkeypatch.setattr(
        embedding, "get_embedding_function", lambda *_, **__: _NumpyEmbeddingFunction()
    )

    vectors = ew._embed_texts(["hello", "world"])

    assert len(vectors) == 2
    for row in vectors:
        assert isinstance(row, list)
        assert all(type(x) is float for x in row), f"got {type(row[0])}, not builtin float"


def test_embedding_collection_upsert_accepts_numpy_backed_vectors(tmp_path, monkeypatch):
    """End-to-end: a real Chroma collection must accept what the wrapper emits.

    Asserting on float types alone would not catch a future ChromaDB tightening
    its accepted shapes, so drive an actual upsert + read-back.
    """
    from mempalace.backends.base import PalaceRef
    from mempalace.backends.chroma import ChromaBackend
    from mempalace.backends.embedding_wrapper import EmbeddingCollection

    monkeypatch.setattr(
        embedding, "get_embedding_function", lambda *_, **__: _NumpyEmbeddingFunction()
    )

    backend = ChromaBackend()
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    try:
        inner = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        col = EmbeddingCollection(inner)

        col.upsert(documents=["verbatim drawer text"], ids=["drawer-1"], metadatas=[{"wing": "w"}])

        assert col.get(ids=["drawer-1"]).documents == ["verbatim drawer text"]
    finally:
        backend.close()


def test_embed_texts_handles_plain_sequence_embedders(monkeypatch):
    """The ``float(x)`` fallback must convert plain sequences, not just ndarrays.

    ``_embed_texts`` branches on ``hasattr(v, "tolist")``. The numpy side is
    covered above, but the fallback exists for embedders that hand back plain
    sequences (custom/BYO EFs, and rows that arrive as tuples), and nothing
    exercised it — so a regression there would surface only in the field, on a
    non-default embedder, as the same ChromaDB ``ValueError``.

    Yields ``Decimal`` rather than ``float`` so the assertion proves a real
    conversion happened rather than passing values through unchanged.
    """
    from decimal import Decimal

    from mempalace.backends import embedding_wrapper as ew

    class _PlainSequenceEmbeddingFunction:
        def __call__(self, input):
            return [(Decimal("0.5"), Decimal("0.25")) for _ in list(input or [])]

    monkeypatch.setattr(
        embedding, "get_embedding_function", lambda *_, **__: _PlainSequenceEmbeddingFunction()
    )

    vectors = ew._embed_texts(["a", "b"])

    assert vectors == [[0.5, 0.25], [0.5, 0.25]]
    for row in vectors:
        assert isinstance(row, list)
        assert all(type(x) is float for x in row), f"got {type(row[0])}, not builtin float"


def test_collection_add_embeds_before_the_inner_write(monkeypatch):
    """The request lock may drop during inference. That window has to close
    before the backend write, which holds the palace lock."""
    from mempalace.backends.embedding_wrapper import EmbeddingCollection
    from mempalace.embedding import set_embedding_section_hook

    events = []

    class _Hook:
        def __enter__(self):
            events.append("enter")
            return self

        def __exit__(self, exc_type, exc, tb):
            events.append("exit")
            return False

    set_embedding_section_hook(lambda: _Hook())
    try:
        monkeypatch.setattr(
            embedding,
            "get_embedding_function",
            lambda device=None, model=None: lambda input: [[0.5, 0.5]],
        )

        class _Inner:
            def add(self, *, documents, ids, metadatas=None, embeddings=None):
                events.append("write")
                assert embeddings == [[0.5, 0.5]]

        EmbeddingCollection(_Inner()).add(documents=["hello"], ids=["1"])
    finally:
        set_embedding_section_hook(None)

    assert events == ["enter", "exit", "write"]


def test_embed_texts_short_circuits_on_empty_input(monkeypatch):
    """Empty input must return ``[]`` without constructing an embedding function.

    Callers pass empty batches (a drawer set fully filtered by dedup), and
    loading the EF is the expensive part — on the ONNX default it spins up a
    native session. Guards the early return so it cannot be refactored away.
    """
    from mempalace.backends import embedding_wrapper as ew

    def _explode(*_, **__):
        raise AssertionError("get_embedding_function must not be called for an empty batch")

    monkeypatch.setattr(embedding, "get_embedding_function", _explode)

    assert ew._embed_texts([]) == []


# ---------------------------------------------------------------------------
# CUDA DLL preload: pip-installed CUDA/cuDNN wheels are off the Windows DLL
# search path (#2981; first proposed in #1989).
# ---------------------------------------------------------------------------

_CUDA = ["CUDAExecutionProvider", "CPUExecutionProvider"]


def _preload_ort(calls, preload=True):
    """A stand-in ``onnxruntime`` that records preloads and session builds."""

    def session(model, sess_options=None, providers=None):
        calls.append("session")
        return SimpleNamespace(get_providers=lambda: list(providers))

    # EmbeddingGemma builds its own SessionOptions (#3085); any attribute bag will do.
    ort = SimpleNamespace(InferenceSession=session, SessionOptions=SimpleNamespace)
    if preload:
        ort.preload_dlls = lambda: calls.append("preload")
    return ort


@pytest.fixture
def preload_armed(monkeypatch):
    monkeypatch.setattr(embedding, "_CUDA_PRELOAD_DONE", False)


def test_cuda_preload_runs_once_per_process(preload_armed):
    calls = []
    ort = _preload_ort(calls)
    embedding._preload_cuda_dlls(ort, _CUDA)
    embedding._preload_cuda_dlls(ort, ["CUDAExecutionProvider"])
    assert calls == ["preload"]


@pytest.mark.parametrize(
    "providers",
    [
        ["CPUExecutionProvider"],
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        None,
    ],
)
def test_cuda_preload_skips_other_providers(preload_armed, providers):
    calls = []
    embedding._preload_cuda_dlls(_preload_ort(calls), providers)
    assert calls == []
    # A later CUDA session in the same process still gets its preload.
    embedding._preload_cuda_dlls(_preload_ort(calls), _CUDA)
    assert calls == ["preload"]


def test_cuda_preload_tolerates_onnxruntime_without_preload_dlls(preload_armed):
    """onnxruntime < 1.21 has no preload_dlls; the session still builds."""
    calls = []
    session = embedding._new_embeddinggemma_session(
        _preload_ort(calls, preload=False), "model.onnx", None, 0, _CUDA
    )
    assert calls == ["session"]
    assert session.get_providers() == _CUDA


def test_cuda_preload_failure_warns_once_and_the_session_still_builds(preload_armed, caplog):
    calls = []
    ort = _preload_ort(calls)

    def boom():
        raise OSError("cudnn64_9.dll: the specified module could not be found")

    ort.preload_dlls = boom
    with caplog.at_level(logging.WARNING, logger=embedding.logger.name):
        embedding._new_embeddinggemma_session(ort, "model.onnx", None, 0, _CUDA)
        embedding._new_embeddinggemma_session(ort, "model.onnx", None, 0, _CUDA)
    assert calls == ["session", "session"]
    warnings = [r for r in caplog.records if "preload_dlls() failed" in r.getMessage()]
    assert len(warnings) == 1


def test_embeddinggemma_session_preloads_before_it_builds(preload_armed):
    calls = []
    embedding._new_embeddinggemma_session(_preload_ort(calls), "model.onnx", None, 0, _CUDA)
    assert calls == ["preload", "session"]


def test_minilm_session_preloads_before_it_builds(preload_armed, monkeypatch):
    import onnxruntime as ort

    calls = []
    monkeypatch.setattr(ort, "preload_dlls", lambda: calls.append("preload"), raising=False)
    monkeypatch.setattr(
        ort, "InferenceSession", lambda *a, **k: calls.append("session") or object()
    )

    ef = embedding._build_ef_class()(preferred_providers=_CUDA, intra_op_num_threads=0)
    _ = ef.model
    assert calls == ["preload", "session"]


def test_resolving_providers_does_not_preload(preload_armed, monkeypatch):
    """Status and device reporting resolve providers; they must stay cheap."""
    calls = []
    monkeypatch.setattr("onnxruntime.get_available_providers", lambda: list(_CUDA))
    monkeypatch.setattr("onnxruntime.preload_dlls", lambda: calls.append("preload"), raising=False)
    assert embedding._resolve_providers("auto")[1] == "cuda"
    assert embedding._resolve_providers("cuda")[1] == "cuda"
    assert calls == []


def _minilm_whose_download_raises(monkeypatch, exc):
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    def refuse(self):
        raise exc

    monkeypatch.setattr(ONNXMiniLM_L6_V2, "_download_model_if_not_exists", refuse)
    return embedding._build_ef_class()(preferred_providers=["CPUExecutionProvider"])


def test_minilm_offline_first_embed_names_the_model_and_its_cache_dir(monkeypatch):
    """#1048: the first embed on a machine with no network and no cached model
    used to end in a bare httpx traceback that named neither."""
    import httpx
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    cause = httpx.ConnectError("[Errno 61] Connection refused")
    ef = _minilm_whose_download_raises(monkeypatch, cause)

    with pytest.raises(embedding.EmbeddingModelDownloadError) as excinfo:
        ef(["first embed"])

    message = str(excinfo.value)
    assert "all-MiniLM-L6-v2" in message
    assert str(ONNXMiniLM_L6_V2.DOWNLOAD_PATH) in message
    assert ONNXMiniLM_L6_V2.MODEL_DOWNLOAD_URL in message
    assert "ConnectError: [Errno 61] Connection refused" in message
    assert excinfo.value.__cause__ is cause


def test_minilm_download_failure_that_is_not_the_network_keeps_its_error(monkeypatch):
    """A checksum mismatch is not fixed by checking the network, so it is not
    relabelled as a download-transport failure."""
    cause = ValueError("Downloaded file does not match expected SHA256 hash.")
    ef = _minilm_whose_download_raises(monkeypatch, cause)

    with pytest.raises(ValueError) as excinfo:
        ef(["first embed"])

    assert excinfo.value is cause


def test_minilm_download_wrap_is_skipped_when_chromadb_renames_its_hook(monkeypatch):
    """``_download_model_if_not_exists`` is a private chromadb method. If a
    release renames it, the wrapper must not be defined: building the EF still
    works and a failed first download surfaces as upstream raises it, instead
    of an override that shadows a dead name and whose ``super()`` call would
    raise ``AttributeError``."""
    import httpx
    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    cause = httpx.ConnectError("[Errno 61] Connection refused")

    def renamed_download(self):
        raise cause

    def upstream_call(self, input):  # noqa: A002 - ChromaDB EF protocol
        self._fetch_model_if_missing()
        raise AssertionError("the download was expected to fail")

    monkeypatch.delattr(ONNXMiniLM_L6_V2, "_download_model_if_not_exists")
    monkeypatch.setattr(
        ONNXMiniLM_L6_V2, "_fetch_model_if_missing", renamed_download, raising=False
    )
    monkeypatch.setattr(ONNXMiniLM_L6_V2, "__call__", upstream_call)

    ef_class = embedding._build_ef_class()
    assert not hasattr(ef_class, "_download_model_if_not_exists")

    ef = ef_class(preferred_providers=["CPUExecutionProvider"])
    with pytest.raises(httpx.ConnectError) as excinfo:
        ef(["first embed"])
    assert excinfo.value is cause
