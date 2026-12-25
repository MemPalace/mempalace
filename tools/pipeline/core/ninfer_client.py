"""Concurrent clients for a local NInfer (or other OpenAI-compatible) server.

Uses these endpoints, relative to the configured base URLs, with no third-party
dependencies:
1. `/embeddings` on the embedding server
2. `/rerank` (cross-encoder reranker)
3. `/systemone` (0-output-token calibrated decisions)
4. `/chat/completions` (optional `json_schema` and `reasoning_effort`)

Nothing about the server is hard-coded. Base URLs and model names come from the
CLI flags or from these environment variables; a feature whose URL or model is
not configured is reported unsupported by `probe()` and skipped, so the
pipeline falls back to static mode:

- `MEMPALACE_PIPELINE_LLM_URL`: chat, rerank and System One base URL
- `MEMPALACE_PIPELINE_EMBED_URL`: embeddings base URL
- `MEMPALACE_PIPELINE_CHAT_MODEL`: chat model (default: first model the server lists)
- `MEMPALACE_PIPELINE_RERANK_MODEL`: rerank model (rerank is off when unset)
- `MEMPALACE_PIPELINE_SYSTEMONE_MODEL`: System One model (the gate is off when unset)
- `MEMPALACE_PIPELINE_EMBED_MODEL`: embedding model (default: first model the server lists)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, TypeVar

logger = logging.getLogger("tools.pipeline.ninfer")

LLM_URL_ENV = "MEMPALACE_PIPELINE_LLM_URL"
EMBED_URL_ENV = "MEMPALACE_PIPELINE_EMBED_URL"
CHAT_MODEL_ENV = "MEMPALACE_PIPELINE_CHAT_MODEL"
RERANK_MODEL_ENV = "MEMPALACE_PIPELINE_RERANK_MODEL"
SYSTEMONE_MODEL_ENV = "MEMPALACE_PIPELINE_SYSTEMONE_MODEL"
EMBED_MODEL_ENV = "MEMPALACE_PIPELINE_EMBED_MODEL"


def _setting(value: Optional[str], env_name: str) -> str:
    """An explicit argument wins; otherwise the environment; otherwise empty."""
    if value is not None:
        return value.strip()
    return os.environ.get(env_name, "").strip()


T = TypeVar("T")
R = TypeVar("R")


@dataclass
class NInferProbeResult:
    ok: bool
    base_url: str
    models: list[str] = field(default_factory=list)
    supports_chat: bool = False
    supports_rerank: bool = False
    supports_systemone: bool = False
    probe_latency_ms: float = 0.0
    error: str = ""


@dataclass
class EmbedProbeResult:
    ok: bool
    base_url: str
    model: str = ""
    dim: int = 0
    probe_latency_ms: float = 0.0
    error: str = ""


@dataclass
class NInferStats:
    chat_calls: int = 0
    rerank_calls: int = 0
    systemone_calls: int = 0
    embed_calls: int = 0
    embed_texts: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_ms: float = 0.0
    errors: int = 0


def extract_json_payload(raw_text: str) -> Any:
    """Extract the first JSON object or array from model output (tolerates markdown fences)."""
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty model response")

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue

    raise ValueError(f"Could not parse JSON from model response: {text[:240]}")


def _normalize_vector(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    inv = 1.0 / norm
    return [v * inv for v in vec]


def cosine_top_k(
    query_vec: list[float],
    corpus_vecs: list[list[float]],
    top_k: int = 10,
    min_score: float = 0.0,
) -> list[tuple[int, float]]:
    """Compute exact dot-product cosine similarity over L2-normalized vectors."""
    if not query_vec or not corpus_vecs:
        return []
    scored: list[tuple[int, float]] = []
    for idx, vec in enumerate(corpus_vecs):
        if len(vec) != len(query_vec):
            continue
        score = sum(a * b for a, b in zip(query_vec, vec))
        if score >= min_score:
            scored.append((idx, score))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:top_k]


class EmbeddingClient:
    """Fast batched client for a local OpenAI-compatible `/embeddings` server."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        batch_size: int = 64,
        timeout_seconds: float = 20.0,
    ):
        self.base_url = _setting(base_url, EMBED_URL_ENV).rstrip("/")
        self.model = _setting(model, EMBED_MODEL_ENV)
        self.batch_size = max(1, batch_size)
        self.timeout_seconds = timeout_seconds
        self._probe_cache: Optional[EmbedProbeResult] = None
        self.calls = 0
        self.texts_embedded = 0
        self.total_ms = 0.0

    def _request_json(
        self,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=timeout or self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def probe(self, force: bool = False) -> EmbedProbeResult:
        if self._probe_cache is not None and not force:
            return self._probe_cache
        if not self.base_url:
            self._probe_cache = EmbedProbeResult(
                ok=False,
                base_url="",
                error=f"no embedding URL configured (--embed-url or {EMBED_URL_ENV})",
            )
            return self._probe_cache
        t0 = time.perf_counter()
        try:
            models_resp = self._request_json("/models", timeout=4.0)
            model_ids = [
                m["id"] for m in models_resp.get("data", []) if isinstance(m, dict) and "id" in m
            ]
            chosen = self.model if self.model in model_ids else (model_ids[0] if model_ids else "")
            if not chosen:
                raise RuntimeError("No embedding models advertised on /v1/models")
            self.model = chosen
            emb_resp = self._request_json(
                "/embeddings",
                {"model": self.model, "input": ["probe"]},
                timeout=6.0,
            )
            vec = emb_resp["data"][0]["embedding"]
            res = EmbedProbeResult(
                ok=True,
                base_url=self.base_url,
                model=self.model,
                dim=len(vec),
                probe_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:
            res = EmbedProbeResult(
                ok=False,
                base_url=self.base_url,
                probe_latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=str(exc),
            )
        self._probe_cache = res
        return res

    def embed_texts(self, texts: list[str], *, max_chars: int = 2400) -> list[list[float]]:
        """Embed texts in fast batches and return L2-normalized float vectors."""
        if not texts:
            return []
        out: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            chunk = [t[:max_chars] if t else " " for t in texts[start : start + self.batch_size]]
            t0 = time.perf_counter()
            resp = self._request_json(
                "/embeddings",
                {"model": self.model, "input": chunk},
                timeout=self.timeout_seconds,
            )
            self.calls += 1
            self.texts_embedded += len(chunk)
            self.total_ms += (time.perf_counter() - t0) * 1000.0
            items = sorted(resp.get("data", []), key=lambda item: int(item.get("index", 0)))
            for item in items:
                out.append(_normalize_vector([float(v) for v in item["embedding"]]))
        return out


class NInferClient:
    """Client for a local NInfer OpenAI-compatible chat + rerank + System One server."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        chat_model: Optional[str] = None,
        rerank_model: Optional[str] = None,
        systemone_model: Optional[str] = None,
        workers: int = 4,
        timeout_seconds: float = 60.0,
    ):
        self.base_url = _setting(base_url, LLM_URL_ENV).rstrip("/")
        self.chat_model = _setting(chat_model, CHAT_MODEL_ENV)
        self.rerank_model = _setting(rerank_model, RERANK_MODEL_ENV)
        self.systemone_model = _setting(systemone_model, SYSTEMONE_MODEL_ENV)
        self.workers = max(1, workers)
        self.timeout_seconds = timeout_seconds
        self.stats = NInferStats()
        self._lock = threading.Lock()
        self._probe_cache: Optional[NInferProbeResult] = None

    def _request_json(
        self,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=timeout or self.timeout_seconds) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)

    def probe(self, force: bool = False) -> NInferProbeResult:
        """Auto-probe `/v1/models`, `/v1/rerank`, and `/v1/systemone` safely."""
        if self._probe_cache is not None and not force:
            return self._probe_cache
        if not self.base_url:
            self._probe_cache = NInferProbeResult(
                ok=False,
                base_url="",
                error=f"no LLM URL configured (--ninfer-url or {LLM_URL_ENV})",
            )
            return self._probe_cache

        t0 = time.perf_counter()
        try:
            models_resp = self._request_json("/models", timeout=5.0)
            model_ids = [
                m["id"] for m in models_resp.get("data", []) if isinstance(m, dict) and "id" in m
            ]
            if not self.chat_model and model_ids:
                self.chat_model = model_ids[0]
            supports_chat = bool(self.chat_model and model_ids)
            supports_rerank = False
            if self.rerank_model and self.rerank_model in model_ids:
                try:
                    rr = self._request_json(
                        "/rerank",
                        {
                            "model": self.rerank_model,
                            "query": "health probe",
                            "documents": ["ok"],
                        },
                        timeout=8.0,
                    )
                    supports_rerank = isinstance(rr.get("results"), list)
                except Exception:
                    supports_rerank = False

            supports_systemone = False
            try:
                if not self.systemone_model:
                    raise LookupError("no System One model configured")
                s1 = self._request_json(
                    "/systemone",
                    {
                        "model": self.systemone_model,
                        "state": "ok",
                        "questions": {"ready": {"type": "noul", "instructions": "Is state ok?"}},
                        "policy": {"readout": "single"},
                    },
                    timeout=10.0,
                )
                supports_systemone = isinstance(s1.get("answers"), dict)
            except Exception:
                supports_systemone = False

            res = NInferProbeResult(
                ok=supports_chat,
                base_url=self.base_url,
                models=model_ids,
                supports_chat=supports_chat,
                supports_rerank=supports_rerank,
                supports_systemone=supports_systemone,
                probe_latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:
            res = NInferProbeResult(
                ok=False,
                base_url=self.base_url,
                probe_latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=str(exc),
            )

        self._probe_cache = res
        return res

    def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int = 5,
    ) -> list[tuple[int, float]]:
        """Score candidate documents with the rerank model. Returns [(doc_index, score)]."""
        if not documents:
            return []
        t0 = time.perf_counter()
        try:
            resp = self._request_json(
                "/rerank",
                {
                    "model": self.rerank_model,
                    "query": query[:1500],
                    "documents": [d[:1000] for d in documents],
                },
                timeout=self.timeout_seconds,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            with self._lock:
                self.stats.rerank_calls += 1
                self.stats.total_ms += elapsed
                usage = resp.get("usage") or {}
                self.stats.prompt_tokens += int(usage.get("total_tokens") or 0)

            results = resp.get("results") or []
            scored = [
                (int(item["index"]), float(item["relevance_score"]))
                for item in results
                if "index" in item and "relevance_score" in item
            ]
            scored.sort(key=lambda pair: pair[1], reverse=True)
            return scored[:top_n]
        except Exception as exc:
            with self._lock:
                self.stats.errors += 1
            logger.warning("NInfer rerank error: %s", exc)
            return []

    def system_one(
        self,
        state: Any,
        questions: dict[str, dict[str, Any]],
        *,
        policy: Optional[dict[str, Any]] = None,
        temperature: Optional[float] = None,
    ) -> dict[str, Any]:
        """Call `POST /v1/systemone` for 0-output-token calibrated next-token decisions."""
        payload: dict[str, Any] = {
            "model": self.systemone_model,
            "state": state,
            "questions": questions,
            "policy": policy if policy is not None else {"readout": "single"},
        }
        if temperature is not None:
            payload["temperature"] = temperature

        t0 = time.perf_counter()
        try:
            resp = self._request_json("/systemone", payload, timeout=self.timeout_seconds)
            elapsed = (time.perf_counter() - t0) * 1000.0
            usage = resp.get("usage") or {}
            with self._lock:
                self.stats.systemone_calls += 1
                self.stats.total_ms += elapsed
                self.stats.prompt_tokens += int(usage.get("input_tokens") or 0)
                self.stats.completion_tokens += int(usage.get("output_tokens") or 0)
            return resp
        except Exception as exc:
            with self._lock:
                self.stats.errors += 1
            raise RuntimeError(f"NInfer system_one failed: {exc}") from exc

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int = 2048,
        temperature: float = 0.0,
        reasoning_effort: Optional[str] = "none",
        response_schema: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Call the chat model with optional constrained `json_schema` and `reasoning_effort`."""
        t0 = time.perf_counter()
        payload: dict[str, Any] = {
            "model": self.chat_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_output",
                    "schema": response_schema,
                    "strict": True,
                },
            }

        try:
            resp = self._request_json("/chat/completions", payload, timeout=self.timeout_seconds)
            elapsed = (time.perf_counter() - t0) * 1000.0
            usage = resp.get("usage") or {}
            with self._lock:
                self.stats.chat_calls += 1
                self.stats.total_ms += elapsed
                self.stats.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.stats.completion_tokens += int(usage.get("completion_tokens") or 0)

            choices = resp.get("choices") or []
            if not choices:
                raise ValueError("No choices returned by NInfer chat/completions")
            msg = choices[0].get("message") or {}
            content = (msg.get("content") or "").strip()
            if not content:
                content = (msg.get("reasoning_content") or "").strip()
            return extract_json_payload(content)
        except Exception as exc:
            with self._lock:
                self.stats.errors += 1
            raise RuntimeError(f"NInfer chat_json failed: {exc}") from exc

    def map_concurrent(
        self,
        items: list[T],
        fn: Callable[[T], R],
        workers: Optional[int] = None,
    ) -> list[tuple[T, Optional[R], Optional[Exception]]]:
        """Run `fn` across `items` using bounded concurrency (default `self.workers`)."""
        max_w = max(1, workers or self.workers)
        results: list[tuple[T, Optional[R], Optional[Exception]]] = []
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            fut_to_item = {pool.submit(fn, item): item for item in items}
            for fut in as_completed(fut_to_item):
                item = fut_to_item[fut]
                try:
                    results.append((item, fut.result(), None))
                except Exception as exc:
                    results.append((item, None, exc))
        return results
