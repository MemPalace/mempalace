"""Embedding function factory with hardware acceleration.

Returns a ChromaDB-compatible embedding function — either a local ONNX model
bound to a user-selected ONNX Runtime execution provider, or an
OpenAI-compatible HTTP ``/v1/embeddings`` endpoint.

Three embedding-model options are available, selected via
``MEMPALACE_EMBEDDING_MODEL`` or ``embedding_model`` in
``~/.mempalace/config.json``:

* ``minilm`` (default) — ``all-MiniLM-L6-v2``, 384-dim, English-only training.
  ChromaDB's default; what every existing palace was built with.
* ``embeddinggemma`` — ``onnx-community/embeddinggemma-300m-ONNX`` (q8), 384-dim
  via Matryoshka truncation, multilingual (100+ languages). Cross-lingual cos
  ~0.88 on parallel translations vs MiniLM's ~0.35. Recommended for any
  non-English use (``mempalace init --embedding-model embeddinggemma``). The ~300 MB ONNX
  model is lazy-downloaded from HuggingFace on first use. Switching models
  on an existing palace requires ``mempalace repair rebuild-index``
  (different vector space). Its ``session.run()`` sub-batch size (32 docs by
  default) is overridable via ``MEMPALACE_EMBEDDINGGEMMA_BATCH_SIZE``
  or ``embeddinggemma_batch_size`` in ``config.json`` for palaces whose
  drawers are long enough that the default sub-batch exceeds available
  memory.
* ``openai-compat`` — embeddings served by any OpenAI-compatible
  ``/v1/embeddings`` endpoint (LM Studio, llama.cpp, vLLM, Ollama's OpenAI
  shim, or a self-hosted server) instead of a local ONNX model. Useful for
  larger / multilingual embedders (e.g. Qwen3-Embedding) or GPU offload.
  Endpoint settings are read from ``config.json`` as ``embedding_api_url`` /
  ``embedding_api_model`` / ``embedding_api_key`` (each overridable via the
  matching ``MEMPALACE_EMBEDDING_API_*`` env var). Vectors are L2-normalized
  for the cosine collection; the dimension is whatever the server returns, so
  switching to/from this backend also requires ``mempalace repair
  rebuild-index``. Stays local when the endpoint is on your machine/LAN.

Supported devices (env ``MEMPALACE_EMBEDDING_DEVICE`` or ``embedding_device``
in ``~/.mempalace/config.json``):

* ``auto`` — prefer an available, model-compatible accelerator, then CPU
* ``cpu`` — force CPU (the historical default)
* ``cuda`` — NVIDIA GPU via ``onnxruntime-gpu`` (``pip install mempalace[gpu]``)
* ``coreml`` — Apple Core ML (macOS; see the model restrictions below)
* ``dml`` — DirectML (Windows / AMD / Intel GPUs)

``embeddinggemma2`` runs on PyTorch rather than ONNX Runtime and reads the same
setting: ``auto`` (CUDA ▸ MPS ▸ CPU), ``cuda``, ``mps`` or ``cpu``. The
ONNX-only ``coreml`` and ``dml`` read as ``auto`` there, and ``mps`` reads as
``auto`` for the ONNX models, each with a one-time warning.

Requesting an unavailable accelerator emits a warning and falls back to CPU
rather than hard-failing — mining must still work on a laptop without CUDA.
MiniLM's ChromaDB session builder removes CoreML because it is less optimized
than CPU, so both ``auto`` and an explicit ``coreml`` resolve to CPU for it.
The same applies to an accelerator that runs but computes the model wrongly:
``embeddinggemma`` on CoreML returns NaN or all-zero vectors without raising,
so ``auto`` never selects CoreML for it and an explicitly requested one is
rejected by a witness embedding at load time.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from ._once import first_time
from .version import __version__

logger = logging.getLogger(__name__)


def as_text_batch(input) -> list:  # noqa: A002 — mirrors the ChromaDB EF argument
    """Return an embedding function's ``input`` as a list of documents.

    A bare ``str`` is one document. Iterating it would embed each character
    as its own document and hand back one vector per character.
    """
    if input is None:
        return []
    if isinstance(input, str):
        return [input]
    return input if isinstance(input, list) else list(input)


# Optional per-thread hook around embedding inference. The HTTP transport
# installs a context manager that releases its request lock only for the
# model call, so embedding latency does not stall unrelated requests.
# CLI and stdio leave this unset. The hook belongs around the explicit
# embed that runs before a backend write lock — not inside the embedding
# function Chroma invokes while that lock is held.
_embedding_section_hook_local = threading.local()


def set_embedding_section_hook(hook) -> None:
    """Install or clear this thread's embedding-section context manager factory.

    ``hook`` is ``None`` or a zero-arg callable that returns a context manager.
    """
    _embedding_section_hook_local.hook = hook


@contextlib.contextmanager
def embedding_section():
    """Run the body under this thread's embedding-section hook, if any."""
    hook = getattr(_embedding_section_hook_local, "hook", None)
    if hook is None:
        yield
        return
    with hook():
        yield


@contextlib.contextmanager
def suspend_embedding_section_hook():
    """Keep the caller's request lease while publishing a compound write."""
    hook = getattr(_embedding_section_hook_local, "hook", None)
    set_embedding_section_hook(None)
    try:
        yield
    finally:
        set_embedding_section_hook(hook)


_PROVIDER_MAP = {
    "cpu": ["CPUExecutionProvider"],
    "cuda": ["CUDAExecutionProvider", "CPUExecutionProvider"],
    "coreml": ["CoreMLExecutionProvider", "CPUExecutionProvider"],
    "dml": ["DmlExecutionProvider", "CPUExecutionProvider"],
}

_DEVICE_EXTRA = {
    "cuda": "mempalace[gpu]",
    "coreml": "mempalace[coreml]",
    "dml": "mempalace[dml]",
}

_AUTO_ORDER = [
    ("CUDAExecutionProvider", "cuda"),
    ("CoreMLExecutionProvider", "coreml"),
    ("DmlExecutionProvider", "dml"),
]

# ChromaDB's MiniLM session builder removes CoreML on every load. Exclude it
# before caching or reporting the provider so a cold status check stays cheap
# and agrees with both the upstream and thread-capped session builders.
_UNSUPPORTED_MODEL_PROVIDERS = {
    "minilm": {"CoreMLExecutionProvider"},
}

# Providers that must never be picked *automatically* for a given model,
# keyed by model name.
#
# embeddinggemma × CoreML: CoreML claims only ~280 of the quantized graph's
# 1647 nodes, split across 100+ partitions, and the result is corrupt —
# last_hidden_state comes back all-NaN, so the pooled sentence_embedding is
# NaN or all-zero (which one depends on how that run partitioned) — with no
# error raised. Since embedding_device defaults to "auto" and CoreML sits
# ahead of CPU, every Apple Silicon user running this model would otherwise
# embed degenerate vectors silently; a `repair rebuild-index` would write them
# over the whole palace. CoreML is also ~2x slower here when it does run
# (7.9 vs 16.0 docs/s on an M4 Max), so nothing is lost by skipping it.
# An explicit embedding_device=coreml is still honoured — the witness probe in
# EmbeddinggemmaONNX._lazy_load catches it and falls back to CPU.
_AUTO_PROVIDER_DENYLIST = {
    "embeddinggemma": {"CoreMLExecutionProvider"},
}

# Providers whose InferenceSession must not take two ``run()`` calls at once.
# ONNX Runtime documents that DirectML does not support concurrent Run() on one
# session; when it gets them, it faults inside onnxruntime_pybind11_state with an
# access violation and the whole process dies. The MCP HTTP server embeds from
# several request threads through one cached EF instance, so on these providers
# every run on that session is serialized.
_SERIAL_RUN_PROVIDERS = frozenset({"DmlExecutionProvider"})


def _run_guard(providers, lock):
    """Return ``lock`` when ``providers`` need serialized runs, else a no-op."""
    if any(p in _SERIAL_RUN_PROVIDERS for p in providers or ()):
        return lock
    return contextlib.nullcontext()


# embedding_device values that name a PyTorch device for EmbeddingGemma 2
# (mempalace.embeddinggemma2.SUPPORTED_DEVICES) but no ONNX Runtime provider.
_TORCH_ONLY_DEVICES = frozenset({"mps"})

_EF_CACHE: dict = {}
# Check-then-construct on the cache must be atomic: without it, two threads
# resolving the same key each keep their own EF instance, and each instance
# later lazy-loads its own copy of the model.
_EF_CACHE_LOCK = threading.Lock()

# One-shot guard for _preload_cuda_dlls: the CUDA and cuDNN libraries only
# need loading once per process, before the first CUDA InferenceSession. The
# lock keeps two threads building sessions at once (a warmup thread and the
# first tool call) from both paying the preload.
_CUDA_PRELOAD_DONE = False
_CUDA_PRELOAD_LOCK = threading.Lock()


def _preload_cuda_dlls(ort, providers) -> None:
    """Call ``onnxruntime.preload_dlls()`` once, before the first CUDA session.

    ``mempalace[gpu]`` with ``onnxruntime-gpu[cuda,cudnn]`` installs the CUDA
    and cuDNN runtimes as ``nvidia-*`` wheels inside site-packages, which is
    not on the Windows DLL search path. ``CUDAExecutionProvider`` is still
    reported as available, so ``describe_device()`` says ``cuda``, but the
    session cannot load ``cublasLt64_*.dll`` / ``cudnn64_*.dll`` and ONNX
    Runtime falls back to CPU. ``preload_dlls()`` (onnxruntime >= 1.21) loads
    those wheels explicitly; it does nothing where nothing needs loading.

    Only a provider list that asks for CUDA pays it: CPU, DirectML and CoreML
    sessions never load the CUDA libraries. Called at session build time, not
    from ``_resolve_providers``, so a status check stays cheap. Never raises:
    a failed preload logs one warning and leaves today's CPU fallback.
    """
    global _CUDA_PRELOAD_DONE
    if _CUDA_PRELOAD_DONE or "CUDAExecutionProvider" not in (providers or ()):
        return
    with _CUDA_PRELOAD_LOCK:
        if _CUDA_PRELOAD_DONE:
            return
        _CUDA_PRELOAD_DONE = True
        preload = getattr(ort, "preload_dlls", None)
        if not callable(preload):  # onnxruntime < 1.21
            return
        try:
            preload()
        except Exception:
            logger.warning(
                "onnxruntime.preload_dlls() failed; the CUDA session may fall back to "
                "CPU if the CUDA/cuDNN libraries are not on the search path",
                exc_info=True,
            )


