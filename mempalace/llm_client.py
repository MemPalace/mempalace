"""
llm_client.py — Minimal provider abstraction for LLM-assisted entity refinement.

Three providers cover the useful space:

- ``ollama`` (default): local models via http://localhost:11434. Works fully
  offline. Honors MemPalace's "zero-API required" principle.
- ``openai-compat``: any OpenAI-compatible ``/v1/chat/completions`` endpoint.
  Covers OpenRouter, LM Studio, llama.cpp server, vLLM, Groq, Fireworks,
  Together, and most self-hosted setups.
- ``anthropic``: the official Messages API. Opt-in for users who want Haiku
  quality without setting up a local model.

All providers expose the same ``classify(system, user, json_mode)`` method and
the same ``check_available()`` probe. No external SDK dependencies — stdlib
``urllib`` only.

JSON mode matters here: we always ask for structured output. Providers
differ on how to request it (Ollama: ``format: json``; OpenAI-compat:
``response_format``; Anthropic: prompt-level instruction) and this module
normalizes that away from the caller.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request

from ._env import env_bool

# Follows no redirect: an API key would travel to wherever a reply pointed.
from ._net import urlopen
from .secret_env import read_secret_env

logger = logging.getLogger(__name__)


# ── External-service heuristic (issue #24 — privacy warning support) ─────
# Used by ``LLMProvider.is_external_service`` to decide whether the
# provider's configured endpoint will send user content off the local
# machine/network. Single source of truth so all three providers share
# identical "local vs external" semantics.

_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


# Tailscale and other CGNAT overlays hand out 100.64.0.0/10, which Python's
# ``is_private`` does not cover; a local LLM reached over one is still the
# user's own network.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_private_address(addr) -> bool:
    """Loopback, private (RFC 1918, IPv6 unique-local), link-local or CGNAT."""
    if addr.is_loopback or addr.is_private or addr.is_link_local:
        return True
    return addr.version == 4 and addr in _CGNAT


_RESOLVE_CACHE_TTL_SECS = 60.0
_resolve_cache_lock = threading.Lock()
_resolve_cache: dict[str, tuple[float, bool]] = {}


def _clear_resolve_cache() -> None:
    """Drop cached DNS locality verdicts (used by tests that swap DNS stubs)."""
    with _resolve_cache_lock:
        _resolve_cache.clear()


def _resolves_private(host: str) -> bool:
    """True when every address ``host`` resolves to stays on the user's network."""
    import socket

    now = time.monotonic()
    with _resolve_cache_lock:
        cached = _resolve_cache.get(host)
        if cached is not None and now - cached[0] < _RESOLVE_CACHE_TTL_SECS:
            return cached[1]

    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos if info and info[4]}
    if not addresses:
        return False
    result = True
    for raw in addresses:
        try:
            addr = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            return False
        if not _is_private_address(addr):
            result = False
            break

    with _resolve_cache_lock:
        _resolve_cache[host] = (now, result)
    return result


def endpoint_is_local(url: Optional[str]) -> bool:
    """Return True if ``url``'s hostname is on the user's machine or
    private network.

    Local includes:
      - localhost, 127.0.0.1, ::1
      - IP literals that are loopback, RFC 1918 (10/8, 172.16/12,
        192.168/16), link-local, IPv6 unique-local (fc00::/7), or CGNAT
        100.64.0.0/10 (Tailscale and similar overlays)
      - a single-label, ``.local`` or ``host.docker.internal`` hostname
        whose every resolved address is one of the above

    None / empty / unparseable URLs are treated as local (defensive default —
    no endpoint means no external request can happen yet).

    Anything else (including public IPs and FQDNs) is external.
    """
    if not url:
        return True
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except (ValueError, AttributeError):
        return False
    # ``http://evil.com\@localhost`` parses to host ``localhost`` here, while
    # urllib connects to the text before the backslash.
    if "\\" in parsed.netloc:
        return False
    if not host:
        return True
    # The trailing dot is dropped only to judge the name's shape. Anything
    # resolved below resolves ``host`` exactly as urllib will connect to it,
    # since ``gpu-box.`` and ``gpu-box`` differ under a resolver search domain.
    name = host.rstrip(".")
    if name in _LOCALHOST_HOSTS:
        return True
    # An IP literal is judged by its address, never by how the text starts:
    # ``10.example.com`` or ``fd.example.com`` are public names that merely
    # begin like a private range, and a prefix test waved them through the
    # consent gate that guards sending palace content.
    try:
        return _is_private_address(ipaddress.ip_address(host))
    except ValueError:
        pass
    # A single-label hostname (``gpu-box``) or an mDNS name (``gpu-box.local``)
    # usually names a LAN machine, but a resolver search domain, or an office
    # network that uses ``.local`` for unicast DNS, can point it anywhere, so
    # the name shape proves nothing: resolve it and require every address to
    # be private, loopback, link-local or CGNAT. Unresolvable or public means
    # external, and the user can still opt in with the explicit consent flag.
    # ``host.docker.internal`` is Docker's name for the machine running the
    # container; outside Docker it is an ordinary DNS name, so it resolves too.
    if "." not in name or name.endswith(".local") or name == "host.docker.internal":
        return _resolves_private(host)
    # Any other domain name is external: DNS can point it anywhere.
    return False


