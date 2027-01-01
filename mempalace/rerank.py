"""Local ONNX cross-encoder reranker.

Scores ``(query, candidate)`` pairs jointly with an ONNX sequence-classification
cross-encoder using the ``onnxruntime``, ``tokenizers``, ``huggingface_hub``,
and ``numpy`` packages already required by MemPalace core. No PyTorch, no
external API calls, and no data leaves the machine.

Gated OFF by default (``rerank_enabled`` / ``MEMPALACE_RERANK_ENABLED``).
When disabled, this module performs no model downloads and imports no ONNX or
tokenizer libraries.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Sequence
from typing import Optional

from .embedding import (
    _intra_op_session_options,
    _preload_cuda_dlls,
    _prepare_tokenizer,
    _resolve_providers,
    _run_guard,
    embedding_section,
)

logger = logging.getLogger(__name__)

# Built-in cross-encoder presets: preset name -> (hf_repo, pinned_commit, onnx_filename).
# Pinning a 40-character commit hash keeps scores reproducible across cold loads
# and lets cached weights load offline without contacting the Hub for ``main``.
RERANK_MODEL_PRESETS: dict[str, tuple[str, str, str]] = {
    "minilm-l2": (
        "cross-encoder/ms-marco-MiniLM-L-2-v2",
        "1b5cd67b15209f24824c50370e0397743aa9b787",
        "onnx/model.onnx",
    ),
    "minilm-l6": (
        "cross-encoder/ms-marco-MiniLM-L-6-v2",
        "233902d25c440f23af6f7d6e94d2946bac0bee0a",
        "onnx/model.onnx",
    ),
}

_PRESETS_BY_REPO: dict[str, tuple[str, str, str]] = {
    repo.lower(): (repo, rev, fname) for repo, rev, fname in RERANK_MODEL_PRESETS.values()
}

# Sub-batch size per ONNX session.run() call so a wide candidate pool never
# allocates one oversized activation buffer.
_RERANK_BATCH_SIZE = 32

_CACHE: dict[tuple, CrossEncoderReranker] = {}
_CACHE_LOCK = threading.Lock()


class RerankInputTruncatedError(ValueError):
    """A pair exceeds the token budget; preserve the incoming hybrid ranking."""


def resolve_rerank_model(model: str) -> tuple[str, Optional[str], Optional[str]]:
    """Resolve a preset name or HuggingFace repo ID to ``(repo, revision, onnx_file)``.

    Preset names (``"minilm-l2"``, ``"minilm-l6"``) and their canonical
    HuggingFace repo IDs return pinned commit hashes and exact ONNX paths.
    Any other ``"owner/name"`` string is accepted as a custom HuggingFace repo
    with ``revision=None`` and ``onnx_file=None`` (probed at load time).
    Unknown bare names raise ``ValueError``.
    """
    cleaned = (model or "").strip()
    if not cleaned:
        raise ValueError(
            f"rerank_model must be a preset ({', '.join(sorted(RERANK_MODEL_PRESETS))}) "
            "or a HuggingFace 'owner/model' repository ID"
        )
    key = cleaned.lower()
    if key in RERANK_MODEL_PRESETS:
        return RERANK_MODEL_PRESETS[key]
    if key in _PRESETS_BY_REPO:
        return _PRESETS_BY_REPO[key]
    if "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) == 2 and all(parts):
            return cleaned, None, None
    raise ValueError(
        f"Unknown rerank_model {model!r}. Use one of "
        f"{', '.join(sorted(RERANK_MODEL_PRESETS))} or a HuggingFace 'owner/model' ID."
    )


def _download_model_files(
    repo: str, revision: Optional[str], onnx_file: Optional[str]
) -> tuple[str, str]:
    """Download or resolve cached ONNX weights and ``tokenizer.json``."""
    from huggingface_hub import hf_hub_download

    kwargs = {"revision": revision} if revision else {}
    if onnx_file:
        model_path = hf_hub_download(repo, onnx_file, **kwargs)
    else:
        candidates = ("onnx/model.onnx", "model.onnx")
        model_path = None
        last_err: Optional[Exception] = None
        for candidate in candidates:
            try:
                model_path = hf_hub_download(repo, candidate, **kwargs)
                break
            except Exception as exc:
                last_err = exc
        if model_path is None:
            raise RuntimeError(
                f"Could not locate an ONNX model file ({', '.join(candidates)}) in {repo!r}"
            ) from last_err

    tok_path = hf_hub_download(repo, "tokenizer.json", **kwargs)
    return model_path, tok_path


def _prepare_pair_tokenizer(tokenizer, max_length: int):
    """Return a tokenizer that shows when a pair exceeds ``max_length`` tokens.

    Truncating one token past the budget makes an oversized pair come back with
    ``max_length + 1`` tokens. ``Encoding.overflowing`` would say the same on
    ``tokenizers`` 0.x, but 1.0 removed it.
    """
    return _prepare_tokenizer(tokenizer, max_length=max_length + 1)


def _extract_relevance_logits(raw_output, count: int) -> list[float]:
    """Convert raw ONNX classifier logits to one scalar relevance score per pair."""
    import numpy as np

    arr = np.asarray(raw_output, dtype=np.float64)
    # Validate before reshaping: hidden states or an incorrect batch dimension
    # must not become plausible-looking relevance scores.
    if count <= 0 or arr.ndim not in (1, 2) or arr.shape[0] != count:
        raise ValueError(f"Expected {count} classifier rows; got shape {arr.shape}")
    if arr.ndim == 1:
        return arr.tolist()
    if arr.shape[1] == 1:
        return arr[:, 0].tolist()
    if arr.shape[1] == 2:
        # Columns are [irrelevant, relevant]. The margin has the same ordering
        # as positive-class softmax, without overflow-prone exponentiation.
        # Taking column 1 alone wrongly depends on each row's shared offset.
        return (arr[:, 1] - arr[:, 0]).tolist()
    raise ValueError(f"Expected one or two classifier logits per row; got shape {arr.shape}")


class CrossEncoderReranker:
    """Lazy-loaded local ONNX cross-encoder reranker.

    Loads the tokenizer and ``onnxruntime.InferenceSession`` on first
    :meth:`score` call so constructing or caching the instance stays cheap.
    Reuses MemPalace's ONNX provider selection, CUDA DLL preloading, DirectML
    run serialization, and HTTP hub ``embedding_section`` hook.
    """

    def __init__(
        self,
        model: str = "minilm-l6",
        *,
        max_length: int = 512,
        device: str = "auto",
        num_threads: int = 0,
        batch_size: int = _RERANK_BATCH_SIZE,
    ):
        self.model = model
        self.repo, self.revision, self.onnx_file = resolve_rerank_model(model)
        self.max_length = int(max_length)
        self.device = device
        self.num_threads = int(num_threads)
        self.batch_size = max(1, int(batch_size))

        self._load_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._tokenizer = None
        self._session = None
        self._input_names: frozenset[str] = frozenset()
        self._providers: list[str] = ["CPUExecutionProvider"]

    def _lazy_load(self) -> None:
        if self._session is not None:
            return
        with self._load_lock:
            if self._session is not None:
                return
            import onnxruntime as ort
            from tokenizers import Tokenizer

            providers, _effective = _resolve_providers(self.device, model="minilm")
            _preload_cuda_dlls(ort, providers)

            model_path, tok_path = _download_model_files(self.repo, self.revision, self.onnx_file)

            tokenizer = _prepare_pair_tokenizer(Tokenizer.from_file(tok_path), self.max_length)

            so = _intra_op_session_options(self.num_threads) or ort.SessionOptions()
            so.log_severity_level = 3
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            # Keep peak memory bounded on long-lived hub servers.
            so.enable_cpu_mem_arena = False

            session = ort.InferenceSession(model_path, sess_options=so, providers=providers)
            self._tokenizer = tokenizer
            self._input_names = frozenset(inp.name for inp in session.get_inputs())
            self._providers = providers
            self._session = session

    def score(self, query: str, docs: Sequence[str]) -> list[float]:
        """Return one relevance score per complete pair. Higher is better.

        Refuse truncated pairs so callers can fall back to hybrid ranking instead
        of silently ranking a passage without its later corrections or context.
        """
        if not docs:
            return []
        self._lazy_load()

        import numpy as np

        query_text = query or ""
        scores: list[float] = []
        with embedding_section():
            for start in range(0, len(docs), self.batch_size):
                batch = docs[start : start + self.batch_size]
                pairs = [(query_text, d if isinstance(d, str) else "") for d in batch]
                encoded = self._tokenizer.encode_batch(pairs)
                if any(sum(e.attention_mask) > self.max_length for e in encoded):
                    # No query/source contents in the error: search logs it.
                    # Rerank attaches scores only after every batch succeeds.
                    raise RerankInputTruncatedError(
                        f"At least one query/document pair exceeds {self.max_length} tokens"
                    )
                feeds = {
                    "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
                    "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64),
                }
                if "token_type_ids" in self._input_names:
                    feeds["token_type_ids"] = np.array(
                        [e.type_ids for e in encoded], dtype=np.int64
                    )
                with _run_guard(self._providers, self._run_lock):
                    raw_logits = self._session.run(None, feeds)[0]
                scores.extend(_extract_relevance_logits(raw_logits, len(batch)))
        return scores

    def rerank(
        self,
        query: str,
        candidates: Sequence[dict],
        top_k: int,
        text_key: str = "text",
    ) -> list[dict]:
        """Score ``candidates``, attach ``rerank_score``, and return the top ``top_k``.

        Ties preserve the incoming hybrid-rank order. Non-finite scores sort to
        the bottom rather than floating to the top.
        """
        if not candidates or top_k <= 0:
            return []
        items = list(candidates)
        docs = [c.get(text_key) or "" for c in items]
        raw_scores = self.score(query, docs)
        if len(raw_scores) != len(items):
            raise ValueError("Reranker must return exactly one score per candidate")

        ranked = []
        for idx, (candidate, raw_score) in enumerate(zip(items, raw_scores)):
            finite = math.isfinite(raw_score)
            if finite:
                candidate["rerank_score"] = round(raw_score, 4)
            sort_score = raw_score if finite else float("-inf")
            ranked.append((sort_score, -idx, candidate))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [candidate for _, _, candidate in ranked[:top_k]]


def get_reranker(config=None) -> Optional[CrossEncoderReranker]:
    """Return a cached :class:`CrossEncoderReranker`, or ``None`` when disabled."""
    if config is None:
        from .config import MempalaceConfig

        config = MempalaceConfig()
    if not config.rerank_enabled:
        return None

    key = (
        config.rerank_model,
        config.rerank_max_length,
        config.embedding_device,
        config.embedding_threads,
    )
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            return cached
        instance = CrossEncoderReranker(
            model=config.rerank_model,
            max_length=config.rerank_max_length,
            device=config.embedding_device,
            num_threads=config.embedding_threads,
        )
        _CACHE[key] = instance
        return instance


def reset_reranker_cache() -> None:
    """Clear the cached reranker instances (intended for tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()