def _resolve_providers(device: str, model: Optional[str] = None) -> tuple[list, str]:
    """Return ``(provider_list, effective_device)`` for ``device``.

    Falls back to CPU (with a one-shot warning) when the requested
    accelerator is not compiled into the installed ``onnxruntime``.

    Providers removed by a model's session builder are excluded for every
    device setting. Providers known to produce wrong results are skipped
    under ``auto``; explicit requests for those are checked at model load.
    """
    device = (device or "auto").strip().lower()
    model = (model or "minilm").strip().lower()
    unsupported = _UNSUPPORTED_MODEL_PROVIDERS.get(model, frozenset())
    denied = unsupported | _AUTO_PROVIDER_DENYLIST.get(model, frozenset())

    try:
        import onnxruntime as ort

        available = set(ort.get_available_providers())
    except ImportError:
        return (["CPUExecutionProvider"], "cpu")

    if device in _TORCH_ONLY_DEVICES:
        # One embedding_device serves both runtimes; a value meant for
        # EmbeddingGemma 2's PyTorch path picks the best ONNX provider instead.
        if first_time("embedding", "onnx-torch-only-device", device):
            logger.warning(
                "embedding_device=%r is a PyTorch device used by embeddinggemma2 only; "
                "the ONNX model %r uses 'auto' instead.",
                device,
                model or "minilm",
            )
        device = "auto"

    if device == "auto":
        for provider, name in _AUTO_ORDER:
            if provider in available and provider not in denied:
                return ([provider, "CPUExecutionProvider"], name)
        return (["CPUExecutionProvider"], "cpu")

    requested = _PROVIDER_MAP.get(device)
    if requested is None:
        if first_time("embedding", "device", device):
            logger.warning("Unknown embedding_device %r -- falling back to cpu", device)
        return (["CPUExecutionProvider"], "cpu")

    preferred = requested[0]
    if preferred == "CPUExecutionProvider":
        return (requested, "cpu")

    if preferred in unsupported:
        if first_time("embedding", "unsupported-device", model, device):
            logger.warning(
                "CoreML is disabled by ChromaDB's MiniLM session builder — "
                "falling back to CPU for embedding_device=%r.",
                device,
            )
        return (["CPUExecutionProvider"], "cpu")

    if preferred not in available:
        if first_time("embedding", "device", device):
            extra = _DEVICE_EXTRA.get(device, "the matching mempalace extra for your device")
            logger.warning(
                "embedding_device=%r requested but %s is not installed — "
                "falling back to CPU. Install %s.",
                device,
                preferred,
                extra,
            )
        return (["CPUExecutionProvider"], "cpu")

    return (requested, device)


def _intra_op_session_options(intra_op_num_threads: int):
    """Build ORT ``SessionOptions`` capping the intra-op thread pool.

    Returns ``None`` when ``intra_op_num_threads <= 0`` so the caller leaves
    ORT at its default (≈ physical core count). ChromaDB's embedder ignores
    ``OMP_NUM_THREADS`` — ORT owns its own intra-op pool, settable only via
    ``SessionOptions`` at session construction — so a cap has to be threaded
    through here rather than via the environment.
    """
    if not intra_op_num_threads or intra_op_num_threads <= 0:
        return None
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.intra_op_num_threads = intra_op_num_threads
    return so


def _resolve_intra_op_threads() -> int:
    """Read the configured ORT intra-op thread cap (``0`` = uncapped)."""
    try:
        from .config import MempalaceConfig

        return MempalaceConfig().embedding_threads
    except Exception:
        logger.debug("embedding_threads resolution failed; leaving ORT default", exc_info=True)
        return 0


def _resolve_embeddinggemma_batch_size() -> int:
    """Read the configured EmbeddingGemma sub-batch size."""
    try:
        from .config import MempalaceConfig

        return MempalaceConfig().embeddinggemma_batch_size
    except Exception:
        logger.debug(
            "embeddinggemma_batch_size resolution failed; using the %d default",
            _EMBEDDINGGEMMA_BATCH_SIZE,
            exc_info=True,
        )
        return _EMBEDDINGGEMMA_BATCH_SIZE


def _prepare_tokenizer(tokenizer, *, max_length: int, padding: dict | None = None):
    """Apply truncation and padding to ``tokenizer`` and return what encodes.

    ``tokenizers`` 0.x configures a ``Tokenizer`` in place with
    ``enable_truncation`` / ``enable_padding`` and encodes with it directly.
    1.0 removed those methods and the encode methods from ``Tokenizer``:
    truncation and padding are properties, and ``Tokenizer.compile()`` builds
    the ``CompiledTokenizer`` that encodes. Both APIs share the same defaults
    (``Padding()`` matches a bare ``enable_padding()``; ``Truncation`` matches
    ``enable_truncation``), so the same arguments give the same token ids and
    attention masks either way, and stored vectors stay valid across the
    upgrade.

    ``padding`` holds keyword arguments accepted by both ``enable_padding``
    and ``tokenizers.Padding`` (``pad_id``, ``pad_token``, ``length``, ...).
    The returned object has ``encode``, ``encode_batch``, ``token_to_id`` and
    ``get_vocab_size`` under either version.
    """
    padding = padding or {}
    if hasattr(tokenizer, "enable_padding"):  # tokenizers 0.x
        tokenizer.enable_truncation(max_length=max_length)
        tokenizer.enable_padding(**padding)
        return tokenizer

    from tokenizers import Padding, Truncation

    tokenizer.truncation = Truncation(max_length=max_length)
    tokenizer.padding = Padding(**padding)
    return tokenizer.compile()


class EmbeddingModelDownloadError(RuntimeError):
    """The MiniLM model files could not be fetched on first use.

    MiniLM embeds on this machine, but chromadb downloads its ONNX files
    once, on the first embed, into ``~/.cache/chroma``. On a machine with no
    route to that host the fetch dies inside httpx, and the caller got a
    transport traceback that names neither the model nor the directory.
    Raised for transport failures only: a full disk or a checksum mismatch
    keeps its own error, since the network advice would be wrong for them.
    """

    def __init__(self, model_name: str, url: str, download_path, cause: BaseException):
        self.download_path = str(download_path)
        self.cause = cause
        super().__init__(
            f"Could not download the embedding model {model_name!r}: "
            f"{type(cause).__name__}: {cause}\n"
            "MemPalace embeds on this machine, but the model files are fetched once, "
            f"on first use, from {url} into {self.download_path}. Check the network "
            "or proxy settings and retry, or copy that directory from a machine that "
            "already has it."
        )


def _build_ef_class():
    """Subclass ``ONNXMiniLM_L6_V2`` with name ``"default"``.

    Why the rename: ChromaDB 1.5 persists the EF identity on the collection
    and rejects reads that pass a differently-named EF (``onnx_mini_lm_l6_v2``
    vs ``default``). The vectors and model are identical — only the
    ``name()`` tag differs — so spoofing the name lets one EF class serve
    palaces created with ``DefaultEmbeddingFunction`` *and* palaces we
    create ourselves, with the same GPU-capable ``preferred_providers``.
    """
    from functools import cached_property

    from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

    class _MempalaceONNX(ONNXMiniLM_L6_V2):
        def __init__(self, preferred_providers=None, intra_op_num_threads=0):
            super().__init__(preferred_providers=preferred_providers)
            self._intra_op_num_threads = intra_op_num_threads
            self._run_lock = threading.Lock()

        @staticmethod
        def name() -> str:
            return "default"

        def __call__(self, input):  # noqa: A002 — ChromaDB EF protocol; embed_query routes here
            return super().__call__(as_text_batch(input))

        if hasattr(ONNXMiniLM_L6_V2, "_download_model_if_not_exists"):
            # Private upstream hook: only wrap it while chromadb still has it.
            # If a release renames it, the override is left out and a failed
            # first download surfaces as upstream raises it, as before, rather
            # than shadowing a name upstream no longer calls (or calling a
            # super() method that no longer exists).

            def _download_model_if_not_exists(self):
                # Upstream's only network call, made on the first embed of a
                # machine that has no cached model.
                import httpx

                try:
                    super()._download_model_if_not_exists()
                except httpx.HTTPError as exc:
                    raise EmbeddingModelDownloadError(
                        self.MODEL_NAME, self.MODEL_DOWNLOAD_URL, self.DOWNLOAD_PATH, exc
                    ) from exc

        def _forward(self, documents, batch_size=32):
            # Every upstream embed path (__call__, embed_query) runs the
            # session here, so this is the one place to serialize it.
            with _run_guard(self._preferred_providers, self._run_lock):
                return super()._forward(documents, batch_size)

        @cached_property
        def tokenizer(self):
            # Upstream configures its tokenizer with enable_truncation /
            # enable_padding, which tokenizers 1.0 removed. Same file and the
            # same settings as upstream (256 tokens, padded to 256 with
            # [PAD]=0), applied through the version adapter so the vectors
            # stay identical. Upstream's _forward only calls encode() and
            # reads .ids / .attention_mask, which a CompiledTokenizer serves.
            tokenizer = self.Tokenizer.from_file(
                os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "tokenizer.json")
            )
            return _prepare_tokenizer(
                tokenizer,
                max_length=256,
                padding={"pad_id": 0, "pad_token": "[PAD]", "length": 256},
            )

        @cached_property
        def model(self):
            # Upstream builds the InferenceSession with ORT's defaults, which
            # cost a long-lived process twice. There is no intra-op thread cap,
            # so the pool defaults to the physical core count and a background
            # mine pins every core. And the CPU memory arena is on: it
            # grows to the largest batch a mine embeds and never shrinks, so a
            # server keeps that high-water mark after every mine.
            # Rebuild the session the same way upstream does (same
            # SessionOptions, same CoreML pruning, same model path) with the
            # arena off and our cap applied. If upstream's internals shift,
            # fall back to its build so embedding still works.
            cap = getattr(self, "_intra_op_num_threads", 0)
            try:
                ort = self.ort
                providers = self._preferred_providers or ort.get_available_providers()
                providers = [p for p in providers if p != "CoreMLExecutionProvider"]
                _preload_cuda_dlls(ort, providers)
                so = ort.SessionOptions()
                so.log_severity_level = 3
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                so.enable_cpu_mem_arena = False
                if cap and cap > 0:
                    so.intra_op_num_threads = cap
                return ort.InferenceSession(
                    os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "model.onnx"),
                    providers=providers,
                    sess_options=so,
                )
            except Exception:
                logger.warning(
                    "custom ORT session build failed; using ORT defaults",
                    exc_info=True,
                )
                return super().model

    return _MempalaceONNX


# Embeddinggemma-300m ONNX (q8) — 100+ languages, MRL-truncated to 384 dims so
# it drops into existing ChromaDB collections without a schema change. Lazy:
# the model (~300 MB) downloads on first call and is cached by huggingface_hub.
_EMBEDDINGGEMMA_REPO = "onnx-community/embeddinggemma-300m-ONNX"
_EMBEDDINGGEMMA_ONNX = "model_quantized.onnx"
# Pinned commit of _EMBEDDINGGEMMA_REPO (its ``main`` since 2025-09-04).
# The palace records only the model name, so the vectors it stores have to
# come from the same weights every time. An unpinned ``main`` would pick up
# whatever the repo publishes next. With a full commit hash, a cached file
# also loads without asking the Hub where ``main`` points. Unpinned, every
# cold load makes that request, and a proxy that refuses it (403) fails the
# load even though the model is cached.
_EMBEDDINGGEMMA_REVISION = "5090578d9565bb06545b4552f76e6bc2c93e4a66"
_EMBEDDINGGEMMA_PREFIX = "task: sentence similarity | query: "
_EMBEDDINGGEMMA_DIM = 384  # Matryoshka truncation — first 384 dims of the 768
_EMBEDDINGGEMMA_MAX_LEN = 2048
# Default docs per session.run. The ONNX graph has no internal batching,
# so one unchunked run over a repair-scale batch (5000 docs, repair.py/
# cli.py) allocates attention buffers that grow with batch size and
# superlinearly with padded length (score tensors are batch x heads x
# len^2 per layer), and the kernel OOM-kills the process. 32
# matches the internal batch size of chromadb's ONNXMiniLM_L6_V2, whose
# chunked _forward survives the same call sites. embeddinggemma's
# sentence_embedding output is attention-masked, so sub-batch padding
# does not change any row's vector. __call__ decides which documents share
# a sub-batch by size rather than by arrival order, because the run
# is priced on that padded length and not on the document count.
_EMBEDDINGGEMMA_BATCH_SIZE = 32
# Short document embedded once per model load to prove the execution provider
# actually computes (see _embeddinggemma_session_is_healthy).
_EMBEDDINGGEMMA_WITNESS = "mempalace embedding provider health check"