def resolve_openai_url(endpoint: str, leaf: str) -> str:
    """Join an OpenAI-compatible base URL with ``leaf`` (``chat/completions`` or ``embeddings``)."""
    url = endpoint.rstrip("/")
    suffix = "/" + leaf.strip("/")
    if url.endswith(suffix):
        return url
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    return f"{url}/{leaf.strip('/')}"


class LLMError(RuntimeError):
    """Raised for any provider failure — transport, parse, auth, missing model.

    ``status`` is the HTTP status when the endpoint answered with an error.
    The message is masked: an endpoint URL or reply may carry a key.
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(redact_secrets(message))
        self.status = status


@dataclass
class LLMResponse:
    text: str
    model: str
    provider: str
    raw: dict


# ==================== BASE ====================


class LLMProvider:
    name: str = "base"

    def __init__(
        self,
        model: str,
        endpoint: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: int = 120,
        api_key_source: Optional[str] = None,
    ):
        self.model = model
        self.endpoint = endpoint
        self.api_key = api_key
        self.timeout = timeout
        # Provenance of api_key (issue #26): "flag" when the constructor
        # received an explicit api_key arg, "env" when it fell back to an
        # environment variable, None when no key is in play. cmd_init
        # uses this to gate the consent prompt — stray env-resolved keys
        # require explicit user confirmation.
        self.api_key_source = api_key_source
        # Set by require_external_consent. Until then classify() refuses an
        # external endpoint and an env-resolved key is withheld from its
        # model listing; see served_models().
        self.external_use_accepted = False

    def classify(
        self,
        system: str,
        user: str,
        json_mode: bool = True,
        think: Optional[bool] = None,
    ) -> LLMResponse:
        """Classify a (system, user) pair into a structured response.

        ``think`` controls reasoning emission for thinking-capable models
        (currently honored by ``OllamaProvider`` for Qwen 3 / DeepSeek-R1
        style toggles). Other providers ignore it. Pass ``False`` to
        disable reasoning when the caller wants a fast classification
        without ``<think>`` overhead.
        """
        raise NotImplementedError

    def check_available(self) -> tuple[bool, str]:
        """Return ``(ok, message)``. Fast probe that the provider is reachable."""
        raise NotImplementedError

    @property
    def is_external_service(self) -> bool:
        """Return True if this provider's endpoint will send user content
        off the local machine/network.

        Used by ``mempalace init`` to decide whether to print a privacy
        warning before first use (issue #24). URL-based heuristic only —
        the endpoint determines, regardless of which provider class.
        Subclasses that resolve their endpoint dynamically should override
        if needed; the default works for the three in-tree providers
        (Ollama / OpenAI-compat / Anthropic).
        """
        return not endpoint_is_local(self.endpoint)

    def _refuse_unaccepted_external(self) -> None:
        """Raise before any content leaves for an endpoint nobody accepted."""
        if self.is_external_service and not self.external_use_accepted:
            raise LLMError(
                f"Refusing to send content to the non-local endpoint {self.endpoint}. "
                "Pass --accept-external-llm or set MEMPALACE_ACCEPT_EXTERNAL_LLM=1."
            )


def external_use_accepted_by_env() -> bool:
    return env_bool("MEMPALACE_ACCEPT_EXTERNAL_LLM", False)


def require_external_consent(
    provider: LLMProvider,
    *,
    accept: bool = False,
    interactive: bool = False,
    prompt: Optional[str] = None,
) -> bool:
    """Allow an external endpoint only with an explicit yes.

    Local endpoints are allowed. ``accept`` (``--accept-external-llm``) or
    ``MEMPALACE_ACCEPT_EXTERNAL_LLM`` records consent without a prompt.
    ``interactive`` asks on stdin. A yes sets ``external_use_accepted``.
    """
    if not provider.is_external_service:
        return True
    if accept or external_use_accepted_by_env():
        provider.external_use_accepted = True
        return True
    if interactive:
        text = prompt or "  This endpoint is external. Continue? [y/N] "
        try:
            answer = input(text).strip().lower()
        except EOFError:
            answer = ""
        if answer == "y":
            provider.external_use_accepted = True
            return True
    return False


def json_request_body(body: dict) -> bytes:
    """UTF-8 JSON for an LLM API request.

    A stray source byte is held in drawer text as a lone surrogate, which
    strict APIs reject; it is sent as U+FFFD, the stored text keeps it.
    """
    from .config import strip_lone_surrogates

    return strip_lone_surrogates(json.dumps(body, ensure_ascii=False)).encode("utf-8")


def post_json(url: str, body: dict, headers: dict, timeout: float) -> dict:
    """POST JSON to an LLM or embedding endpoint and return the parsed reply.

    Every model request leaves through here. Raises LLMError on any failure;
    ``status`` carries the HTTP status when the server answered with one.
    """
    try:
        req = Request(
            url,
            data=json_request_body(body),
            headers={"Content-Type": "application/json", **headers},
        )
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except HTTPError as e:
        detail = ""
        if e.code not in (401, 403):  # auth errors often echo the key back
            try:
                detail = e.read().decode("utf-8", errors="replace")[:ECHO_LIMIT]
            except Exception:
                pass
        raise LLMError(f"HTTP {e.code} from {url}: {detail or e.reason}", status=e.code) from e
    except (URLError, OSError, http.client.HTTPException) as e:
        raise LLMError(f"Cannot reach {url}: {e}") from e
    except json.JSONDecodeError as e:
        raise LLMError(f"Malformed response from {url}: {e}") from e
    except ValueError as e:  # an invalid or missing URL scheme
        raise LLMError(f"Cannot reach {url}: {e}") from e


_SECRETS = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-***"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer ***"),
    # user:password@ in a URL's authority
    (re.compile(r"(//)[^/@\s]*@"), r"\1***@"),
    (
        re.compile(
            r"(?i)([?&](?:(?:api[_-]?)?key|(?:access[_-]?)?token|secret|password|auth)=)[^&\s]+"
        ),
        r"\1***",
    ),
    (re.compile(r"(?i)(api[_-]?key[\"'\s]*[:=]\s*[\"']?)[A-Za-z0-9._\-]{8,}"), r"\1***"),
)

# How much of an endpoint's own reply an error message repeats.
ECHO_LIMIT = 500


def redact_secrets(text: str) -> str:
    """Mask API keys an endpoint, URL or echoed reply may carry into a message."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


_FENCED = re.compile(r"```[a-zA-Z]*\s*([\s\S]*?)\s*```")


def _json_candidates(text: str):
    """The whole reply, then fenced blocks, then each top-level ``{...}``/``[...]``.

    A span inside an earlier span is never offered: when an outer object
    fails to parse, an object quoted inside it must not stand in for it. A
    span left open (a reply cut at the token limit) ends the scan.
    """
    text = text.strip()
    if not text:
        return
    yield text
    for match in _FENCED.finditer(text):
        yield match.group(1).strip()
    covered = 0
    for start, opener in ((i, ch) for i, ch in enumerate(text) if ch in "{["):
        if start < covered:
            continue
        closer = "}" if opener == "{" else "]"
        depth = 0
        in_string = escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    covered = i + 1
                    yield text[start:covered]
                    break
        else:
            return


def parse_json_reply(text: str, expect=(dict, list)):
    """The JSON value an LLM reply carries, preferring types in ``expect`` order.

    Models wrap JSON in code fences or prose; candidates are the reply as-is,
    then fenced blocks, then each top-level object or array. The first
    candidate of the first type in ``expect`` wins, so a stray ``[1]`` in prose
    never beats the object after it. Raises ValueError when there is none.
    """
    kinds = expect if isinstance(expect, tuple) else (expect,)
    values = []
    for candidate in _json_candidates(text or ""):
        try:
            values.append(json.loads(candidate))
        except json.JSONDecodeError:
            continue
    for kind in kinds:
        for value in values:
            if isinstance(value, kind):
                return value
    raise ValueError("LLM response held no JSON object")


# ==================== OLLAMA ====================


class OllamaProvider(LLMProvider):
    name = "ollama"
    DEFAULT_ENDPOINT = "http://localhost:11434"

    def __init__(
        self,
        model: str,
        endpoint: Optional[str] = None,
        timeout: int = 180,
        num_ctx: Optional[int] = None,
        **_: object,
    ):
        super().__init__(
            model=model,
            endpoint=endpoint or self.DEFAULT_ENDPOINT,
            timeout=timeout,
        )
        self.num_ctx = num_ctx

    def check_available(self) -> tuple[bool, str]:
        try:
            with urlopen(f"{self.endpoint}/api/tags", timeout=5) as resp:
                data = json.loads(resp.read())
        except (URLError, HTTPError, OSError, json.JSONDecodeError) as e:
            return False, redact_secrets(f"Cannot reach Ollama at {self.endpoint}: {e}")
        names = {m.get("name", "") for m in data.get("models", []) or []}
        # Ollama tags may or may not include ':latest' — accept either form
        wanted = {self.model, f"{self.model}:latest"}
        if not names & wanted:
            return (
                False,
                f"Model '{self.model}' not loaded in Ollama. Run: ollama pull {self.model}",
            )
        return True, "ok"

    def classify(
        self,
        system: str,
        user: str,
        json_mode: bool = True,
        think: Optional[bool] = None,
    ) -> LLMResponse:
        self._refuse_unaccepted_external()
        options: dict = {"temperature": 0.1}
        if self.num_ctx is not None:
            options["num_ctx"] = self.num_ctx
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": options,
        }
        if json_mode:
            body["format"] = "json"
        if think is not None:
            # Ollama 0.7+ supports `think` for thinking-capable models (Qwen 3
            # family, DeepSeek-R1). Pure-instruct models ignore it. We forward
            # only when the caller explicitly opts in/out so the wire format
            # stays minimal for the common case.
            body["think"] = think
        data = post_json(f"{self.endpoint}/api/chat", body, headers={}, timeout=self.timeout)
        text = (data.get("message") or {}).get("content", "")
        if not text:
            raise LLMError(f"Empty response from Ollama (model={self.model})")
        return LLMResponse(text=text, model=self.model, provider=self.name, raw=data)


