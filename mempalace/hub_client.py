"""Small authenticated client for forwarding JSON-RPC to a live Palace hub."""

from __future__ import annotations

import http.client
import io
import json
import logging
import os
import urllib.error
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from ._env import env_bool, env_str
from .stored_text import EXACT_WIRE_HEADER, dumps_internal
from .tool_capabilities import (
    READ_ONLY_ALLOWED_TOOLS,
    READ_ONLY_REFUSED_TOOLS,
    read_only_refusal,
)

logger = logging.getLogger(__name__)

HUB_FORWARD_ENV = "MEMPALACE_HUB_FORWARD"
MCP_READ_ONLY_ENV = "MEMPALACE_MCP_READ_ONLY"
HUB_PROXY_TIMEOUT_S = 600.0
HUB_HEALTH_TIMEOUT_S = 0.75
# Upper bound for the listener check that opens every forwarded request; the
# request itself then gets its own, longer timeout.
HUB_VERIFY_TIMEOUT_S = 30.0
# A hook-budgeted caller cannot wait the proxy's 600 s, but a palace write
# queues behind whatever the hub is already running, so this is long enough
# that a slow-but-live hub is not mistaken for a dead one.
HUB_TOOL_TIMEOUT_S = 120.0

# The tools that take a path on this machine, and the argument that holds it.
PATH_ARGUMENTS = {"mempalace_mine": "source", "mempalace_sync": "project_dir"}

# Every setting that changes what a hub search returns, as
# (MempalaceConfig attribute, env vars that override it, scope). The CLI keeps
# a search local while any of these env vars is set, and the hub's registered
# search fingerprint hashes the resolved values in scope, so a setting added
# here reaches both checks. Scope is None (always), ("backend", name), or
# ("embedding", model); a model prefixed with "!" means every other model. A
# scope value may also be a tuple of model names, all positive ("one of
# these") or all prefixed with "!" ("none of these").
SEARCH_SETTINGS = (
    ("collection_name", (), None),
    ("lang_explicit", ("MEMPALACE_LANG", "MEMPAL_LANG"), None),
    ("hybrid_rank_vector_weight", ("MEMPALACE_HYBRID_VECTOR_WEIGHT",), None),
    ("hybrid_rank_bm25_weight", ("MEMPALACE_HYBRID_BM25_WEIGHT",), None),
    ("hybrid_rank_fusion", ("MEMPALACE_HYBRID_FUSION",), None),
    (
        "embedding_api_key",
        ("MEMPALACE_EMBEDDING_API_KEY", "MEMPALACE_EMBEDDING_API_KEY_FILE"),
        ("embedding", ("openai-compat", "dashscope-multimodal")),
    ),
    (
        "embedding_api_model",
        ("MEMPALACE_EMBEDDING_API_MODEL",),
        ("embedding", ("openai-compat", "dashscope-multimodal")),
    ),
    (
        "embedding_api_url",
        ("MEMPALACE_EMBEDDING_API_URL",),
        ("embedding", ("openai-compat", "dashscope-multimodal")),
    ),
    (
        "dashscope_dimension",
        ("MEMPALACE_DASHSCOPE_DIMENSION",),
        ("embedding", "dashscope-multimodal"),
    ),
    (
        "embeddinggemma2_dimension",
        ("MEMPALACE_EMBEDDINGGEMMA2_DIMENSION",),
        ("embedding", "embeddinggemma2"),
    ),
    (
        "embeddinggemma2_modalities",
        ("MEMPALACE_EMBEDDINGGEMMA2_MODALITIES",),
        ("embedding", "embeddinggemma2"),
    ),
    (
        "embeddinggemma2_revision",
        ("MEMPALACE_EMBEDDINGGEMMA2_REVISION",),
        ("embedding", "embeddinggemma2"),
    ),
    (
        "embedding_device",
        ("MEMPALACE_EMBEDDING_DEVICE",),
        ("embedding", ("!openai-compat", "!dashscope-multimodal")),
    ),
    (
        "embedding_threads",
        ("MEMPALACE_EMBEDDING_THREADS",),
        ("embedding", ("!openai-compat", "!dashscope-multimodal")),
    ),
    (
        "qdrant_api_key",
        ("MEMPALACE_QDRANT_API_KEY", "MEMPALACE_QDRANT_API_KEY_FILE"),
        ("backend", "qdrant"),
    ),
    ("qdrant_namespace", ("MEMPALACE_QDRANT_NAMESPACE",), ("backend", "qdrant")),
    ("qdrant_timeout", ("MEMPALACE_QDRANT_TIMEOUT",), ("backend", "qdrant")),
    ("qdrant_url", ("MEMPALACE_QDRANT_URL",), ("backend", "qdrant")),
    ("milvus_consistency_level", ("MEMPALACE_MILVUS_CONSISTENCY_LEVEL",), ("backend", "milvus")),
    ("milvus_db_name", ("MEMPALACE_MILVUS_DB_NAME",), ("backend", "milvus")),
    ("milvus_namespace", ("MEMPALACE_MILVUS_NAMESPACE",), ("backend", "milvus")),
    (
        "milvus_token",
        ("MEMPALACE_MILVUS_TOKEN", "MEMPALACE_MILVUS_TOKEN_FILE"),
        ("backend", "milvus"),
    ),
    ("milvus_uri", ("MEMPALACE_MILVUS_URI",), ("backend", "milvus")),
    (
        "pgvector_dsn",
        ("MEMPALACE_PGVECTOR_DSN", "MEMPALACE_PGVECTOR_DSN_FILE"),
        ("backend", "pgvector"),
    ),
    ("pgvector_namespace", ("MEMPALACE_PGVECTOR_NAMESPACE",), ("backend", "pgvector")),
    (
        "pgvector_shared_namespace",
        ("MEMPALACE_PGVECTOR_SHARED_NAMESPACE",),
        ("backend", "pgvector"),
    ),
)

