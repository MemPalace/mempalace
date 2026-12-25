"""Config-driven local ONNX embedding backend - any HuggingFace ONNX model.

The built-in local embedders are fixed choices: ``minilm`` is ChromaDB's
default, ``embeddinggemma`` is a hardcoded second option, and everything else
requires ``openai-compat`` - i.e. running a separate inference server just to
try a different local model. This backend supports selecting a local
embedding model from configuration, without editing package
source or standing up an endpoint.

:class:`GenericONNXEmbedding` is that piece. It loads any HuggingFace-hosted
ONNX encoder and is parameterized by repo, ONNX file, tokenizer, pooling
strategy, document/query prefixes, and the EF identity name persisted on the
collection. Two entry points:

* ``embedding_model: "e5-small"`` - a bundled preset for
  ``intfloat/multilingual-e5-small`` (384-dim, about 470 MB fp32, strong on
  non-English text).
  Vector width matches the MiniLM-shaped 384-dim collections, but the vector
  *space* differs - switching an existing palace still requires
  ``mempalace repair rebuild-index``.
* ``embedding_model: "generic-onnx"`` - fully config-driven: point
  ``embedding_onnx_repo`` (and friends, see :mod:`mempalace.config`) at any
  encoder repo that ships an ONNX file and a ``tokenizer.json``.

Uses the same lazy-loaded dependencies as ``EmbeddinggemmaONNX``
(``huggingface_hub``, ``tokenizers``, ``numpy``, ``onnxruntime``) - no new
requirements.

Restart the process after changing ONNX settings: embedding functions are
cached for the process lifetime. Palace APIs enforce the full resolved
vector-space identity (RFC 001); direct Chroma clients use the legacy EF
protocol and must enforce model compatibility themselves.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import threading

logger = logging.getLogger(__name__)

_GENERIC_ONNX_BATCH_SIZE = 32

_E5_SMALL_REPO = "intfloat/multilingual-e5-small"
_E5_SMALL_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
_E5_SMALL_ONNX = "model.onnx"  # fp32; the fp16 export (model_O4) is slower on CPU EPs
_E5_SMALL_MAX_LEN = 512


class GenericONNXEmbedding:
    """ChromaDB-compatible EF running an arbitrary HuggingFace ONNX encoder.

    The class makes no assumptions about the model beyond the standard
    encoder contract: inputs ``input_ids`` / ``attention_mask`` (plus
    ``token_type_ids`` when the graph declares it), first output of shape
    ``(batch, seq, hidden)``. Pooling (``"mean"`` masked-average or
    ``"cls"`` first token) and L2 normalization happen here, so models that
    export only the per-token output work out of the box.

    Prefix handling exists because instruction-tuned retrieval models (the
    e5 family, bge, gte) expect a role marker prepended to the text.
    ``doc_prefix`` is applied on the indexing path (``__call__`` /
    ``embed_documents``), ``query_prefix`` on ``embed_query``. The backend
    adapter uses these separate paths. The bundled e5 preset explicitly
    uses the same prefix for both to preserve its historical vector space.
    """

    def __init__(
        self,
        repo: str,
        onnx_file: str,
        *,
        revision: str | None = None,
        subfolder: str = "onnx",
        tokenizer_file: str = "tokenizer.json",
        max_len: int = 512,
        pooling: str = "mean",
        doc_prefix: str = "",
        query_prefix: str = "",
        normalize: bool = True,
        ef_name: str = "generic_onnx",
        batch_size: int = _GENERIC_ONNX_BATCH_SIZE,
        preferred_providers=None,
        intra_op_num_threads: int = 0,
    ):
        if not repo:
            raise ValueError("GenericONNXEmbedding requires a HuggingFace repo id")
        if pooling not in ("mean", "cls"):
            raise ValueError(f'pooling must be "mean" or "cls", got {pooling!r}')
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        self._repo = repo
        self._onnx_file = onnx_file
        self._revision = revision
        self._subfolder = subfolder
        self._tokenizer_file = tokenizer_file
        self._max_len = max_len
        self._pooling = pooling
        self._doc_prefix = doc_prefix
        self._query_prefix = query_prefix
        self._normalize = normalize
        self._ef_name = ef_name
        self._batch_size = batch_size
        self._providers = (
            list(preferred_providers) if preferred_providers else ["CPUExecutionProvider"]
        )
        self._intra_op_num_threads = intra_op_num_threads
        self._session = None
        self._tokenizer = None
        self._input_names = None
        self._np = None
        # Instances are shared across threads via the embedding-module EF
        # cache; serialize the one-time model load so concurrent cold calls
        # cannot build (and transiently hold) two full model sessions.
        self._load_lock = threading.Lock()
        self._run_lock = threading.Lock()

    @property
    def identity(self) -> str:
        """Vector-space identity from the same settings as this cached embedder."""
        settings = {
            "repo": self._repo,
            "onnx_file": self._onnx_file,
            "subfolder": self._subfolder,
            "tokenizer_file": self._tokenizer_file,
            "max_len": self._max_len,
            "pooling": self._pooling,
            "doc_prefix": self._doc_prefix,
            "query_prefix": self._query_prefix,
            "normalize": self._normalize,
            "ef_name": self._ef_name,
        }
        # Preserve existing identities for models without a pinned revision.
        if self._revision is not None:
            settings["revision"] = self._revision
        digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()
        return f"generic-onnx:{digest}"

    def name(self) -> str:
        # Preserve historical names, especially e5_small_384. Palace's RFC 001
        # guard checks identity separately; legacy Chroma does not enforce it.
        return self._ef_name

    @staticmethod
    def is_legacy() -> bool:
        """Use Chroma's legacy EF protocol; Palace owns identity enforcement."""
        return True

    def _lazy_load(self) -> None:
        if self._session is not None:
            return
        with self._load_lock:
            if self._session is not None:
                return
            try:
                import numpy as np
                import onnxruntime as ort
                from huggingface_hub import (
                    _CACHED_NO_EXIST,
                    hf_hub_download,
                    try_to_load_from_cache,
                )
                from huggingface_hub.utils import EntryNotFoundError, LocalEntryNotFoundError
                from tokenizers import Tokenizer
            except ImportError as e:
                raise ImportError(
                    "GenericONNXEmbedding requires huggingface_hub, tokenizers, and "
                    "numpy - these ship with mempalace core, so this error usually "
                    "means one was uninstalled or pinned to an incompatible version. "
                    "Reinstall with: pip install --upgrade --force-reinstall mempalace"
                ) from e

            from .embedding import (
                _co_locate_external_data,
                _intra_op_session_options,
                _preload_cuda_dlls,
                _prepare_tokenizer,
            )

            subfolder = self._subfolder or None
            if subfolder == ".":
                subfolder = None

            def dl(filename, folder=subfolder):
                return hf_hub_download(
                    self._repo, filename=filename, subfolder=folder, revision=self._revision
                )

            def cached_absence(filename):
                path = posixpath.join(subfolder or "", filename)
                try:
                    return (
                        try_to_load_from_cache(self._repo, path, revision=self._revision)
                        is _CACHED_NO_EXIST
                    )
                except OSError:
                    return False

            logger.info("Downloading %s/%s (cached after first run)…", self._repo, self._onnx_file)
            model_path = dl(self._onnx_file)
            data_file = self._onnx_file + "_data"
            download_error = None
            try:
                data_path = dl(data_file)
            except LocalEntryNotFoundError as exc:
                # Offline can also mean the file was never cached.
                if not cached_absence(data_file):
                    download_error = exc
            except EntryNotFoundError:
                pass
            except Exception as exc:
                download_error = exc
            else:
                model_path = _co_locate_external_data(model_path, data_path)
            if download_error is not None:
                # The graph itself may be a valid single-file export.
                logger.warning(
                    "Could not fetch optional ONNX external data %s from %s at revision %s (%s): %s",
                    posixpath.join(subfolder or "", data_file),
                    self._repo,
                    self._revision or "main",
                    type(download_error).__name__,
                    download_error,
                )

            try:
                tokenizer_path = dl(self._tokenizer_file)
            except LocalEntryNotFoundError:
                if not subfolder or not cached_absence(self._tokenizer_file):
                    raise
                tokenizer_path = dl(self._tokenizer_file, None)
            except EntryNotFoundError:
                if not subfolder:
                    raise
                tokenizer_path = dl(self._tokenizer_file, None)
            tokenizer = _prepare_tokenizer(
                Tokenizer.from_file(tokenizer_path), max_length=self._max_len
            )

            options = _intra_op_session_options(self._intra_op_num_threads) or ort.SessionOptions()
            # Avoid retaining the largest batch's CPU allocation for the session lifetime.
            options.enable_cpu_mem_arena = False
            _preload_cuda_dlls(ort, self._providers)
            session = ort.InferenceSession(
                model_path,
                sess_options=options,
                providers=self._providers,
            )
            self._np = np
            self._tokenizer = tokenizer
            self._input_names = {i.name for i in session.get_inputs()}
            # Session is assigned last: the unlocked fast path above treats a
            # non-None session as "fully loaded", so every other attribute
            # must already be in place when it becomes visible.
            self._session = session

    def _embed(self, texts: list[str], prefix: str) -> list[list[float]]:
        self._lazy_load()
        np = self._np
        out = []
        for start in range(0, len(texts), self._batch_size):
            batch = [prefix + t for t in texts[start : start + self._batch_size]]
            encoded = self._tokenizer.encode_batch(batch)
            ids = np.asarray([e.ids for e in encoded], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in encoded], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._input_names:
                feed["token_type_ids"] = np.zeros_like(ids)
            from .embedding import _run_guard

            with _run_guard(self._providers, self._run_lock):
                hidden = self._session.run(None, feed)[0]
            if hidden.ndim != 3:
                raise ValueError(
                    f"ONNX encoder expected output of shape (batch, seq, hidden), got {hidden.shape}"
                )
            if self._pooling == "cls":
                vec = hidden[:, 0]
            else:
                m = mask[..., None]
                vec = (hidden * m).sum(1) / np.clip(m.sum(1), 1, None)
            if self._normalize:
                vec = vec / (np.linalg.norm(vec, axis=1, keepdims=True) + 1e-9)
            out.append(vec)
        return np.vstack(out).astype("float32").tolist()

    def __call__(self, input: str | list[str] | None) -> list[list[float]]:  # noqa: A002 - ChromaDB EF protocol
        """Embed documents (indexing path) - applies ``doc_prefix``."""
        if isinstance(input, str):
            input = [input]
        return self._embed(input, self._doc_prefix) if input else []

    def embed_documents(self, input: str | list[str] | None) -> list[list[float]]:  # noqa: A002
        return self.__call__(input)

    def embed_query(self, input: str | list[str] | None) -> list[list[float]]:  # noqa: A002
        """Embed queries (search path) - applies ``query_prefix``."""
        if isinstance(input, str):
            input = [input]
        return self._embed(input, self._query_prefix) if input else []