# huggingface_hub >= 1.32 stores cache blobs in content-sharded subdirectories
# (hub/blobs/<2 hex>/<sha>), so a snapshot's model file and its external-data
# sibling are symlinks into two different real directories. onnxruntime >= 1.30
# validates that a model's external data resolves inside the model's own
# directory and refuses the load otherwise. Both files are hardlinked —
# no copy, no second 300 MB — into a private directory placed beside the
# models--* trees, where HF's own cache tooling does not look, and the session
# is built from there.
_HF_BLOBS_DIRNAME = "blobs"
_EXTERNAL_DATA_DIRNAME = "mempalace-onnx-external-data"


def _hf_hub_root(real_blob_path: str) -> Optional[str]:
    """Return the HF hub directory holding a sharded cache blob, or None."""
    parts = real_blob_path.split(os.sep)
    for i in range(len(parts) - 1, 0, -1):
        if parts[i] == _HF_BLOBS_DIRNAME:
            return os.sep.join(parts[:i]) or os.sep
    return None


def _link_or_copy(src: str, dst: str) -> None:
    """Hardlink src onto dst, copying if this filesystem refuses the link."""
    tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.{os.urandom(6).hex()}.tmp"
    try:
        try:
            os.link(src, tmp)
        except OSError:
            shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _co_locate_external_data(model_path: str, data_path: str) -> str:
    """Return a loadable path for model_path with its external data alongside.

    Returns model_path untouched when the two files already share a real
    directory, or when the cache layout is not the sharded one this exists for:
    guessing at an unfamiliar layout risks loading the wrong bytes.
    """
    model_real = os.path.realpath(model_path)
    data_real = os.path.realpath(data_path)
    if os.path.dirname(model_real) == os.path.dirname(data_real):
        return model_path
    hub = _hf_hub_root(model_real) or _hf_hub_root(data_real)
    if hub is None:
        return model_path
    key = hashlib.sha1(f"{model_real}\n{data_real}".encode("utf-8")).hexdigest()[:16]
    target_dir = os.path.join(hub, _EXTERNAL_DATA_DIRNAME, key)
    target_model = os.path.join(target_dir, os.path.basename(model_path))
    try:
        os.makedirs(target_dir, exist_ok=True)
        # Named by the snapshot paths, not the blobs' own sha filenames: the
        # model's protobuf refers to its external data by this exact name.
        for src, name in (
            (model_real, os.path.basename(model_path)),
            (data_real, os.path.basename(data_path)),
        ):
            dst = os.path.join(target_dir, name)
            if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
                continue
            _link_or_copy(src, dst)
    except OSError as exc:
        logger.warning(
            "Could not co-locate EmbeddingGemma external data under %s (%s) — "
            "loading from the snapshot path instead, which onnxruntime >= 1.30 "
            "may reject: %s",
            target_dir,
            type(exc).__name__,
            exc,
        )
        return model_path
    return target_model


def _embeddinggemma_gather_patch(model_path: str):
    """The q8 graph with its token lookup ahead of the dequantize, or ``None``.

    As published, the graph dequantizes its whole 262,144 x 768 token table
    on every ``run()`` and only then gathers the rows it needs, so each run,
    even for a two-word query, builds a 768 MiB float32 copy that the CPU
    arena keeps; a long-running server grew with every concurrent search
    until it was OOM-killed. See :mod:`mempalace.onnx_graph`.
    ``None`` (load the file unchanged) when the graph has no such lookup or
    cannot be read.
    """
    if not os.path.isfile(model_path):
        return None
    try:
        from .onnx_graph import gather_before_dequantize

        return gather_before_dequantize(model_path)
    except Exception:
        logger.warning(
            "Could not rewrite the EmbeddingGemma token lookup; loading the model "
            "unchanged, which dequantizes the full token table on every run",
            exc_info=True,
        )
        return None


# ONNX Runtime honours ``session.model_external_initializers_file_folder_path``
# for a model loaded from memory from 1.21 on. Older releases (1.19.2 is the
# newest that installs on Python 3.9; 1.20.x ignores it too) drop the option
# and resolve the external data against the process working directory, so the
# patched model either fails to load or, when the working directory holds a
# file of the same name, silently runs with that file's weights.
_ORT_MIN_EXTERNAL_DATA_FOLDER = (1, 21)


def _ort_honours_external_data_folder(ort) -> bool:
    """Whether ``ort`` can load a patched model's external data from memory.

    An unparseable version counts as too old: the cost of skipping the
    rewrite is memory, the cost of loading it on a release that ignores the
    folder option can be the wrong weights.
    """
    match = re.match(r"(\d+)\.(\d+)", str(getattr(ort, "__version__", "")))
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= _ORT_MIN_EXTERNAL_DATA_FOLDER


def _new_embeddinggemma_session(ort, model_path, patch, intra_op_num_threads, providers):
    """Build an EmbeddingGemma session, from ``patch`` when there is one.

    A patched model loads from memory, pointed at its external data's real
    directory. If ONNX Runtime refuses it, the file at ``model_path`` loads
    unchanged instead, so the rewrite can cost memory but never the model.
    On an ONNX Runtime too old to point an in-memory model at its external
    data, a patch that has external data is not tried at all.
    """
    _preload_cuda_dlls(ort, providers)
    if (
        patch is not None
        and patch.external_data_dir is not None
        and not _ort_honours_external_data_folder(ort)
    ):
        logger.info(
            "onnxruntime %s cannot load the rewritten EmbeddingGemma graph's external "
            "data from memory (needs >= %d.%d); loading it unchanged, which "
            "dequantizes the full token table on every run",
            getattr(ort, "__version__", "?"),
            *_ORT_MIN_EXTERNAL_DATA_FOLDER,
        )
        patch = None

    def session_options():
        so = _intra_op_session_options(intra_op_num_threads) or ort.SessionOptions()
        # The CPU arena keeps the largest batch's high-water mark for the life of the server.
        so.enable_cpu_mem_arena = False
        return so

    if patch is not None:
        so = session_options()
        if patch.external_data_dir is not None:
            so.add_session_config_entry(
                "session.model_external_initializers_file_folder_path", patch.external_data_dir
            )
        try:
            return ort.InferenceSession(patch.model_bytes, sess_options=so, providers=providers)
        except Exception:
            logger.warning(
                "onnxruntime rejected the rewritten EmbeddingGemma graph; loading it "
                "unchanged, which dequantizes the full token table on every run",
                exc_info=True,
            )
    return ort.InferenceSession(model_path, sess_options=session_options(), providers=providers)


def _sanitize_embeddinggemma_input_ids(tokenizer, input_ids, np):
    """Replace tokenizer-only IDs that the text ONNX model cannot embed."""
    model_vocab_size = tokenizer.get_vocab_size(with_added_tokens=False)
    out_of_range = (input_ids < 0) | (input_ids >= model_vocab_size)

    if not np.any(out_of_range):
        return input_ids

    unknown_token_id = tokenizer.token_to_id("<unk>")
    if unknown_token_id is None or not 0 <= unknown_token_id < model_vocab_size:
        raise RuntimeError(
            "EmbeddingGemma tokenizer produced token IDs outside the ONNX "
            "text vocabulary, but no valid <unk> token is available"
        )

    invalid_ids = sorted({int(token_id) for token_id in input_ids[out_of_range]})
    if first_time(
        "embedding", "embeddinggemma-out-of-range-token-ids", model_vocab_size, tuple(invalid_ids)
    ):
        logger.warning(
            "EmbeddingGemma tokenizer produced token IDs outside the ONNX "
            "text vocabulary (size=%d): %s; remapping to <unk> (%d)",
            model_vocab_size,
            invalid_ids,
            unknown_token_id,
        )

    sanitized = input_ids.copy()
    sanitized[out_of_range] = unknown_token_id
    return sanitized


def _embeddinggemma_forward(session, tokenizer, output_idx, np, texts):
    """Run one sub-batch through the ONNX graph.

    Returns the MRL-truncated, *unnormalized* ``sentence_embedding`` rows.
    Shared by ``__call__`` and the provider witness probe so both exercise
    exactly the same path — a probe that ran a different graph would not
    prove anything about the vectors we hand back.
    """
    encs = tokenizer.encode_batch([_EMBEDDINGGEMMA_PREFIX + text for text in texts])
    input_ids = np.asarray([e.ids for e in encs], dtype=np.int64)
    input_ids = _sanitize_embeddinggemma_input_ids(tokenizer, input_ids, np)
    attention_mask = np.asarray([e.attention_mask for e in encs], dtype=np.int64)
    outputs = session.run(None, {"input_ids": input_ids, "attention_mask": attention_mask})
    return outputs[output_idx][:, :_EMBEDDINGGEMMA_DIM]


def _embeddinggemma_session_is_healthy(session, tokenizer, output_idx, np) -> bool:
    """Embed a witness string and check the vector is usable.

    An execution provider that only partially supports the graph can return
    NaN or all-zero rows without raising (CoreML does exactly this on Apple
    Silicon). Both are indistinguishable from a healthy vector once stored,
    so the provider is checked once, at load, before anything is embedded.
    """
    try:
        vectors = _embeddinggemma_forward(
            session, tokenizer, output_idx, np, [_EMBEDDINGGEMMA_WITNESS]
        )
        norm = float(np.linalg.norm(vectors))
    except Exception:
        logger.warning(
            "EmbeddingGemma witness embedding failed; treating the provider as unusable",
            exc_info=True,
        )
        return False
    # NaN/Inf fail the finite check; an all-zero vector fails the > 0 check.
    return bool(np.isfinite(norm)) and norm > 0.0