# Env vars that pick the backend or the embedder itself. The fingerprint hashes
# the resolved backend and model directly rather than through the table.
SEARCH_SELECTOR_ENV_VARS = (
    "MEMPALACE_BACKEND",
    "MEMPALACE_BACKEND_EXPLICIT",
    "MEMPALACE_EMBEDDING_MODEL",
)

SEARCH_OVERRIDE_ENV_VARS = SEARCH_SELECTOR_ENV_VARS + tuple(
    name for _attr, env_names, _scope in SEARCH_SETTINGS for name in env_names
)


# MCP tools whose results depend on the search settings above.
SEARCH_TOOL_NAMES = frozenset({"mempalace_search", "mempalace_check_duplicate"})


def search_settings_overridden(backend: str | None = None) -> bool:
    """Whether this process asks for search settings a hub may not be using.

    An explicit backend, or any env var in ``SEARCH_OVERRIDE_ENV_VARS``, means
    the caller chose settings itself; the hub searches with what it resolved
    when it started, so such a search stays local.
    """
    if backend:
        return True
    return any(env_str(name) for name in SEARCH_OVERRIDE_ENV_VARS)


def search_fingerprint_matches(info: Mapping, palace_path: str) -> bool:
    """Whether a hub's registered search fingerprint equals this process's.

    Resolving the fingerprint opens the palace package, so the light stdio
    proxy leaves this check to processes that load storage anyway.
    """
    from .config import MempalaceConfig

    current = MempalaceConfig(palace_path=palace_path).search_config_fingerprint
    return info.get("search_config_fingerprint") == current


def search_setting_in_scope(scope, backend: str, embedding_model: str) -> bool:
    """Whether a ``SEARCH_SETTINGS`` row applies to this backend and model."""
    if scope is None:
        return True
    kind, value = scope
    current = backend if kind == "backend" else embedding_model
    if isinstance(value, str):
        value = (value,)
    if all(item.startswith("!") for item in value):
        return current not in {item[1:] for item in value}
    return current in value


def forwarding_disabled() -> bool:
    """Whether ``MEMPALACE_HUB_FORWARD`` turns hub forwarding off."""
    return not env_bool(HUB_FORWARD_ENV, True)


def mcp_read_only_env() -> bool:
    """Whether ``MEMPALACE_MCP_READ_ONLY`` enables read-only MCP mode."""
    return env_bool(MCP_READ_ONLY_ENV, False)