# ==================== OPENAI-COMPAT ====================


class OpenAICompatProvider(LLMProvider):
    """Any OpenAI-compatible ``/v1/chat/completions`` endpoint.

    Supply ``--llm-endpoint http://host:port`` (with or without ``/v1``).
    API key via ``--llm-api-key`` or the ``OPENAI_API_KEY`` env var.
    """

    name = "openai-compat"

    def __init__(
        self,
        model: str,
        endpoint: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: int = 120,
        **_: object,
    ):
        if api_key:
            resolved_key = api_key
            source: Optional[str] = "flag"
        else:
            env_key = read_secret_env("OPENAI_API_KEY")
            resolved_key = env_key or None
            source = "env" if env_key else None
        super().__init__(
            model=model,
            endpoint=endpoint,
            api_key=resolved_key,
            timeout=timeout,
            api_key_source=source,
        )
        self._send_temperature = True
        self._send_json_mode = True

    def _resolve_url(self) -> str:
        if not self.endpoint:
            raise LLMError("openai-compat provider requires --llm-endpoint")
        return resolve_openai_url(self.endpoint, "chat/completions")

    def _models_url(self) -> str:
        return resolve_openai_url(
            self.endpoint.rstrip("/").removesuffix("/chat/completions"), "models"
        )

    def served_models(self) -> list[str]:
        """Model ids the endpoint lists; ``[]`` when it cannot be read."""
        req = Request(self._models_url())
        # An environment key reaches an external endpoint only after consent.
        if self.api_key and (
            self.api_key_source != "env"
            or not self.is_external_service
            or self.external_use_accepted
        ):
            req.add_header("Authorization", f"Bearer {self.api_key}")
        with urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        items = data.get("data") if isinstance(data, dict) else data
        return [str(m.get("id")) for m in (items or []) if isinstance(m, dict) and m.get("id")]

    def check_available(self) -> tuple[bool, str]:
        """Reachability probe; ``model="auto"`` is resolved here to the served model.

        A local server (vLLM, NInfer, LM Studio) serves one model at a time
        and its id changes whenever the operator swaps it; ``auto`` follows
        the swap instead of failing with ``model_not_found``.
        """
        if not self.endpoint:
            return False, "no --llm-endpoint configured"
        try:
            models = self.served_models()
        except (URLError, HTTPError, OSError, ValueError) as e:
            return False, redact_secrets(f"Cannot reach {self.endpoint}: {e}")
        if self.model == "auto":
            if not models:
                return False, redact_secrets(f"{self.endpoint} lists no models to pick from")
            self.model = models[0]
        elif models and self.model not in models:
            # A gateway may list only part of what it routes, or spell a model
            # differently (``llama3.1`` vs ``llama3.1:8b``); the request itself
            # is the authority, so this is advice, not a refusal.
            logger.warning(
                "model %r is not in the list served at %s (%s); continuing. "
                "Use --llm-model auto to follow the server.",
                self.model,
                redact_secrets(self.endpoint),
                ", ".join(models[:8]),
            )
        return True, "ok"

    def classify(
        self,
        system: str,
        user: str,
        json_mode: bool = True,
        think: Optional[bool] = None,
    ) -> LLMResponse:
        """``think=False`` sends ``reasoning_effort: "none"``.

        Reasoning models served through an OpenAI-compatible endpoint (Qwen 3.x
        on vLLM, NInfer, llama.cpp) think before answering, and their default
        effort can spend the whole completion budget on the reasoning channel
        and return an empty ``content`` — a 60-excerpt room proposal did
        exactly that at 8192 reasoning tokens. ``reasoning_effort`` is the
        OpenAI field for this and the servers above honor it; a server that
        rejects unknown fields with HTTP 400 gets one retry without it.

        OpenAI's reasoning models accept only the default ``temperature``. An
        HTTP 400 that names the field drops it and later calls on this provider
        skip it, so they do not repeat a request that would fail.

        ``json_mode`` asks for ``response_format: {"type": "json_object"}``.
        vLLM rejects that form and wants a JSON schema instead, so a 400 that
        names ``response_format`` drops the field for the retry and for later
        calls. Callers parse JSON out of the reply text either way, which makes
        the structured hint an optimization rather than a requirement.
        """
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if self._send_temperature:
            body["temperature"] = 0.1
        if json_mode and self._send_json_mode:
            body["response_format"] = {"type": "json_object"}
        if think is False:
            body["reasoning_effort"] = "none"
        self._refuse_unaccepted_external()
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = self._resolve_url()
        while True:
            try:
                data = post_json(url, body, headers=headers, timeout=self.timeout)
                break
            except LLMError as e:
                if "HTTP 400" not in str(e):
                    raise
                if "temperature" in body and "temperature" in str(e):
                    body.pop("temperature")
                    self._send_temperature = False
                elif "response_format" in body and "response_format" in str(e):
                    body.pop("response_format")
                    self._send_json_mode = False
                elif "reasoning_effort" in body:
                    body.pop("reasoning_effort")
                else:
                    raise
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"Unexpected response shape: {e}") from e
        if not text:
            reason = ""
            if isinstance(choice, dict) and choice.get("finish_reason") == "length":
                reason = (
                    " — the completion budget ran out (finish_reason=length); a reasoning "
                    "model likely spent it thinking. Pass think=False or lower the "
                    "model's reasoning effort."
                )
            raise LLMError(f"Empty response from {self.name} (model={self.model}){reason}")
        return LLMResponse(text=text, model=self.model, provider=self.name, raw=data)