class EmbeddinggemmaONNX:
    """ChromaDB-compatible EF using embeddinggemma-300m ONNX (q8, MRL→384d).

    Cross-lingual cosine similarity on parallel-translated text averages 0.88
    across DE/FR/HI/IT/KO/RU vs 0.35 for ``all-MiniLM-L6-v2``. Output dim is
    truncated to 384 via Matryoshka Representation Learning so the model is a
    drop-in replacement for the MiniLM-shaped 384-dim collections ChromaDB
    creates by default — same vector width, no schema change.

    Switching an existing palace from minilm → embeddinggemma still requires
    re-embedding (different vector space) — collections persist the EF name
    and ChromaDB rejects mismatched reads. Run ``mempalace repair rebuild-index``.
    """

    @staticmethod
    def name() -> str:
        # ChromaDB persists this on the collection and refuses reads with a
        # mismatched EF — that's the signal that forces users to rebuild_index
        # when switching models. Keep it stable.
        return "embeddinggemma_300m"

    def __init__(
        self,
        preferred_providers=None,
        batch_size: int = _EMBEDDINGGEMMA_BATCH_SIZE,
        intra_op_num_threads: int = 0,
    ):
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        self._providers = (
            list(preferred_providers) if preferred_providers else ["CPUExecutionProvider"]
        )
        self._batch_size = batch_size
        self._intra_op_num_threads = intra_op_num_threads
        self._session = None
        self._tokenizer = None
        self._np = None
        self._output_idx = None
        # Instances are shared across threads via _EF_CACHE; serialize the
        # one-time model load so concurrent cold calls cannot build (and
        # transiently hold) two full model sessions.
        self._load_lock = threading.Lock()
        # Held around session.run on providers that cannot run concurrently
        # (see _SERIAL_RUN_PROVIDERS).
        self._run_lock = threading.Lock()

    def _lazy_load(self) -> None:
        if self._session is not None:
            return
        with self._load_lock:
            if self._session is not None:
                return
            try:
                import numpy as np
                import onnxruntime as ort
                from huggingface_hub import hf_hub_download
                from tokenizers import Tokenizer
            except ImportError as e:
                raise ImportError(
                    "EmbeddinggemmaONNX requires huggingface_hub, tokenizers, and "
                    "numpy — these ship with mempalace core, so this error usually "
                    "means one was uninstalled or pinned to an incompatible version. "
                    "Reinstall with: pip install --upgrade --force-reinstall mempalace"
                ) from e

            logger.info(
                "Downloading %s/%s (cached after first run)…",
                _EMBEDDINGGEMMA_REPO,
                _EMBEDDINGGEMMA_ONNX,
            )
            model_path = hf_hub_download(
                _EMBEDDINGGEMMA_REPO,
                subfolder="onnx",
                filename=_EMBEDDINGGEMMA_ONNX,
                revision=_EMBEDDINGGEMMA_REVISION,
            )
            data_path = hf_hub_download(
                _EMBEDDINGGEMMA_REPO,
                subfolder="onnx",
                filename=_EMBEDDINGGEMMA_ONNX + "_data",
                revision=_EMBEDDINGGEMMA_REVISION,
            )
            tok_path = hf_hub_download(
                _EMBEDDINGGEMMA_REPO, filename="tokenizer.json", revision=_EMBEDDINGGEMMA_REVISION
            )
            # Both downloads above are symlinks into the blob store; on a
            # sharded store they resolve apart and ORT rejects the model.
            model_path = _co_locate_external_data(model_path, data_path)

            patch = _embeddinggemma_gather_patch(model_path)
            session = _new_embeddinggemma_session(
                ort, model_path, patch, self._intra_op_num_threads, self._providers
            )
            out_names = [o.name for o in session.get_outputs()]
            # Model card: sentence_embedding is the pooled output (last_hidden_state
            # is the per-token output we don't want).
            output_idx = (
                out_names.index("sentence_embedding") if "sentence_embedding" in out_names else 1
            )

            tokenizer = _prepare_tokenizer(
                Tokenizer.from_file(tok_path), max_length=_EMBEDDINGGEMMA_MAX_LEN
            )

            # Accelerators can compute this graph wrongly rather than refuse
            # it, so an accelerated session has to prove itself before it
            # embeds anything. CPU-only sessions skip the probe: CPU is the
            # fallback, so a check there could only add a forward pass to
            # every cold start.
            if any(p != "CPUExecutionProvider" for p in self._providers):
                if not _embeddinggemma_session_is_healthy(session, tokenizer, output_idx, np):
                    logger.warning(
                        "Embedding provider %s returned a degenerate vector (NaN or "
                        "all-zero) for EmbeddingGemma — falling back to "
                        "CPUExecutionProvider. Set embedding_device to 'cpu' in "
                        "~/.mempalace/config.json to skip this check.",
                        self._providers[0],
                    )
                    session = _new_embeddinggemma_session(
                        ort,
                        model_path,
                        patch,
                        self._intra_op_num_threads,
                        ["CPUExecutionProvider"],
                    )
                    if not _embeddinggemma_session_is_healthy(session, tokenizer, output_idx, np):
                        # No provider left to fall back to. Raising loses this
                        # process's embeddings; continuing would write vectors
                        # that are unsearchable and indistinguishable from
                        # healthy ones once in the palace.
                        raise RuntimeError(
                            "EmbeddingGemma produced a degenerate vector on "
                            "CPUExecutionProvider — refusing to embed rather than store "
                            "unusable vectors. Reinstall onnxruntime, or switch "
                            "embedding_model in ~/.mempalace/config.json."
                        )
                    self._providers = ["CPUExecutionProvider"]

            self._output_idx = output_idx
            self._tokenizer = tokenizer
            self._np = np
            # Session is assigned last: the unlocked fast path above treats a
            # non-None session as "fully loaded", so every other attribute
            # must already be in place when it becomes visible.
            self._session = session

    def __call__(self, input: str | list[str] | None) -> list[list[float]]:  # noqa: A002 — ChromaDB EF protocol
        """Embed ``input``, returning one vector per document in input order.

        Documents are grouped by size before the sub-batch split. The
        tokenizer pads every row of a sub-batch to the longest sequence in
        it, and attention cost per layer is batch x heads x length^2, so one
        long document drags a whole sub-batch up to its own length. Without
        grouping the bill is set by arrival order: a verbatim transcript
        whose long tool results sit between one-line replies pays the long
        length for nearly every row.

        An input that fits a single sub-batch is left in arrival order: every
        row pads to the same width either way, so the keys would buy nothing
        on the one-document search path.

        Regrouping does not change what a row means. The model's
        ``sentence_embedding`` output is attention-masked, so padding never
        enters a row's values; what does move is float32 rounding, because a
        different padded width changes the reduction order inside the GEMMs.
        Measured against the same documents embedded in arrival order, that
        residual peaks at one float32 ULP (1.2e-07 absolute, cosine
        0.99999992).

        The key is UTF-8 byte length rather than character count: this model
        is multilingual, and bytes per token vary far less across scripts
        than characters per token do. The sort is stable, so equal-size
        documents keep arrival order and the split stays reproducible.
        """
        input = as_text_batch(input)
        if not input:
            # Zero docs: nothing to embed; skip the lazy model download.
            return []
        self._lazy_load()
        np = self._np
        # One sub-batch pads identically whatever the order, so the sort is
        # only worth its keys once the input splits into several.
        order: range | list[int] = range(len(input))
        if len(input) > self._batch_size:
            order = sorted(range(len(input)), key=lambda i: len(input[i].encode("utf-8")))
        # Row i is filled by the sub-batch that carries document i. ``order``
        # is a permutation of every index, so no placeholder survives; callers
        # (ChromaDB included) zip the result against their ids positionally.
        embeddings: list[list[float] | None] = [None] * len(input)
        # Tokenize and run per sub-batch, not over the whole input: the ONNX
        # runtime only ever holds batch_size rows of attention buffers at a
        # time.
        for start in range(0, len(order), self._batch_size):
            idxs = order[start : start + self._batch_size]
            with _run_guard(self._providers, self._run_lock):
                sent_emb = _embeddinggemma_forward(
                    self._session,
                    self._tokenizer,
                    self._output_idx,
                    np,
                    [input[i] for i in idxs],
                )
            # L2-normalize so cosine similarity == dot product (matches what the
            # MTEB methodology assumes; ChromaDB's distance is configured for it).
            norms = np.linalg.norm(sent_emb, axis=1, keepdims=True) + 1e-12
            rows = (sent_emb / norms).tolist()
            if len(rows) != len(idxs):
                # zip would truncate silently and leave a None in the result,
                # which only surfaces far downstream in the caller's array
                # conversion. Fail on the sub-batch that came back short.
                raise RuntimeError(
                    f"embeddinggemma returned {len(rows)} rows for a {len(idxs)}-document sub-batch"
                )
            for row_index, row in zip(idxs, rows):
                embeddings[row_index] = row
        return embeddings

    def embed_query(self, input: list[str]) -> list[list[float]]:  # noqa: A002 — ChromaDB EF protocol
        """Embed query documents (ChromaDB EF protocol)."""
        return self(input)

    def embed_documents(self, input: list[str]) -> list[list[float]]:  # noqa: A002
        """Embed a batch of documents (ChromaDB EF protocol)."""
        return self(input)


# ── OpenAI-compatible embedding API ──────────────────────────────────────
# Fetch embeddings from an OpenAI-compatible ``/v1/embeddings`` server
# (LM Studio, llama.cpp, vLLM, Ollama's OpenAI shim, or any compatible
# endpoint) instead of running a model locally. Selected by
# ``embedding_model == "openai-compat"``. Connection settings (URL, model,
# optional key) are resolved by :class:`~mempalace.config.MempalaceConfig`
# as the single source of truth — see ``embedding_api_url`` /
# ``embedding_api_model`` / ``embedding_api_key`` (each env-overridable).
_EF_API_BATCH = 64
_EF_API_TIMEOUT = 120


def _warn_if_external_embedding(url: str) -> None:
    """Warn once when an embedding URL would send document text off-machine."""
    from mempalace.llm_client import endpoint_is_local, redact_secrets

    if not url or endpoint_is_local(url) or not first_time("embedding", "external-endpoint"):
        return
    logger.warning(
        "Embedding endpoint %s is outside the local network. "
        "Document text sent there leaves this machine.",
        redact_secrets(url),
    )


class EmbeddingAPIError(RuntimeError):
    """Raised when the embedding API is unreachable or returns an invalid body.

    Module-specific subclass mirroring ``llm_client.LLMError`` so callers can
    distinguish embedding-endpoint failures; subclasses ``RuntimeError`` so
    existing ``except RuntimeError`` paths still catch it. Like ``LLMError``,
    its message is masked: the endpoint URL or its reply may carry a key.
    """

    def __init__(self, message: str):
        from mempalace.llm_client import redact_secrets

        super().__init__(redact_secrets(message))