def _rpc_error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def read_only_forward_refusal(request) -> dict | None:
    """JSON-RPC error owed locally before forwarding a request in read-only mode.

    Call only when read-only mode is active for this session. A live hub
    enforces its own mode, not this client's, so non-object requests,
    malformed ``tools/call`` envelopes, tools in ``READ_ONLY_REFUSED_TOOLS``,
    and unknown tools outside ``READ_ONLY_ALLOWED_TOOLS`` must be refused
    before anything is sent to the hub.
    """
    if not isinstance(request, Mapping):
        return _rpc_error(None, -32600, "Invalid Request")
    if request.get("method") != "tools/call":
        return None
    req_id = request.get("id")
    params = request.get("params")
    if not isinstance(params, Mapping) or "name" not in params:
        return _rpc_error(req_id, -32602, "Invalid params: 'name' is required for tools/call")
    name = params.get("name")
    arguments = params.get("arguments")
    if not isinstance(name, str) or not isinstance(arguments, (dict, type(None))):
        return _rpc_error(
            req_id,
            -32602,
            "Invalid params: 'name' must be a string and 'arguments' an object",
        )
    if name in READ_ONLY_REFUSED_TOOLS:
        return read_only_refusal(req_id, name)
    if name not in READ_ONLY_ALLOWED_TOOLS:
        return _rpc_error(req_id, -32601, f"Unknown tool: {name}")
    return None


def filter_read_only_tools_list(request, response):
    """Keep only ``READ_ONLY_ALLOWED_TOOLS`` in a forwarded ``tools/list`` reply."""
    if not isinstance(request, Mapping) or request.get("method") != "tools/list":
        return response
    if not isinstance(response, dict):
        return response
    result = response.get("result")
    if not isinstance(result, dict):
        return response
    tools = result.get("tools")
    if not isinstance(tools, list):
        return response
    filtered = [
        tool
        for tool in tools
        if isinstance(tool, Mapping) and tool.get("name") in READ_ONLY_ALLOWED_TOOLS
    ]
    return {**response, "result": {**result, "tools": filtered}}


def hub_request_headers() -> dict[str, str]:
    """Headers for a MemPalace process calling a hub's MCP endpoint.

    Asks for the exact text, stray source bytes included (see
    ``stored_text.dumps_internal``); the caller shows it to its own client
    the client's way.
    """
    return {"Content-Type": "application/json", EXACT_WIRE_HEADER: "1"}


# What a failed hub call can raise before or while the hub answers.
FORWARD_ERRORS = (
    urllib.error.URLError,
    OSError,
    TimeoutError,
    ValueError,
    http.client.HTTPException,
)


def sent_nothing(exc: BaseException) -> bool:
    """Whether the request was refused before any byte of it was sent."""
    return isinstance(exc, HubIdentityError)


def _with_callers_path(request):
    """``request`` with a relative path made absolute from this process's directory.

    The hub would resolve it in the directory it was started in. ``..`` stays in
    the path, so that the tool resolves it after a link as it does without a hub.
    """
    params = request.get("params") if isinstance(request, Mapping) else None
    if not isinstance(params, Mapping) or request.get("method") != "tools/call":
        return request
    name, arguments = params.get("name"), params.get("arguments")
    key = PATH_ARGUMENTS.get(name) if isinstance(name, str) else None
    value = arguments.get(key) if key and isinstance(arguments, Mapping) else None
    if not isinstance(value, str) or not value.strip():
        return request
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        path = str(Path.cwd() / path)
    return {**request, "params": {**params, "arguments": {**arguments, key: path}}}


def proxy_error_response(request: Mapping, base_url: str, exc: BaseException):
    """The JSON-RPC error for a request the hub may have run but did not answer.

    None for a notification, which is owed no response.
    """
    if request.get("id") is None:
        return None
    if getattr(exc, "code", None) == 401:
        # The auth gate refused it before dispatch: nothing ran.
        hint = (
            "The palace hub refused this client's bearer token. Local clients send "
            "the token stored under ~/.mempalace/server/; run as the user that "
            "started the hub, or set MEMPALACE_MCP_HTTP_TOKEN to the hub's token."
        )
    else:
        hint = (
            "The palace hub did not complete this request. Mutating tools "
            "are not replayed locally — the hub may still be executing the "
            "call. Check the hub process, then retry."
        )
    return {
        "jsonrpc": "2.0",
        "id": request.get("id"),
        "error": {
            "code": -32000,
            "message": f"palace hub proxy failed: {exc}",
            "data": {"hub": base_url, "hint": hint},
        },
    }