def e5_small_ef(preferred_providers=None, intra_op_num_threads: int = 0) -> GenericONNXEmbedding:
    """Preset for ``intfloat/multilingual-e5-small`` (384-dim, ~470 MB fp32).

    On prefixes: canonical e5 usage prepends ``passage: `` to documents and
    ``query: `` to queries. Palace's adapter uses ``embed_documents`` and
    ``embed_query`` separately. This preset intentionally pins ``query: `` on
    both paths to preserve its historical vector space; changing that choice
    requires rebuilding the index. Historical retrieval measurements have not
    been repeated for this implementation.
    """
    return GenericONNXEmbedding(
        repo=_E5_SMALL_REPO,
        onnx_file=_E5_SMALL_ONNX,
        revision=_E5_SMALL_REVISION,
        max_len=_E5_SMALL_MAX_LEN,
        pooling="mean",
        doc_prefix="query: ",
        query_prefix="query: ",
        normalize=True,
        ef_name="e5_small_384",
        preferred_providers=preferred_providers,
        intra_op_num_threads=intra_op_num_threads,
    )


def _derived_ef_name(repo: str, onnx_file: str) -> str:
    """Readable legacy EF name derived from repo and ONNX file.

    Palace enforces the full vector-space digest in ``identity``, including
    pooling, truncation and prefixes, independently of this display name.
    """
    raw = f"onnx_{repo}_{onnx_file}"
    return "".join(c if c.isalnum() else "_" for c in raw.lower())