def _validate_embedding_rows(
    rows,
    n: int,
    *,
    url: str,
    expected_dim: Optional[int] = None,
    require_usable: bool = False,
) -> list:
    """Validate an embeddings array and return L2-normalized vectors.

    Shared by the OpenAI-compatible and DashScope providers. Rows may arrive
    out of order but their ``index`` values must be exactly ``0..n-1`` so
    positional alignment with the request is provable. ``require_usable``
    additionally rejects NaN/Inf and zero-norm vectors; those would poison a
    cosine index while looking like a successful embedding.
    """
    import numpy as np

    if len(rows) != n:
        raise EmbeddingAPIError(
            f"Embedding API at {url} returned {len(rows)} embeddings for {n} inputs"
        )
    try:
        rows = sorted(rows, key=lambda d: d.get("index", -1))
        indices = [r.get("index") for r in rows]
    except AttributeError as e:
        raise EmbeddingAPIError(f"Embedding API at {url} returned non-object rows: {e}") from e
    if indices != list(range(n)):
        raise EmbeddingAPIError(
            f"Embedding API at {url} returned non-contiguous or duplicate "
            f"'index' values; cannot align embeddings with inputs"
        )
    try:
        arr = np.asarray([r["embedding"] for r in rows], dtype=np.float32)
    except (KeyError, TypeError, ValueError) as e:
        from mempalace.llm_client import ECHO_LIMIT

        raise EmbeddingAPIError(
            f"Embedding API at {url} returned malformed embeddings: {str(e)[:ECHO_LIMIT]}"
        ) from e
    if arr.ndim != 2:
        raise EmbeddingAPIError(
            f"Embedding API at {url} returned non-vector embeddings (shape {arr.shape})"
        )
    if expected_dim is not None and arr.shape[1] != expected_dim:
        raise EmbeddingAPIError(
            f"Embedding API at {url} returned embedding width {arr.shape[1]} "
            f"(expected dimension {expected_dim})"
        )
    if require_usable:
        if not bool(np.isfinite(arr).all()):
            raise EmbeddingAPIError(
                f"Embedding API at {url} returned NaN or infinite embedding values"
            )
        norms = np.linalg.norm(arr, axis=1)
        if not bool(np.isfinite(norms).all()) or bool(np.any(norms <= 0.0)):
            raise EmbeddingAPIError(
                f"Embedding API at {url} returned zero or invalid embedding vectors"
            )
    # L2-normalize so cosine == dot product (collection uses hnsw:space=cosine),
    # matching EmbeddinggemmaONNX above.
    norms = np.linalg.norm(arr, axis=1, keepdims=True) + 1e-12
    return (arr / norms).tolist()