class HubIdentityError(ConnectionError):
    """The process at the recorded address did not prove it is the palace's hub.

    Raised before any credential or payload is sent. A ``ConnectionError``, so
    every caller treats it as a hub that is not there.
    """


class _Reply:
    """A fully read hub response, closed with its connection."""

    def __init__(self, status: int, headers, body: bytes):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HubClient:
    """The live hub serving one palace on this machine, and the way to call it.

    Every request first checks, on the connection it then uses, that the
    listener proves knowledge of the key in the hub's private serverinfo, so a
    process that took over the recorded port gets neither the token nor the
    payload. Every request carries the exact-wire header. The bearer token
    comes from the palace's local token candidates; a hub started with
    ``--no-token`` gets none.
    """

    def __init__(self, palace_path: str, info: Mapping):
        from . import server_registry

        self.palace_path = palace_path
        self.info = info
        self.base_url = server_registry.client_base_url(info)

    @classmethod
    def discover(cls, palace_path: str | None, *, include_self: bool = False) -> HubClient | None:
        """The hub serving ``palace_path``, unless forwarding is off or none is alive.

        A server process skips its own record so it never forwards to itself;
        the CLI, which is never the hub, passes ``include_self``.
        """
        if forwarding_disabled() or not palace_path:
            return None
        try:
            from . import server_registry

            info = server_registry.read_live_serverinfo(palace_path)
            if not info or (not include_self and info.get("pid") == os.getpid()):
                return None
            return cls(palace_path, info)
        except Exception:
            logger.debug("hub discovery failed", exc_info=True)
            return None

    @property
    def pid(self):
        return self.info.get("pid")

    @property
    def capabilities(self) -> list:
        return list(self.info.get("capabilities") or [])

    @property
    def read_only(self) -> bool:
        return bool(self.info.get("read_only"))

    def healthy(self, timeout: float = HUB_HEALTH_TIMEOUT_S) -> bool:
        """Whether the hub answers ``/healthz`` within ``timeout`` and proves who it is."""
        try:
            self._verified_connection(timeout).close()
            return True
        except HubIdentityError as exc:
            logger.warning("%s", exc)
            return False
        except (OSError, ValueError, http.client.HTTPException):
            return False

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        parts = urlsplit(self.base_url)
        if parts.scheme == "https":
            import ssl

            return http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=timeout, context=ssl.create_default_context()
            )
        return http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)

    def _verified_connection(self, timeout: float) -> http.client.HTTPConnection:
        """An open connection to the listener, after it proved it is this hub.

        The proof covers a fresh nonce and the exact address the connection
        reached, and the caller sends its request on this same connection, so
        nothing reaches a process that took the port or answers on another
        address the host name resolves to.
        """
        from . import server_registry

        key = self.info.get("listener_key")
        if not isinstance(key, str) or not key:
            raise HubIdentityError(
                f"the hub record for {self.base_url} has no listener key (an older MemPalace "
                "wrote it); restart `mempalace serve` so local clients can verify it"
            )
        conn = self._connection(timeout)
        try:
            try:
                server_registry.prove_listener(conn, key, "/healthz", headers=hub_request_headers())
            except server_registry.ListenerIdentityError as exc:
                raise HubIdentityError(
                    f"the process answering at {self.base_url} did not prove it is this "
                    f"palace's hub ({exc}); sending it nothing"
                ) from exc
            return conn
        except BaseException:
            conn.close()
            raise

    def post(self, request: Mapping, *, timeout: float = HUB_PROXY_TIMEOUT_S):
        """POST one JSON-RPC request to ``/mcp``; None for an empty body (a notification)."""
        body = dumps_internal(_with_callers_path(request)).encode("utf-8")
        with self._open(f"{self.base_url}/mcp", body, timeout) as response:
            raw = response.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def call_tool(self, name: str, arguments: Mapping, *, timeout: float = HUB_PROXY_TIMEOUT_S):
        """Run one MCP tool in the hub; the raw JSON-RPC response."""
        return self.post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": dict(arguments)},
            },
            timeout=timeout,
        )

    def _open(self, url: str, body: bytes, timeout: float):
        """Send one request to the verified hub, retrying only a pre-acceptance HTTP 401.

        At most two distinct local credentials exist. A 401 means the hub's
        authentication gate rejected the request before dispatch, so trying
        the second credential is safe even for mutating calls. Every other
        failure is raised at once and never replayed. A non-2xx reply raises
        ``urllib.error.HTTPError``, as ``urlopen`` did; no redirect is
        followed, so the token never travels past the verified hub.
        """
        from . import server_registry

        tokens = server_registry.load_server_tokens(self.palace_path) or ("",)
        path = urlsplit(url).path or "/"
        for index, token in enumerate(tokens):
            conn = self._verified_connection(min(timeout, HUB_VERIFY_TIMEOUT_S))
            try:
                conn.sock.settimeout(timeout)
                conn.request("POST", path, body=body, headers=self._headers(token))
                response = conn.getresponse()
                data = response.read()
            finally:
                conn.close()
            if response.status == 401 and index < len(tokens) - 1:
                continue
            if not 200 <= response.status < 300:
                raise urllib.error.HTTPError(
                    url, response.status, response.reason, response.headers, io.BytesIO(data)
                )
            return _Reply(response.status, response.headers, data)
        raise AssertionError("unreachable: the last token always returns or raises")

    @staticmethod
    def _headers(token: str) -> dict:
        headers = hub_request_headers()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers


def tool_result(payload: Mapping):
    """The JSON a ``tools/call`` response carries in its first text block.

    Raises KeyError, IndexError, TypeError or ValueError when it has none.
    """
    return json.loads(payload["result"]["content"][0]["text"])


def forward_tool_call(
    palace_path: str | None,
    tool_name: str,
    arguments: Mapping[str, object],
    *,
    timeout: float = HUB_TOOL_TIMEOUT_S,
) -> tuple[bool, dict | None]:
    """Run one MCP tool in the palace's live, writable hub.

    Returns ``(handled, result)``, and the first element is the whole contract:

    - ``(False, None)``: no writable hub is serving this palace, so the caller
      still has the write to do itself.
    - ``(True, result)``: the hub answered. ``result`` is the tool's own return
      value, a ``{"success": False, ...}`` refusal included.
    - ``(True, None)``: the hub accepted the request but did not answer in a
      shape this client can read. The write may have landed, so the caller must
      not repeat it.

    A live hub holds the palace writer lease for its lifetime, so once one is
    answering an in-process write would be refused anyway. A failure after the
    health probe therefore reports ``handled=True`` instead of inviting a retry
    that could file the same verbatim content twice. HTTP 401 is the exception:
    the hub's auth gate rejects it before dispatch, so the write is left to the
    caller.
    """
    hub = HubClient.discover(palace_path)
    if hub is None or hub.read_only or not hub.healthy():
        return False, None
    try:
        payload = hub.call_tool(tool_name, arguments, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 401:
            return False, None
        return True, {"success": False, "error": f"hub refused {tool_name} ({exc.code})"}
    except HubIdentityError as exc:
        # Raised before anything was sent, so the write is still the caller's.
        logger.warning("%s", exc)
        return False, None
    except Exception:
        logger.debug("hub tool call %s did not complete", tool_name, exc_info=True)
        return True, None
    if not isinstance(payload, dict):
        logger.debug("hub returned no usable %s response", tool_name)
        return True, None
    error = payload.get("error")
    if error:
        message = error.get("message") if isinstance(error, dict) else None
        return True, {"success": False, "error": message or "unknown error"}
    try:
        result = tool_result(payload)
    except (KeyError, IndexError, TypeError, ValueError):
        logger.debug("hub returned an unrecognized %s response", tool_name)
        return True, None
    if not isinstance(result, dict):
        logger.debug("hub returned a non-mapping %s result", tool_name)
        return True, None
    return True, result