def build_generic_onnx_ef(
    model: str, *, preferred_providers=None, intra_op_num_threads: int = 0
) -> GenericONNXEmbedding:
    """Resolve ``embedding_model`` values handled by this module into an EF.

    ``"e5-small"`` returns the bundled preset. ``"generic-onnx"`` reads the
    ``embedding_onnx_*`` settings from :class:`~mempalace.config.MempalaceConfig`
    (each overridable via the matching ``MEMPALACE_EMBEDDING_ONNX_*`` env var)
    and requires at least ``embedding_onnx_repo``.
    """
    if model == "e5-small":
        return e5_small_ef(
            preferred_providers=preferred_providers,
            intra_op_num_threads=intra_op_num_threads,
        )

    from .config import MempalaceConfig

    cfg = MempalaceConfig()
    repo = cfg.embedding_onnx_repo
    if not repo:
        raise ValueError(
            "embedding_model='generic-onnx' requires a model repo - set "
            "embedding_onnx_repo in ~/.mempalace/config.json or the "
            "MEMPALACE_EMBEDDING_ONNX_REPO env var (e.g. intfloat/multilingual-e5-small)"
        )
    onnx_file = cfg.embedding_onnx_file
    return GenericONNXEmbedding(
        repo=repo,
        onnx_file=onnx_file,
        subfolder=cfg.embedding_onnx_subfolder,
        max_len=cfg.embedding_onnx_max_len,
        pooling=cfg.embedding_onnx_pooling,
        doc_prefix=cfg.embedding_onnx_doc_prefix,
        query_prefix=cfg.embedding_onnx_query_prefix,
        ef_name=cfg.embedding_onnx_ef_name or _derived_ef_name(repo, onnx_file),
        preferred_providers=preferred_providers,
        intra_op_num_threads=intra_op_num_threads,
    )