# ==================== ANTHROPIC ====================


class AnthropicProvider(LLMProvider):
    """Anthropic Messages API.

    ``temperature`` is sent only when the caller sets it, because current
    Claude models reject the field with HTTP 400; older models that still
    accept it use the API default unless one is passed. ``max_tokens`` is the
    output budget; a room
    proposal over a large sample can need several thousand tokens of JSON,
    and an answer cut off at the budget raises instead of failing later as
    a JSON parse error.
    """

    name = "anthropic"
    DEFAULT_ENDPOINT = "https://api.anthropic.com"
    API_VERSION = "2023-06-01"
    DEFAULT_MAX_TOKENS = 8192

    def __init__(
        self,
        model: str,
        api_key: Optional[str] = None,
        endpoint: Optional[str] = None,
        timeout: int = 120,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **_: object,
    ):
        if api_key:
            resolved_key = api_key
            source: Optional[str] = "flag"
        else:
            env_key = read_secret_env("ANTHROPIC_API_KEY")
            resolved_key = env_key or None
            source = "env" if env_key else None
        super().__init__(
            model=model,
            endpoint=endpoint or self.DEFAULT_ENDPOINT,
            api_key=resolved_key,
            timeout=timeout,
            api_key_source=source,
        )
        self.max_tokens = int(max_tokens) if max_tokens else self.DEFAULT_MAX_TOKENS
        self.temperature = temperature

    def check_available(self) -> tuple[bool, str]:
        if not self.api_key:
            return False, "ANTHROPIC_API_KEY not set (use --llm-api-key or env)"
        # Don't probe — a live request would cost money. First real call will
        # surface auth errors if the key is invalid.
        return True, "ok"

    def classify(
        self,
        system: str,
        user: str,
        json_mode: bool = True,
        think: Optional[bool] = None,  # noqa: ARG002 — accepted for interface compat; Anthropic extended thinking is configured separately
    ) -> LLMResponse:
        if not self.api_key:
            raise LLMError("Anthropic provider requires ANTHROPIC_API_KEY env or --llm-api-key")
        self._refuse_unaccepted_external()
        sys_prompt = system
        if json_mode:
            sys_prompt += "\n\nRespond with valid JSON only, no prose."
        body: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": sys_prompt,
            "messages": [{"role": "user", "content": user}],
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        headers = {
            "X-API-Key": self.api_key,
            "anthropic-version": self.API_VERSION,
        }
        data = post_json(
            f"{self.endpoint}/v1/messages", body, headers=headers, timeout=self.timeout
        )
        try:
            text = "".join(
                b.get("text", "") for b in data.get("content", []) or [] if b.get("type") == "text"
            )
        except (AttributeError, TypeError) as e:
            raise LLMError(f"Unexpected response shape: {e}") from e
        if isinstance(data, dict) and data.get("stop_reason") == "max_tokens":
            raise LLMError(
                f"Anthropic response was cut off at max_tokens={self.max_tokens} "
                f"(model={self.model}); raise max_tokens or send a smaller request"
            )
        if not text:
            raise LLMError(f"Empty response from Anthropic (model={self.model})")
        return LLMResponse(text=text, model=self.model, provider=self.name, raw=data)


# ==================== FACTORY ====================


PROVIDERS: dict[str, type[LLMProvider]] = {
    "ollama": OllamaProvider,
    "openai-compat": OpenAICompatProvider,
    "anthropic": AnthropicProvider,
}


def get_provider(
    name: str,
    model: str,
    endpoint: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: int = 120,
    **provider_kwargs: object,
) -> LLMProvider:
    """Build a provider by name. Raises LLMError on unknown provider.

    Extra kwargs (e.g. num_ctx for Ollama) are forwarded to the provider's
    constructor; providers that don't recognize them ignore via **_.
    """
    cls = PROVIDERS.get(name)
    if cls is None:
        raise LLMError(f"Unknown provider '{name}'. Choices: {sorted(PROVIDERS.keys())}")
    return cls(model=model, endpoint=endpoint, api_key=api_key, timeout=timeout, **provider_kwargs)