class OpenAICompatEmbeddingFunction:
    """ChromaDB-compatible EF backed by an OpenAI-compatible ``/v1/embeddings``
    endpoint (LM Studio, llama.cpp, vLLM, Ollama's OpenAI shim, etc.).

    Selected via ``embedding_model == "openai-compat"``. Vectors are produced
    server-side and fetched over HTTP, which changes the vector space.
    ``name()`` encodes the model id, but this does **not** guard a model or
    endpoint change: chromadb 1.5.x persists this class as a legacy EF
    (``{"type": "legacy"}``, no name), so it never compares names on open,
    and the recorded palace identity is the bare ``openai-compat`` for every
    endpoint model. Switching ``embedding_api_model`` to another model with
    the same dimension is therefore accepted silently; run ``mempalace
    repair rebuild-index`` yourself after changing the model or endpoint.
    (Recording the endpoint model in the identity is follow-up item D.)
    stdlib ``urllib`` only, no new dependency.
    """

    def __init__(self, base_url: str, model: str, api_key: Optional[str] = None):
        self._url = self._resolve_url(base_url)
        self._model = model
        self._api_key = api_key
        _warn_if_external_embedding(base_url)

    @staticmethod
    def _resolve_url(base_url: str) -> str:
        """Accept a base host, a ``/v1`` base, or a full endpoint URL."""
        from mempalace.llm_client import resolve_openai_url

        return resolve_openai_url(base_url, "embeddings")

    def name(self) -> str:
        # Encode the model so switching it changes the persisted EF identity
        # and forces a rebuild_index (vectors from a different model/space are
        # not interchangeable). ChromaDB compares this on every read.
        return f"openai_compat_emb_{self._model}".replace("/", "_")

    def embed_query(self, input):  # noqa: A002 — ChromaDB EF protocol uses `input`
        # ChromaDB 1.5 dispatches query embedding through embed_query (add uses
        # __call__). Mirror the EmbeddingFunction protocol default: same path.
        return self(input)

    def __call__(self, input):  # noqa: A002 — ChromaDB EF protocol uses `input`
        from mempalace.llm_client import LLMError, post_json

        # Some hosted (Cloudflare-fronted) endpoints 403 the default
        # ``Python-urllib`` User-Agent — send our own.
        headers = {"User-Agent": f"mempalace/{__version__}"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        out: list = []
        texts = as_text_batch(input)
        for start in range(0, len(texts), _EF_API_BATCH):
            batch = texts[start : start + _EF_API_BATCH]
            # encoding_format=float is explicit so a server that defaults to
            # base64 doesn't hand back strings we'd mis-parse as vectors.
            payload = {"model": self._model, "input": batch, "encoding_format": "float"}
            try:
                data = post_json(self._url, payload, headers, timeout=_EF_API_TIMEOUT)
            except LLMError as e:
                raise EmbeddingAPIError(
                    f"Embedding API request to {self._url} failed: {e}. Check that the "
                    f"server is reachable and MEMPALACE_EMBEDDING_API_URL / embedding_api_url "
                    f"is correct."
                ) from e
            out.extend(self._vectors_from_response(data, len(batch)))
        return out

    def _vectors_from_response(self, data, n: int) -> list:
        """Validate one ``/v1/embeddings`` response and return L2-normed vectors.

        Guards every way a non-conformant server could corrupt the store
        silently: a missing/short ``data`` array, response ``index`` values
        that aren't the contiguous ``0..n-1`` batch positions (sorting then
        zipping positionally would otherwise misalign vectors with texts), and
        malformed / ragged / base64 embedding payloads. All failures raise
        :class:`EmbeddingAPIError` naming the endpoint rather than a cryptic
        numpy error — a silent wrong result would break the 100%-recall promise.
        """
        from mempalace.llm_client import ECHO_LIMIT

        if not isinstance(data, dict):
            raise EmbeddingAPIError(
                f"Embedding API at {self._url} returned a non-object response: "
                f"{str(data)[:ECHO_LIMIT]}"
            )
        rows = data.get("data")
        if not isinstance(rows, list):
            raise EmbeddingAPIError(
                f"Embedding API at {self._url} returned no 'data' array: "
                f"{str(data.get('error', data))[:ECHO_LIMIT]}"
            )
        # The endpoint may return rows out of order — sort by index, then
        # require the indices to be exactly 0..n-1 so positional alignment is
        # provably correct (a server using absolute or duplicate indices would
        # otherwise pass the count check yet map vectors to the wrong texts).
        return _validate_embedding_rows(rows, n, url=self._url)


# ── DashScope multimodal embedding API ───────────────────────────────────
# Native Alibaba Cloud Model Studio endpoint for multimodal embedding models
# such as ``tongyi-embedding-vision-plus``. Selected opt-in via
# ``embedding_model == "dashscope-multimodal"``. Endpoint/model/key reuse the
# ``embedding_api_*`` settings; dimension and TPM limit come from
# ``MempalaceConfig.dashscope_dimension`` / ``dashscope_tpm``.
_DASHSCOPE_MODEL_DIMENSIONS = {
    "tongyi-embedding-vision-plus": (frozenset({64, 128, 256, 512, 1024, 1152}), 1152),
    "tongyi-embedding-vision-plus-2026-03-06": (
        frozenset({64, 128, 256, 512, 1024, 1152}),
        1152,
    ),
    "tongyi-embedding-vision-flash": (frozenset({64, 128, 256, 512, 768}), 768),
    "tongyi-embedding-vision-flash-2026-03-06": (
        frozenset({64, 128, 256, 512, 768}),
        768,
    ),
}
_DASHSCOPE_BATCH_SIZE = 10
_DASHSCOPE_WINDOW_SECONDS = 60.0
_DASHSCOPE_MAX_RETRIES = 5
_DASHSCOPE_RETRY_BASE_DELAY = 2.0
_DASHSCOPE_RETRY_MAX_DELAY = 30.0
_DASHSCOPE_IMAGE_TOKEN_ESTIMATE = 1024
_DASHSCOPE_MAX_IMAGE_BYTES = 3 * 1024 * 1024
_DASHSCOPE_ENDPOINT_PATH = "/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
_DASHSCOPE_IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


def _normalize_dashscope_model(model: str) -> str:
    return str(model).strip().lower()


def _dashscope_dimension_rules(model: str) -> tuple[frozenset[int], int]:
    """Return ``(valid_dimensions, default_dimension)`` for ``model``."""
    normalized = _normalize_dashscope_model(model)
    rules = _DASHSCOPE_MODEL_DIMENSIONS.get(normalized)
    if rules is None:
        supported = ", ".join(sorted(_DASHSCOPE_MODEL_DIMENSIONS))
        raise ValueError(
            f"unsupported DashScope multimodal model {normalized!r}; supported models: {supported}"
        )
    return rules


def _resolve_dashscope_dimension(model: str, configured: Optional[int] = None) -> int:
    """Resolve configured dimension for ``model`` or return its default."""
    normalized = _normalize_dashscope_model(model)
    allowed, default = _dashscope_dimension_rules(normalized)
    value = default if configured is None else configured
    if value not in allowed:
        valid = ", ".join(str(item) for item in sorted(allowed))
        raise ValueError(
            f"dashscope_dimension {value!r} is not supported by {normalized!r}; "
            f"valid dimensions: {valid}"
        )
    return value


def _estimate_dashscope_text_tokens(text: str) -> int:
    """Estimate tokens conservatively: ASCII ~4 chars/token, non-ASCII 1 each."""
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, (ascii_chars + 3) // 4 + non_ascii)


def _configured_dashscope_model_and_dimension(cfg) -> tuple[str, int]:
    """Resolve the configured DashScope model id and its dimension."""
    api_model = cfg.embedding_api_model
    if not api_model:
        raise ValueError(
            "embedding_model='dashscope-multimodal' requires a model — set "
            "embedding_api_model in ~/.mempalace/config.json or the "
            "MEMPALACE_EMBEDDING_API_MODEL env var (e.g. tongyi-embedding-vision-plus)"
        )
    normalized = _normalize_dashscope_model(api_model)
    dimension = _resolve_dashscope_dimension(normalized, cfg.dashscope_dimension)
    return normalized, dimension


def _configured_dashscope_identity(cfg=None) -> tuple[str, int]:
    """Return ``(identity, dimension)`` from config without building or probing."""
    if cfg is None:
        from .config import MempalaceConfig

        cfg = MempalaceConfig()
    api_model, dimension = _configured_dashscope_model_and_dimension(cfg)
    return f"dashscope-multimodal:{api_model}:{dimension}", dimension


class DashScopeMultiModalEmbeddingFunction:
    """ChromaDB-compatible EF for DashScope's native multimodal endpoint.

    Text requests are sent as ``input.contents = [{"text": ...}, ...]`` with
    the requested dimension in ``parameters.dimension``. Local image media is
    sent as a Base64 Data URI (JPEG and PNG up to 3 MB); the model does not
    accept local video or audio, so those are rejected before any request.
    Requests are capped at 10 items and paced by a thread-safe 60-second
    sliding token window. Only HTTP 429 and 5xx responses are retried, with a
    bounded exponential backoff.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: Optional[str] = None,
        dimension: Optional[int] = None,
        tpm: Optional[int] = None,
    ):
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty URL")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty model id")
        self._api_model = _normalize_dashscope_model(model)
        self.dimension = _resolve_dashscope_dimension(self._api_model, dimension)
        self.modalities = "text+vision"
        if tpm is None:
            from .config import DEFAULT_DASHSCOPE_TPM

            self._tpm = DEFAULT_DASHSCOPE_TPM
        else:
            if isinstance(tpm, bool) or not isinstance(tpm, int) or tpm <= 0:
                raise ValueError("tpm must be a positive integer")
            self._tpm = tpm
        self._url = self._resolve_url(base_url)
        self._api_key = api_key
        self._window: list[list[float]] = []
        self._rate_lock = threading.Lock()
        _warn_if_external_embedding(base_url)

    @staticmethod
    def _resolve_url(base_url: str) -> str:
        """Accept a bare host, an ``/api/v1`` base, or the full endpoint URL."""
        url = base_url.strip().rstrip("/")
        if url.endswith(_DASHSCOPE_ENDPOINT_PATH):
            return url
        if url.endswith("/api/v1"):
            return url + _DASHSCOPE_ENDPOINT_PATH[len("/api/v1") :]
        return url + _DASHSCOPE_ENDPOINT_PATH

    def name(self) -> str:
        return f"dashscope_multimodal_emb_{self._api_model}_{self.dimension}".replace("/", "_")

    @property
    def identity(self) -> str:
        """Stable identity recording the endpoint model and vector width."""
        return f"dashscope-multimodal:{self._api_model}:{self.dimension}"

    def _headers(self) -> dict:
        headers = {"User-Agent": f"mempalace/{__version__}"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def embed_query(self, input):  # noqa: A002 — ChromaDB EF protocol uses `input`
        return self(input)

    def __call__(self, input):  # noqa: A002 — ChromaDB EF protocol uses `input`
        texts = as_text_batch(input)
        if not texts:
            return []
        batches: list[tuple[list[dict], int]] = []
        current: list[dict] = []
        current_tokens = 0
        for text in texts:
            tokens = _estimate_dashscope_text_tokens(text)
            if tokens > self._tpm:
                raise EmbeddingAPIError(
                    f"DashScope embedding input needs an estimated {tokens} tokens, "
                    f"above the configured TPM limit {self._tpm}"
                )
            if current and (
                len(current) >= _DASHSCOPE_BATCH_SIZE or current_tokens + tokens > self._tpm
            ):
                batches.append((current, current_tokens))
                current = []
                current_tokens = 0
            current.append({"text": text})
            current_tokens += tokens
        if current:
            batches.append((current, current_tokens))

        out: list = []
        for contents, estimated_tokens in batches:
            out.extend(self._request_contents(contents, estimated_tokens))
        return out

    @staticmethod
    def _is_retryable(exc) -> bool:
        status = getattr(exc, "status", None)
        if isinstance(status, bool) or not isinstance(status, int):
            return False
        return status == 429 or 500 <= status < 600

    @staticmethod
    def _usage_input_tokens(data) -> Optional[int]:
        if not isinstance(data, dict):
            return None
        usage = data.get("usage")
        if not isinstance(usage, dict):
            return None
        value = usage.get("input_tokens")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def _prune_window(self, now: float) -> None:
        self._window = [
            entry for entry in self._window if now - entry[0] < _DASHSCOPE_WINDOW_SECONDS
        ]

    def _reserve_tokens(self, tokens: int) -> list[float]:
        if tokens > self._tpm:
            raise EmbeddingAPIError(
                f"DashScope embedding request needs an estimated {tokens} tokens, "
                f"above the configured TPM limit {self._tpm}"
            )
        while True:
            with self._rate_lock:
                now = time.monotonic()
                self._prune_window(now)
                used = sum(entry[1] for entry in self._window)
                if used + tokens <= self._tpm:
                    entry = [now, float(tokens)]
                    self._window.append(entry)
                    return entry
                oldest = self._window[0][0]
                wait = oldest + _DASHSCOPE_WINDOW_SECONDS - now
            if wait > 0:
                time.sleep(wait)

    def _update_reservation(self, entry: list[float], tokens: int) -> None:
        with self._rate_lock:
            entry[1] = float(tokens)

    def _release_reservation(self, entry: list[float]) -> None:
        with self._rate_lock:
            self._window = [item for item in self._window if item is not entry]

    def _request_contents(self, contents: list[dict], estimated_tokens: int) -> list:
        from mempalace.llm_client import LLMError, post_json

        payload = {
            "model": self._api_model,
            "input": {"contents": contents},
            "parameters": {"dimension": self.dimension},
        }
        headers = self._headers()
        attempt = 0
        while True:
            reservation = self._reserve_tokens(estimated_tokens)
            try:
                data = post_json(self._url, payload, headers, timeout=_EF_API_TIMEOUT)
            except LLMError as e:
                self._release_reservation(reservation)
                if self._is_retryable(e) and attempt < _DASHSCOPE_MAX_RETRIES:
                    delay = min(
                        _DASHSCOPE_RETRY_BASE_DELAY * (2**attempt),
                        _DASHSCOPE_RETRY_MAX_DELAY,
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise EmbeddingAPIError(
                    f"Embedding API request to {self._url} failed: {e}. Check that the "
                    "endpoint is reachable and embedding_api_url / embedding_api_model / "
                    "embedding_api_key are correct."
                ) from e
            except Exception as e:
                self._release_reservation(reservation)
                raise EmbeddingAPIError(
                    f"Embedding API request to {self._url} failed: {type(e).__name__}: {e}"
                ) from e
            actual = self._usage_input_tokens(data)
            self._update_reservation(reservation, estimated_tokens if actual is None else actual)
            return self._vectors_from_response(data, len(contents))

    def _vectors_from_response(self, data, n: int) -> list:
        from mempalace.llm_client import ECHO_LIMIT

        if not isinstance(data, dict):
            raise EmbeddingAPIError(
                f"Embedding API at {self._url} returned a non-object response: "
                f"{str(data)[:ECHO_LIMIT]}"
            )
        output = data.get("output")
        if not isinstance(output, dict):
            detail = data.get("error", data.get("message", data))
            raise EmbeddingAPIError(
                f"Embedding API at {self._url} returned no 'output' object: "
                f"{str(detail)[:ECHO_LIMIT]}"
            )
        rows = output.get("embeddings")
        if not isinstance(rows, list):
            raise EmbeddingAPIError(
                f"Embedding API at {self._url} returned no 'output.embeddings' array: "
                f"{str(output.get('error', output))[:ECHO_LIMIT]}"
            )
        return _validate_embedding_rows(
            rows,
            n,
            url=self._url,
            expected_dim=self.dimension,
            require_usable=True,
        )

    @staticmethod
    def _image_data_uri(value) -> str:
        if not isinstance(value, (str, os.PathLike)):
            raise TypeError("image input must be a local filesystem path")
        raw = os.fspath(value)
        if raw.lower().startswith(("http://", "https://")):
            raise ValueError("remote image URLs are not accepted; provide a local file path")
        path = Path(raw).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"image file does not exist: {path}")
        media_type = _DASHSCOPE_IMAGE_MEDIA_TYPES.get(path.suffix.lower())
        if media_type is None:
            raise ValueError(
                f"unsupported image format {path.suffix or '(none)'}; DashScope "
                "multimodal embeddings accept JPEG and PNG images"
            )
        size = path.stat().st_size
        if size <= 0:
            raise ValueError(f"image file is empty: {path}")
        if size > _DASHSCOPE_MAX_IMAGE_BYTES:
            raise ValueError(
                f"image file {path} is {size} bytes, exceeding the 3 MB "
                f"({_DASHSCOPE_MAX_IMAGE_BYTES}-byte) DashScope limit"
            )
        encoded = base64.b64encode(path.read_bytes()).decode("utf-8")
        return f"data:{media_type};base64,{encoded}"

    def embed_media(self, input, media_type: str) -> list[float]:  # noqa: A002
        """Embed one local image file; local video and audio are rejected."""
        media_type = str(media_type).strip().lower()
        if media_type not in {"image", "audio", "video"}:
            raise ValueError("media_type must be one of: image, audio, video")
        if media_type == "audio":
            raise ValueError("DashScope multimodal embeddings do not support audio input")
        if media_type == "video":
            raise ValueError(
                "DashScope multimodal embeddings support video only via a public URL; "
                "local video files are not supported"
            )
        data_uri = self._image_data_uri(input)
        return self._request_contents([{"image": data_uri}], _DASHSCOPE_IMAGE_TOKEN_ESTIMATE)[0]


_KNOWN_EMBEDDING_MODELS = frozenset(
    {"minilm", "embeddinggemma", "embeddinggemma2", "openai-compat", "dashscope-multimodal"}
)
# Families whose near misses refuse instead of falling back to MiniLM: each
# entry is (prefix, suggested names). A name is a near miss of a family when it
# starts with the prefix or is within _NEAR_MISS_DISTANCE edits of a suggested
# name. Someone who typed one of these meant that model (or remote embeddings),
# and MiniLM vectors filed in its place take a full re-embed to replace.
_GUARDED_MODEL_FAMILIES = (
    ("embeddinggemma", ("embeddinggemma", "embeddinggemma2")),
    ("openai", ("openai-compat",)),
    ("dashscope", ("dashscope-multimodal",)),
)
_NEAR_MISS_DISTANCE = 2


# ``error`` of the MCP / search result for an UnknownEmbeddingModelError.
UNKNOWN_EMBEDDING_MODEL_ERROR = "Unknown embedding_model"


class UnknownEmbeddingModelError(ValueError):
    """``embedding_model`` looks like a misspelled supported model name.

    Raised instead of the MiniLM fallback for near misses of EmbeddingGemma
    or ``openai-compat``: filing MiniLM vectors under a palace the user meant
    to embed with another model can only be undone by re-embedding everything
    (``mempalace repair rebuild-index``). The Chroma backend re-raises it
    rather than opening with chromadb's default.
    """


EMBEDDING_FUNCTION_UNAVAILABLE_ERROR = "Embedding function unavailable"


class EmbeddingFunctionUnavailableError(RuntimeError):
    """The configured embedding function could not be built.

    MemPalace refuses the call instead of letting chromadb embed with its
    own default function: that writes vectors from a model the palace's
    recorded identity does not name, and nothing downstream notices (the
    stored and configured names still agree). Raised for writes and
    searches; reads that never embed keep working (see
    :class:`UnavailableEmbeddingFunction`).
    """

    def __init__(self, model: str, cause: BaseException):
        self.model = model
        self.cause = cause
        super().__init__(
            f"Could not build the embedding function for embedding_model {model!r}: "
            f"{type(cause).__name__}: {cause}\n"
            "MemPalace does not fall back to chromadb's default embedding function, "
            "which would embed with a different model than the palace records. "
            "Fix the embedding settings (or the missing dependency) and retry."
        )


def embedding_function_unavailable(cause: BaseException) -> EmbeddingFunctionUnavailableError:
    """Wrap a failure to build the configured embedding function."""
    try:
        from .config import MempalaceConfig

        model = MempalaceConfig().embedding_model
    except Exception:
        model = "<unreadable config>"
    return EmbeddingFunctionUnavailableError(model, cause)


def configured_embedding_function():
    """:func:`get_embedding_function` for the configured model, refusing on a build failure.

    A misspelled model keeps raising :class:`UnknownEmbeddingModelError`, and
    an EmbeddingGemma 2 failure keeps its own error (it already names the
    missing extra or device); any other failure to build raises
    :class:`EmbeddingFunctionUnavailableError`. Nothing calls chromadb's
    default function instead.
    """
    try:
        return get_embedding_function()
    except UnknownEmbeddingModelError:
        raise
    except Exception as exc:
        from .config import MempalaceConfig

        try:
            gemma2 = MempalaceConfig().embedding_model == "embeddinggemma2"
        except Exception:
            gemma2 = False
        if gemma2:
            raise
        raise embedding_function_unavailable(exc) from exc


class UnavailableEmbeddingFunction:
    """Stand-in Chroma EF for a read-only open when the configured one failed to build.

    Opening a collection to count, list or fetch rows never embeds, so those
    reads keep working; any embed (a query, or a write that passes text)
    raises the :class:`EmbeddingFunctionUnavailableError` instead of
    reaching chromadb's default function. ``name()`` is ``"default"`` so
    chromadb's EF-name check on open never trips on it; it is never passed
    to a create, so chromadb never persists it.
    """

    def __init__(self, error: EmbeddingFunctionUnavailableError):
        self.error = error

    @staticmethod
    def name() -> str:
        return "default"

    def is_legacy(self) -> bool:
        return True

    def get_config(self) -> dict:
        return {}

    def default_space(self) -> str:
        return "cosine"

    def supported_spaces(self) -> list:
        return ["cosine", "l2", "ip"]

    def __call__(self, input):  # noqa: A002 — ChromaDB EF protocol
        raise self.error

    def embed_query(self, input):  # noqa: A002
        raise self.error

    def embed_documents(self, input):  # noqa: A002
        raise self.error


# Model errors: the configured model cannot be used with this palace (a
# misspelled name, a palace built with another model, an embedding function
# that cannot be built, an openai-compat endpoint that cannot be reached or
# answers with something other than embeddings) or a write cannot record the
# palace's identity. Nothing is embedded or written until the config, the
# endpoint or the palace is fixed, so tool results built from one carry
# ``error_class`` (the class name below) and MCP sets ``isError``.
MODEL_ERROR_CLASS_NAMES = frozenset(
    {
        "UnknownEmbeddingModelError",
        "EmbeddingFunctionUnavailableError",
        "EmbeddingAPIError",
        "EmbedderIdentityMismatchError",
        "EmbedderIdentityRecordError",
        "DimensionMismatchError",
        "EmbeddingFunctionMismatchError",
    }
)
# ``error`` of the MCP / search result for an EmbeddingAPIError.
EMBEDDING_API_UNAVAILABLE_ERROR = "Embedding API unavailable"
_MODEL_REFUSAL_HINT = (
    "Set embedding_model back to the model the palace was built with, "
    "or re-embed the palace as the details describe."
)
_UNKNOWN_MODEL_HINT = "Fix embedding_model in config.json or MEMPALACE_EMBEDDING_MODEL."
_IDENTITY_NOT_RECORDED_HINT = "Check that the palace directory is writable, then retry."
_UNAVAILABLE_EF_HINT = (
    "Fix the embedding settings in config.json (for openai-compat: embedding_api_url "
    "and embedding_api_model) or install the missing dependency, then retry."
)
_EMBEDDING_API_HINT = (
    "Check that the embedding server at embedding_api_url is running and reachable, "
    "and that embedding_api_model (and embedding_api_key, if it needs one) are right, "
    "then retry."
)


def _model_error_class(exc: BaseException) -> Optional[type]:
    """The model-error class ``exc`` is an instance of, or None."""
    from .backends.base import (
        DimensionMismatchError,
        EmbedderIdentityMismatchError,
        EmbedderIdentityRecordError,
        EmbeddingFunctionMismatchError,
    )

    for cls in (
        UnknownEmbeddingModelError,
        EmbeddingFunctionUnavailableError,
        EmbeddingAPIError,
        EmbedderIdentityRecordError,
        EmbedderIdentityMismatchError,
        DimensionMismatchError,
        EmbeddingFunctionMismatchError,
    ):
        if isinstance(exc, cls):
            return cls
    return None


def log_model_refusal(log, kind: str, exc: BaseException, palace_path=None) -> None:
    """Log a refused call: the full message once per palace and message, then one short line.

    A long-lived MCP server refuses every call until the config or the palace
    is fixed; repeating the multi-line explanation on each call buries
    everything else on stderr.
    """
    message = str(exc)
    if first_time("embedding", "refusal", str(palace_path or ""), kind, message):
        log.error("%s: %s", kind, message)
    else:
        log.error(
            "%s at %s (refused again; the details were logged above)",
            kind,
            palace_path or "the palace",
        )


def model_error_result(exc: BaseException, *, palace_path=None, log=None) -> Optional[dict]:
    """The tool/search result for a model error, or None for any other exception.

    Matched by exception class. ``error`` is the human-readable kind,
    ``error_class`` the model-error class name (``MODEL_ERROR_CLASS_NAMES``)
    that MCP checks to set ``isError``, ``details`` the full message with the
    fix. ``log``, when given, gets one rate-limited line (no traceback).
    """
    from .backends.base import model_mismatch_error_kind

    cls = _model_error_class(exc)
    if cls is None:
        return None
    if cls is UnknownEmbeddingModelError:
        kind, hint = UNKNOWN_EMBEDDING_MODEL_ERROR, _UNKNOWN_MODEL_HINT
    elif cls is EmbeddingFunctionUnavailableError:
        kind, hint = EMBEDDING_FUNCTION_UNAVAILABLE_ERROR, _UNAVAILABLE_EF_HINT
    elif cls is EmbeddingAPIError:
        kind, hint = EMBEDDING_API_UNAVAILABLE_ERROR, _EMBEDDING_API_HINT
    elif cls.__name__ == "EmbedderIdentityRecordError":
        kind, hint = model_mismatch_error_kind(exc), _IDENTITY_NOT_RECORDED_HINT
    else:
        kind, hint = model_mismatch_error_kind(exc), _MODEL_REFUSAL_HINT
    if log is not None:
        log_model_refusal(log, kind, exc, palace_path)
    return {"error": kind, "error_class": cls.__name__, "details": str(exc), "hint": hint}


def _edit_distance(a: str, b: str) -> int:
    """Levenshtein distance between ``a`` and ``b`` (insert, delete, substitute)."""
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _near_miss_suggestions(name: str) -> tuple:
    """Supported names ``name`` (normalized, not a known model) is a typo of, or ``()``."""
    for prefix, suggestions in _GUARDED_MODEL_FAMILIES:
        if name.startswith(prefix) or any(
            _edit_distance(name, suggestion) <= _NEAR_MISS_DISTANCE for suggestion in suggestions
        ):
            return suggestions
    return ()


def _normalize_stored_model_name(name) -> str:
    """The core model whose vectors a recorded ``model_name`` stands for.

    Older builds embedded any unrecognized
    ``embedding_model`` with MiniLM but recorded the raw name
    (``"all-minilm-l6-v2"``, ``"none"`` from a JSON null, ``"minilm-l6"``,
    even a typo such as ``"embedinggemma2"``). So a recorded name that is
    neither a supported model nor a full ``embeddinggemma2:`` /
    ``dashscope-multimodal:`` identity reads as ``"minilm"``; supported names
    and those full identities are returned as is and stay strict. A bare
    ``"embeddinggemma2"`` or ``"dashscope-multimodal"`` is legacy too: those
    palaces always record their full model/dimension identity, so the bare
    name can only come from a build that did not know the model and embedded
    with MiniLM. Only for core embedders: a ``server_embedder`` backend's
    names are its own and must not go through here.
    """
    stored = str(name or "").strip().lower()
    if stored.startswith(("embeddinggemma2:", "dashscope-multimodal:")):
        return stored
    if stored in _KNOWN_EMBEDDING_MODELS and stored not in {
        "embeddinggemma2",
        "dashscope-multimodal",
    }:
        return stored
    return "minilm"


def _resolve_embedding_model(model) -> str:
    """Normalize ``model`` to the embedder that will actually be built.

    Names are compared stripped and lowercased, like
    :attr:`MempalaceConfig.embedding_model`, so ``"EmbeddingGemma2"`` is
    ``"embeddinggemma2"``. A near miss of a guarded family (see
    ``_GUARDED_MODEL_FAMILIES``: starts with ``embeddinggemma`` or within edit
    distance 2 of ``embeddinggemma``/``embeddinggemma2``; starts with
    ``openai`` or within edit distance 2 of ``openai-compat``) raises
    :class:`UnknownEmbeddingModelError` naming the likely intended model. Any
    other unrecognized value (``"all-minilm-l6-v2"``, an empty string, a JSON
    ``null`` read back as ``"none"``) falls back to ``"minilm"``, as it always
    has, with a warning logged once per process and value.
    :attr:`MempalaceConfig.embedding_model` resolves through here too, so
    mine, search and MCP writes all embed with the same function for the
    same configuration, and the identity a palace records and checks
    (:func:`current_model_name`) is the resolved name.
    """
    name = "" if model is None else str(model).strip().lower()
    if name in _KNOWN_EMBEDDING_MODELS:
        return name
    valid = ", ".join(sorted(_KNOWN_EMBEDDING_MODELS))
    suggestions = _near_miss_suggestions(name) if name else ()
    if suggestions:
        did_you_mean = " or ".join(repr(suggestion) for suggestion in suggestions)
        raise UnknownEmbeddingModelError(
            f"Unknown embedding_model {name!r}; did you mean {did_you_mean}? "
            f"Valid values: {valid}. Not falling back to 'minilm': "
            "vectors filed with the wrong model can only be replaced by re-embedding "
            "the whole palace. Older builds embedded unrecognized names with MiniLM; "
            "set embedding_model to minilm to keep using such a palace."
        )
    # Show the configured value as written: a JSON null as null (not the
    # string 'none'), an empty string flagged as such, anything else quoted.
    if model is None:
        shown = "null"
    elif not name:
        shown = "'' (empty)"
    else:
        shown = repr(name)
    if first_time("embedding", "unknown-embedding-model", shown):
        logger.warning(
            "Unknown embedding_model %s; falling back to 'minilm'. Valid values: %s. "
            "Drawers filed meanwhile are embedded with MiniLM, so moving this palace "
            "to another model later takes `mempalace repair rebuild-index`.",
            shown,
            valid,
        )
    return "minilm"


def _embeddinggemma2_device(device: Optional[str]) -> str:
    """Map the shared ``embedding_device`` onto an EmbeddingGemma 2 device.

    PyTorch devices (auto, cuda, mps, cpu) pass through. ONNX Runtime
    provider names (``coreml``, ``dml``) have no PyTorch equivalent and read
    as ``auto``; any other value reads as ``cpu``, as it does for the ONNX
    models. Both warn once instead of failing the model load.
    """
    from .embeddinggemma2 import SUPPORTED_DEVICES

    value = (device or "auto").strip().lower()
    if value in SUPPORTED_DEVICES:
        return value
    if value in _PROVIDER_MAP:
        mapped = "auto"
        reason = "is an ONNX Runtime provider; EmbeddingGemma 2 runs on PyTorch"
    else:
        mapped = "cpu"
        reason = "is not a known device"
    if first_time("embedding", "embeddinggemma2-device", value):
        logger.warning(
            "embedding_device=%r %s, so embeddinggemma2 uses %r (supported: %s).",
            value,
            reason,
            mapped,
            ", ".join(sorted(SUPPORTED_DEVICES)),
        )
    return mapped


def get_embedding_function(device: Optional[str] = None, model: Optional[str] = None):
    """Return a cached embedding function for the requested device + model.

    ``device=None`` reads :attr:`MempalaceConfig.embedding_device`;
    ``model=None`` reads :attr:`MempalaceConfig.embedding_model`.
    The returned function is shared across calls with the same resolved
    provider list + model so we only pay model-load cost once per process.
    """
    if device is None or model is None:
        from .config import MempalaceConfig

        cfg = MempalaceConfig()
        if device is None:
            device = cfg.embedding_device
        if model is None:
            model = cfg.embedding_model

    model = _resolve_embedding_model(model)

    if model == "embeddinggemma2":
        from .config import MempalaceConfig
        from .embeddinggemma2 import EmbeddingGemma2EmbeddingFunction

        cfg = MempalaceConfig()
        settings = {
            "dimension": cfg.embeddinggemma2_dimension,
            "modalities": cfg.embeddinggemma2_modalities,
            "revision": cfg.embeddinggemma2_revision,
            "device": _embeddinggemma2_device(device),
            "batch_size": cfg.embeddinggemma2_batch_size,
        }
        cache_key = ("embeddinggemma2", tuple(sorted(settings.items())))
        with _EF_CACHE_LOCK:
            cached = _EF_CACHE.get(cache_key)
            if cached is None:
                cached = EmbeddingGemma2EmbeddingFunction(**settings)
                _EF_CACHE[cache_key] = cached
        return cached

    # OpenAI-compatible embedding API: bypasses local ONNX entirely. Checked
    # before device→provider resolution since it needs no hardware accelerator.
    if model == "openai-compat":
        from .config import MempalaceConfig

        cfg = MempalaceConfig()
        url = cfg.embedding_api_url
        if not url:
            raise ValueError(
                "embedding_model='openai-compat' requires an endpoint — set "
                "embedding_api_url in ~/.mempalace/config.json or the "
                "MEMPALACE_EMBEDDING_API_URL env var (e.g. http://host:port)"
            )
        api_model = cfg.embedding_api_model
        if not api_model:
            raise ValueError(
                "embedding_model='openai-compat' requires a model — set "
                "embedding_api_model in ~/.mempalace/config.json or the "
                "MEMPALACE_EMBEDDING_API_MODEL env var"
            )
        api_key = cfg.embedding_api_key
        # Include a fingerprint of the key (never the raw secret) so a token
        # rotation busts the cache in long-lived processes (e.g. MCP server).
        key_fp = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
        cache_key = ("openai-compat", url, api_model, key_fp)
        cached = _EF_CACHE.get(cache_key)
        if cached is not None:
            return cached
        # Return the concrete function. Chroma accepts only ``__call__(self, input)``,
        # and callers distinguish backends by type. A proxy breaks both.
        ef = OpenAICompatEmbeddingFunction(base_url=url, model=api_model, api_key=api_key)
        _EF_CACHE[cache_key] = ef
        logger.info(
            "Embedding function initialized (openai-compat url=%s model=%s)", url, api_model
        )
        return ef

    if model == "dashscope-multimodal":
        from .config import MempalaceConfig

        cfg = MempalaceConfig()
        url = cfg.embedding_api_url
        if not url:
            raise ValueError(
                "embedding_model='dashscope-multimodal' requires an endpoint — set "
                "embedding_api_url in ~/.mempalace/config.json or the "
                "MEMPALACE_EMBEDDING_API_URL env var"
            )
        api_model, dimension = _configured_dashscope_model_and_dimension(cfg)
        api_key = cfg.embedding_api_key
        tpm = cfg.dashscope_tpm
        # Include a fingerprint of the key (never the raw secret) and every
        # vector-space/rate-limit setting so changed settings bust the cache.
        key_fp = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
        dashscope_cache_key = (
            "dashscope-multimodal",
            url,
            api_model,
            key_fp,
            dimension,
            tpm,
        )
        with _EF_CACHE_LOCK:
            cached = _EF_CACHE.get(dashscope_cache_key)
            if cached is not None:
                return cached
            dashscope_ef = DashScopeMultiModalEmbeddingFunction(
                base_url=url,
                model=api_model,
                api_key=api_key,
                dimension=dimension,
                tpm=tpm,
            )
            _EF_CACHE[dashscope_cache_key] = dashscope_ef
        logger.info(
            "Embedding function initialized (dashscope-multimodal url=%s model=%s dimension=%s)",
            url,
            api_model,
            dimension,
        )
        return dashscope_ef
    providers, effective = _resolve_providers(device, model)
    cache_key = (model, tuple(providers))
    cached = _EF_CACHE.get(cache_key)  # lock-free fast path; dict.get is GIL-atomic
    if cached is not None:
        return cached
    with _EF_CACHE_LOCK:
        cached = _EF_CACHE.get(cache_key)
        if cached is not None:
            return cached

        threads = _resolve_intra_op_threads()
        if model == "embeddinggemma":
            ef = EmbeddinggemmaONNX(
                preferred_providers=providers,
                intra_op_num_threads=threads,
                batch_size=_resolve_embeddinggemma_batch_size(),
            )
        else:
            # minilm, and every unrecognized value (see _resolve_embedding_model).
            ef_cls = _build_ef_class()
            ef = ef_cls(preferred_providers=providers, intra_op_num_threads=threads)

        _EF_CACHE[cache_key] = ef
    logger.info(
        "Embedding function initialized (model=%s device=%s providers=%s)",
        model,
        effective,
        providers,
    )
    return ef


def describe_device(device: Optional[str] = None, model: Optional[str] = None) -> str:
    """Return a short human-readable label for the resolved embedding backend.

    Before inference, report model-compatible provider selection without
    loading a model. Once a session exists, report its enabled providers so
    a runtime CPU fallback is visible. An enabled accelerator may still run
    unsupported graph nodes on CPU. HTTP embeddings report the endpoint.
    """
    from .config import MempalaceConfig

    cfg = None
    if model is None:
        cfg = MempalaceConfig()
        model = cfg.embedding_model
    model = _resolve_embedding_model(model)
    if model == "openai-compat":
        url = (cfg or MempalaceConfig()).embedding_api_url
        return f"openai-compat ({url})" if url else "openai-compat"
    if model == "dashscope-multimodal":
        url = (cfg or MempalaceConfig()).embedding_api_url
        return f"dashscope-multimodal ({url})" if url else "dashscope-multimodal"
    if device is None:
        device = (cfg or MempalaceConfig()).embedding_device
    if model == "embeddinggemma2":
        ef = get_embedding_function(device=device, model="embeddinggemma2")
        # An explicit device torch cannot use warns now, before the caller
        # prints the label, and the label says so.
        ef.warn_if_device_unavailable()
        return f"embeddinggemma2 ({ef.device_label()}, float32)"
    providers, effective = _resolve_providers(device, model)
    ef = _EF_CACHE.get((model, tuple(providers)))
    # MiniLM's model is a cached_property: reading it normally would load
    # weights during status. Inspect only an already-published session.
    session_key = "_session" if model == "embeddinggemma" else "model"
    session = getattr(ef, "__dict__", {}).get(session_key)
    if session is not None:
        active = session.get_providers()
        return next((name for provider, name in _AUTO_ORDER if provider in active), "cpu")
    return effective


# Probed vector widths, keyed by resolved model name. Populated the first
# time a probe succeeds for a model; failures are never stored.
_DIM_CACHE: dict = {}


def current_model_name(model: Optional[str] = None) -> str:
    """Resolve the canonical embedder model name (cheap, no model load).

    This is the configured ``embedding_model`` (``"minilm"`` /
    ``"embeddinggemma"`` / ...), not the embedding function's internal
    ``name()`` (which is spoofed to ``"default"`` for ChromaDB compatibility).
    Unrecognized names resolve to ``"minilm"``, the model that embeds them,
    and near misses raise :class:`UnknownEmbeddingModelError`.
    """
    from .config import MempalaceConfig

    if model is None:
        name = MempalaceConfig().embedding_model  # already resolved
    else:
        name = _resolve_embedding_model(model)
    if name == "embeddinggemma2":
        return get_embedding_function(model=name).identity
    if name == "dashscope-multimodal":
        return _configured_dashscope_identity()[0]
    return name


def probe_dimension(device: Optional[str] = None, model: Optional[str] = None) -> int:
    """Return the embedder's output dimension by embedding a short probe.

    Model-agnostic — works for any model without a hardcoded table — and
    cached per resolved model name so a successful probe is paid at most once
    per process. Returns ``0`` if the probe fails (treated as "dimension
    unknown" by the identity check, so a probe failure never blocks normal
    operation). A failure is not cached: an embedder that was down when the
    process started is probed again on the next call.
    """
    name = current_model_name(model)
    if name.startswith("embeddinggemma2:"):
        return get_embedding_function(device=device, model="embeddinggemma2").dimension
    if name.startswith("dashscope-multimodal:"):
        return _configured_dashscope_identity()[1]
    cached = _DIM_CACHE.get(name)
    if cached is not None:
        return cached
    try:
        ef = get_embedding_function(device=device, model=model)
        vectors = ef(input=["probe"])
        dim = len(vectors[0]) if vectors and vectors[0] is not None else 0
    except Exception as exc:
        log = logger.warning if first_time("embedding", "dim-probe", name) else logger.debug
        log(
            "Embedding dimension probe failed for model=%s (%s); will retry",
            name,
            type(exc).__name__,
            exc_info=True,
        )
        return 0
    if dim > 0:
        _DIM_CACHE[name] = dim
    return dim


def get_embedder_identity(device: Optional[str] = None, model: Optional[str] = None):
    """Resolve the current embedder identity (RFC 001).

    ``model_name`` from config (cheap); ``dimension`` from a cached one-time
    probe. Returns an :class:`~mempalace.backends.base.EmbedderIdentity`.
    """
    from .backends.base import EmbedderIdentity

    return EmbedderIdentity(
        model_name=current_model_name(model),
        dimension=probe_dimension(device=device, model=model),
    )


def clear_embedding_cache() -> int:
    """Drop cached embedding functions and release any loaded model/tokenizer state.

    Intended for long-lived processes (such as IDE sidecars) that unload the
    embedder after an idle period to reclaim RAM/commit charge. Returns the
    number of cached entries evicted.
    """
    import gc
    import sys

    with _EF_CACHE_LOCK:
        evicted = list(_EF_CACHE.values())
        _EF_CACHE.clear()

    for ef in evicted:
        load_lock = getattr(ef, "_load_lock", None)
        ctx = load_lock if load_lock is not None else contextlib.nullcontext()
        with ctx:
            ef_dict = getattr(ef, "__dict__", None)
            if isinstance(ef_dict, dict):
                # Drop @cached_property sessions (ONNXMiniLM_L6_V2.model / tokenizer)
                ef_dict.pop("model", None)
                ef_dict.pop("tokenizer", None)
            for attr in ("_session", "_tokenizer", "_np", "_output_idx", "_model"):
                if hasattr(ef, attr):
                    try:
                        setattr(ef, attr, None)
                    except Exception:
                        pass
            if hasattr(ef, "_resolved_device"):
                try:
                    ef._resolved_device = None
                except Exception:
                    pass

    gc.collect()
    torch_mod = sys.modules.get("torch")
    if torch_mod is not None:
        cuda = getattr(torch_mod, "cuda", None)
        try:
            if cuda is not None and cuda.is_available():
                cuda.empty_cache()
        except Exception:
            pass
    return len(evicted)
