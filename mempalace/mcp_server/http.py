# Loaded into mempalace.mcp_server via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.mcp_server":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.mcp_server")


# Module-level constants for the HTTP transport.
# Defined here (not inside main()) so _serve_http() / _build_http_server()
# can reference them as free names without a NameError.
#
# ThreadingHTTPServer can run requests in parallel, but an exclusive lock
# around every JSON-RPC method made a slow palace search stall handshakes and
# every other reader. Protocol methods and independent stores bypass this
# lock; palace reads share it; palace writes take it exclusively.
class _RWLock:
    """Writer-preferring readers-writer lock that a long writer can yield."""

    def __init__(self):
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._writer_ident = None
        self._waiting_writers = 0
        self._waiting_readers = 0
        self._waiting_reader_tokens = set()
        self._readers_only_handoff = False
        self._readers_only_owed = set()
        # True while a yielding writer lets queued readers in (yield_write).
        self._handoff = False

    def acquire_read(self) -> None:
        with self._cond:
            # A unique ticket identifies each reader already waiting when a
            # CPU-only writer handoff begins; later arrivals must not satisfy
            # the promise made to the original waiters.
            ticket = object()
            self._waiting_reader_tokens.add(ticket)
            self._waiting_readers += 1
            try:
                while (
                    self._writer
                    or (self._waiting_writers and not self._handoff)
                    or (self._readers_only_handoff and ticket not in self._readers_only_owed)
                ):
                    self._cond.wait()
            finally:
                self._waiting_readers -= 1
                self._waiting_reader_tokens.discard(ticket)
                if self._handoff:
                    self._cond.notify_all()
            self._readers += 1
            if self._handoff:
                self._cond.notify_all()

    def try_acquire_read(self) -> bool:
        """Take the read side only if that needs no wait."""
        with self._cond:
            if (
                self._writer
                or self._readers_only_handoff
                or (self._waiting_writers and not self._handoff)
            ):
                return False
            self._readers += 1
            if self._handoff:
                self._cond.notify_all()
            return True

    def owns_write(self) -> bool:
        return self._writer and self._writer_ident == threading.get_ident()

    def release_read(self) -> None:
        with self._cond:
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire_write(self) -> None:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers or self._readers_only_handoff:
                    self._cond.wait()
                self._writer = True
                self._writer_ident = threading.get_ident()
            finally:
                self._waiting_writers -= 1

    def release_write(self) -> None:
        with self._cond:
            self._writer = False
            self._writer_ident = None
            self._cond.notify_all()

    def yield_write(self) -> bool:
        """Let the requests queued behind a held write lock run, then take it back.

        For a writer that works in steps, a mine between files. Plain writer
        preference would keep queued readers out while this writer asks for
        the lock again, so they are let in first; a queued writer takes its
        turn as usual. Returns False at once when nobody waits, or when the
        calling thread is not the one holding the write lock; True when other
        requests ran, so the caller knows backend handles it holds may have
        been closed under it.
        """
        with self._cond:
            if not self._writer or self._writer_ident != threading.get_ident():
                return False
            if not self._waiting_readers and not self._waiting_writers:
                return False
            self._writer = False
            self._writer_ident = None
            self._handoff = True
            self._cond.notify_all()
            try:
                # Until everything queued has had its turn: waiting readers
                # enter now, and a waiting writer counts as served once it has
                # taken the lock (its release wakes this loop again).
                while self._waiting_readers or self._waiting_writers:
                    self._cond.wait()
            finally:
                self._handoff = False
            self._waiting_writers += 1
            try:
                while self._writer or self._readers:
                    self._cond.wait()
                self._writer = True
                self._writer_ident = threading.get_ident()
            finally:
                self._waiting_writers -= 1
            return True

    def yield_to_waiting_readers(self) -> bool:
        """Serve readers already queued during a CPU-only writer section.

        Unlike yield_write(), no other writer may enter during this handoff:
        the source mine still owns its mutation transaction. Call only after
        materializing the relevant backend snapshot, when the current stage
        does not touch mutable backend handles.
        """
        with self._cond:
            if not self._writer or self._writer_ident != threading.get_ident():
                return False
            if not self._waiting_readers:
                return False

            # Freeze the exact queued readers owed a turn. A newly arriving
            # opportunistic reader cannot satisfy this obligation in place of
            # a reader already blocked when the mine yielded.
            owed = set(self._waiting_reader_tokens)
            self._readers_only_owed = owed
            self._readers_only_handoff = True
            self._handoff = True
            self._writer = False
            self._writer_ident = None
            self._waiting_writers += 1
            self._cond.notify_all()
            try:
                while not owed.isdisjoint(self._waiting_reader_tokens):
                    self._cond.wait()
                self._handoff = False
                while self._writer or self._readers:
                    self._cond.wait()
                self._writer = True
                self._writer_ident = threading.get_ident()
            finally:
                self._handoff = False
                self._readers_only_handoff = False
                self._readers_only_owed = set()
                self._waiting_writers -= 1
                self._cond.notify_all()
            return True

    def read_lock(self):
        lock = self

        class _Read:
            def __enter__(self):
                lock.acquire_read()
                return lock

            def __exit__(self, exc_type, exc, tb):
                lock.release_read()
                return False

        return _Read()

    def __enter__(self):
        self.acquire_write()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release_write()
        return False


_HTTP_REQUEST_LOCK = _RWLock()
# Taken before _HTTP_REQUEST_LOCK by a hub mine, so a second mine waits for the
# first as before even though the first yields the request lock between files.
# mempalace_reconnect takes it too (see _http_dispatch): a mine keeps the
# collection handles it opened across every yield, and reconnect closes them.
_HTTP_MINE_LOCK = threading.Lock()
# How long mempalace_reconnect waits for a running hub mine before refusing.
# Long enough to absorb a mine that is wrapping up; a mine can run for hours,
# and holding an MCP request open that long would time the client out with
# no explanation.
_HTTP_RECONNECT_MINE_WAIT_S = 10.0
# Lock-free, yielding, and embedding-release tools: see the flags in
# mempalace.tool_capabilities.
_HTTP_LOCK_FREE_TOOLS = _tool_capabilities.HTTP_LOCK_FREE_TOOLS
_HTTP_YIELDING_TOOLS = _tool_capabilities.HTTP_YIELDING_TOOLS
_HTTP_EMBEDDING_RELEASE_TOOLS = _tool_capabilities.HTTP_EMBEDDING_RELEASE_TOOLS
# Reserved before a request releases the request lock mid-embedding so
# ``mempalace_reconnect`` cannot close backend handles during that window.
# Reconnect acquires this before the request lock; embedding reacquires the
# request lock before releasing this one.
_HTTP_EMBEDDING_LIFECYCLE_LOCK = threading.Lock()
_http_embedding_lifecycle_tls = threading.local()
_http_embedding_release_tls = threading.local()
_HTTP_MAX_REQUEST_BYTES = 16 * 1024 * 1024
_HTTP_ACTIVE_CLIENT_WINDOW_S = 120.0

_HTTP_PROTOCOL_METHODS = frozenset({"initialize", "ping", "tools/list"})
_HTTP_LIGHT_MCP_PATH = "/mcp/light"
_HTTP_MCP_PATHS = ("/mcp", _HTTP_LIGHT_MCP_PATH)

# SSE stream limits (GET /logstream/stream). Each connected client holds one
# handler thread, so the cap is a thread-exhaustion guard, not a rate limit.
_SSE_MAX_CLIENTS_ENV = "MEMPALACE_SSE_MAX_CLIENTS"
_SSE_MAX_CLIENTS_DEFAULT = 8
_SSE_HEARTBEAT_S = 15.0
_SSE_POLL_BASE_S = 0.3
_SSE_POLL_JITTER_S = 0.4
_SSE_BATCH_LIMIT = 500
_HTTP_RECENT_CLIENT_LIMIT = 50
# Host literals that always denote this machine. Used both to decide whether a
# bind is loopback (skip the network-exposure warning) and to pin the Host
# header against DNS rebinding when serving on loopback.
_HTTP_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")
_HTTP_ALLOW_INSECURE_NO_TOKEN_ENV = "MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN"


def _resolve_tls_paths() -> tuple:
    """Resolve the TLS cert/key from --tls-cert/--tls-key or env, or (None, None).

    Flags take precedence over ``MEMPALACE_MCP_TLS_CERT`` / ``MEMPALACE_MCP_TLS_KEY``.
    Both must be given together; one without the other is a configuration error
    (raised here, before any bind, so it fails loudly at startup).
    """
    cert = (getattr(_args, "tls_cert", None) or env_str("MEMPALACE_MCP_TLS_CERT", "")).strip()
    key = (getattr(_args, "tls_key", None) or env_str("MEMPALACE_MCP_TLS_KEY", "")).strip()
    if bool(cert) != bool(key):
        raise ValueError("TLS requires both --tls-cert and --tls-key (or the matching env vars)")
    if not cert:
        return None, None
    for label, path in (("--tls-cert", cert), ("--tls-key", key)):
        if not os.path.isfile(path):
            raise ValueError(f"{label} file not found: {path!r}")
    return cert, key


def _wrap_tls(sock, cert: str, key: str):
    """Wrap a server socket in a TLS 1.2+ context. Raises on bad cert/key."""
    import ssl

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    return ctx.wrap_socket(sock, server_side=True)


def _http_is_loopback(host: str) -> bool:
    """Whether ``host`` binds only to this machine."""
    return (host or "").strip().lower() in _HTTP_LOOPBACK_HOSTS


_HTTP_EXTRA_ALLOWED_HOSTS_ENV = "MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS"


def _http_allowed_host_values(bind_host: str, port: int) -> set:
    """Host-header values accepted when Host pinning is enforced.

    DNS-rebinding defense: a browser tricked into POSTing to ``127.0.0.1`` by a
    malicious page still carries the *attacker's* domain in the ``Host`` header,
    so we pin ``Host`` to the loopback literals (and the bound host) with and
    without the port. Computed from the *actual* bound port so an ephemeral
    ``port=0`` bind (tests) still matches.

    ``MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS`` (comma-separated ``host`` or
    ``host:port`` values) extends the pin for the documented fronting-proxy
    pattern ("terminate TLS at a proxy"): a loopback-bound server behind
    ``tailscale serve``/nginx receives the *public* name in ``Host``, which
    the loopback pin would otherwise reject. Entries are matched exactly
    (lowercased); a bare hostname also matches ``host:<bound port>``.
    """
    names = set(_HTTP_LOOPBACK_HOSTS)
    if bind_host:
        names.add(bind_host.strip().lower())
    values = set()
    for name in names:
        values.add(name)
        values.add(f"{name}:{port}")
    for raw in env_list(_HTTP_EXTRA_ALLOWED_HOSTS_ENV):
        entry = raw.lower()
        values.add(entry)
        if ":" not in entry:
            values.add(f"{entry}:{port}")
    return values


def _http_origin_allowed(origin: str) -> bool:
    """Whether a browser ``Origin`` header may call the transport.

    Non-browser MCP clients omit ``Origin`` entirely (allowed). When an
    ``Origin`` *is* present it must be a loopback origin — this is what stops a
    page at ``https://evil.example`` from reaching a DNS-rebound localhost
    server and reading the palace.
    """
    from urllib.parse import urlparse

    try:
        host = (urlparse(origin).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _http_same_origins(scheme: str, port: int) -> set:
    """The exact origins of a loopback server's own pages, one per host spelling."""
    hosts = ("127.0.0.1", "localhost", "[::1]")
    return {f"{scheme}://{host}:{port}" for host in hosts}


# Headers a local proxy (tailscale serve, nginx, cloudflared) commonly adds when
# it relays traffic from elsewhere. Best effort only: a proxy that adds none, or
# a TCP forwarder, still makes the hub public, which is why forwarding one
# needs a token.
_HTTP_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-server",
    "x-original-host",
    "x-real-ip",
    "x-client-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "forwarded",
    "via",
)


def _http_proxied(headers) -> bool:
    for name in headers.keys():
        lowered = name.lower()
        if lowered in _HTTP_PROXY_HEADERS or lowered.startswith("tailscale-"):
            return True
    return False


def _http_loopback_address(value: str) -> bool:
    import ipaddress

    text = (value or "").strip().strip("[]")
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return text.lower() == "localhost"
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def _http_request_may_be_remote(handler) -> bool:
    """Whether this request may come from another machine.

    Every request to a hub other machines can reach (a network bind, or a
    loopback bind a proxy publishes) may: nothing a caller sends proves it is
    local, so none is trusted to loosen that. On a loopback-only hub a request
    still counts as remote when it carries proxy headers or its peer is not a
    loopback address, which catches a forwarder the operator did not declare.
    These signals only ever tighten. A raw TCP forwarder leaves no trace;
    listing allowed mine roots covers that case.
    """
    if getattr(handler.server, "network_reachable", True):
        return True
    if _http_proxied(handler.headers):
        return True
    peer = handler.client_address[0] if handler.client_address else ""
    return not _http_loopback_address(peer)


def _http_client_identity(handler) -> tuple[str, dict]:
    headers = handler.headers
    peer = handler.client_address[0] if handler.client_address else ""
    forwarded_for = (headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
    real_ip = (headers.get("X-Real-IP") or "").strip()
    tailnet_user = (headers.get("Tailscale-User-Login") or "").strip()
    user_agent = (headers.get("User-Agent") or "").strip()
    host_hdr = (headers.get("Host") or "").strip()
    peer_hint = forwarded_for or real_ip or peer
    basis = "|".join([peer_hint, tailnet_user, user_agent, host_hdr])
    client_id = hashlib.sha256(basis.encode("utf-8", "replace")).hexdigest()[:16]
    return client_id, {
        "client_id": client_id,
        "peer": peer,
        "peer_hint": peer_hint,
        "host": host_hdr,
        "user_agent": user_agent[:160],
        "tailscale_user": tailnet_user[:160],
    }


def _http_record_request(httpd, handler, status: int) -> None:
    now = time.time()
    now_iso = utc_now_iso()
    client_id, identity = _http_client_identity(handler)
    with httpd.stats_lock:
        httpd.request_count += 1
        httpd.status_counts[str(status)] = httpd.status_counts.get(str(status), 0) + 1
        entry = dict(httpd.recent_clients.get(client_id, identity))
        entry.update(identity)
        entry["last_seen"] = now_iso
        entry["last_seen_monotonic"] = now
        entry["request_count"] = int(entry.get("request_count", 0)) + 1
        entry["last_method"] = handler.command
        entry["last_path"] = urlparse(handler.path).path
        entry["last_status"] = status
        entry["authenticated"] = bool(
            httpd.auth_token
            and hmac.compare_digest(
                handler.headers.get("Authorization", ""), f"Bearer {httpd.auth_token}"
            )
        )
        httpd.recent_clients[client_id] = entry
        overflow = len(httpd.recent_clients) - _HTTP_RECENT_CLIENT_LIMIT
        if overflow > 0:
            oldest = sorted(
                httpd.recent_clients.items(),
                key=lambda item: item[1].get("last_seen_monotonic", 0.0),
            )
            for stale_id, _entry in oldest[:overflow]:
                httpd.recent_clients.pop(stale_id, None)


def _http_status_payload(httpd) -> dict:
    now = time.time()
    with httpd.stats_lock:
        recent = sorted(
            (dict(entry) for entry in httpd.recent_clients.values()),
            key=lambda entry: entry.get("last_seen_monotonic", 0.0),
            reverse=True,
        )
        request_count = httpd.request_count
        status_counts = dict(httpd.status_counts)

    active = []
    for entry in recent:
        last_seen_monotonic = entry.pop("last_seen_monotonic", 0.0)
        if now - last_seen_monotonic <= _HTTP_ACTIVE_CLIENT_WINDOW_S:
            active.append(dict(entry))

    writer = {
        "read_only": _READ_ONLY,
        "peer_writer_read_only": _MCP_WRITER_READ_ONLY,
        "peer_writer_lock_failed": _MCP_WRITER_LOCK_FAILED,
    }
    if _MCP_WRITER_LOCK_ERROR:
        writer["peer_writer_lock_error"] = _MCP_WRITER_LOCK_ERROR

    integrity = _sqlite_integrity_payload()
    palace_path = (
        os.path.abspath(os.path.expanduser(_config.palace_path)) if _config.palace_path else ""
    )
    return {
        # `ok` is None in the three cases the payload reports as an absent
        # verdict: a non-chroma backend, a chroma palace with no
        # database file yet, and a palace above the startup probe's
        # size limit. That is an absence, not a failure, and collapsing
        # it with bool() would report a freshly installed server as unhealthy.
        # A missing key is not one of those cases and still fails closed.
        "ok": integrity.get("ok", False) is not False,
        "server": {
            "name": "mempalace",
            "version": __version__,
            "transport": "http",
            "scheme": getattr(httpd, "scheme", "http"),
            "bind_host": httpd.bind_host,
            "port": httpd.server_address[1],
            "started_at": httpd.started_at,
            "uptime_seconds": round(time.monotonic() - httpd.started_monotonic, 3),
        },
        "palace": {
            "path_hash": hashlib.sha256(palace_path.encode("utf-8")).hexdigest()[:16]
            if _config.palace_path
            else "",
            "backend": _config.backend,
            "sqlite_integrity": integrity,
        },
        "writer": writer,
        "requests": {
            "total": request_count,
            "by_status": status_counts,
        },
        "clients": {
            "active_window_seconds": _HTTP_ACTIVE_CLIENT_WINDOW_S,
            "active": active,
            "recent": recent,
        },
    }


# A refusal sent before the request body is read leaves that body unread, and
# closing a socket that still holds unread data resets the connection on
# Windows. The reset can reach the client before the refusal does, so a client
# that sent the wrong token saw "connection aborted" instead of the 401 it
# acts on. Bodies up to this size are read and dropped before refusing.
_HTTP_DISCARD_LIMIT = 1024 * 1024


# How long a refusal of a body too large to read first keeps draining what the
# client already sent before the connection closes (see _http_linger).
_HTTP_LINGER_SECONDS = 1.0


def _http_declared_length(handler) -> int:
    try:
        return int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return 0


def _http_discard_body(handler) -> bool:
    """Read and drop a modest request body so the refusal reaches the client.

    False when the body is too large to read first; the caller then lingers
    after replying (see _http_linger).
    """
    remaining = _http_declared_length(handler)
    if remaining <= 0:
        return True
    if remaining > _HTTP_DISCARD_LIMIT:
        return False
    try:
        while remaining > 0:
            chunk = handler.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)
    except OSError:
        pass
    return True


def _http_linger(handler) -> None:
    """After refusing a body too large to read: stop sending, drain briefly.

    Closing at once would reset the connection over the bytes the client has
    already sent, and the reset can overtake the reply. Shutting down the
    sending side and reading for a bounded time lets the reply arrive first.
    """
    import socket

    handler.close_connection = True
    sock = handler.connection
    try:
        handler.wfile.flush()
        sock.shutdown(socket.SHUT_WR)
        sock.settimeout(_HTTP_LINGER_SECONDS)
        drained = 0
        while drained < _HTTP_DISCARD_LIMIT:
            chunk = sock.recv(64 * 1024)
            if not chunk:
                break
            drained += len(chunk)
    except OSError:
        pass


def _http_refuse(handler, code: int, *args) -> None:
    """``send_error`` without the unread body resetting the reply away."""
    read_first = _http_discard_body(handler)
    handler.send_error(code, *args)
    if not read_first:
        _http_linger(handler)


def _http_request_rejected(handler, require_auth: bool) -> bool:
    """Enforce HTTP Host/Origin/auth policy before dispatching a request."""
    srv = handler.server
    if srv.enforce_host_pin:
        host_hdr = (handler.headers.get("Host") or "").strip().lower()
        if host_hdr not in srv.allowed_hosts:
            logger.warning("HTTP request rejected: Host %r not allowed", host_hdr)
            _http_refuse(handler, 403, "Forbidden")
            return True
    origin = handler.headers.get("Origin")
    if getattr(srv, "local_only_tokenless", False):
        if _http_proxied(handler.headers):
            logger.warning("HTTP request rejected: proxied request to a hub without a token")
            _http_refuse(
                handler,
                403,
                "Forbidden",
                "Proxied access needs a token: set MEMPALACE_MCP_HTTP_TOKEN",
            )
            return True
        # Browsers label every request; a cross-site <img> or <script> sends no
        # Origin but does send this, so it can't hold a stream slot.
        fetch_site = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site not in ("", "same-origin", "none"):
            logger.warning("HTTP request rejected: Sec-Fetch-Site %r", fetch_site)
            _http_refuse(handler, 403, "Forbidden")
            return True
        allowed = origin is None or origin.strip().lower().rstrip("/") in srv.same_origins
    else:
        allowed = not origin or _http_origin_allowed(origin)
    if not allowed:
        logger.warning("HTTP request rejected: cross-origin %r", origin)
        _http_refuse(handler, 403, "Forbidden")
        return True
    if require_auth and getattr(srv, "grants", None) is not None:
        identity = srv.resolver.resolve(handler.headers)
        if identity is None:
            handler.send_error(401, "Unauthorized")
            return True
        handler.acl_scope = srv.grants.scope_for(identity)
        path = urlparse(handler.path).path
        # /mcp/light resolves wing names before call_tool sees the request.
        admin_only = path in ("/statusz", "/logstream/stream", _HTTP_LIGHT_MCP_PATH) or (
            path.startswith("/sync/")
        )
        if admin_only and handler.acl_scope.kind != "admin":
            handler.send_error(403, "Forbidden")
            return True
        return False
    if require_auth and srv.auth_token:
        provided = handler.headers.get("Authorization", "")
        if not hmac.compare_digest(provided, f"Bearer {srv.auth_token}"):
            logger.warning("HTTP request rejected: missing/invalid bearer token")
            _http_refuse(handler, 401, "Unauthorized")
            return True
    return False


def _sse_max_clients() -> int:
    return max(0, env_int(_SSE_MAX_CLIENTS_ENV, _SSE_MAX_CLIENTS_DEFAULT))


# A palace tool call that spends at or above this long inside its handler
# earns a WARNING line, distinct from its INFO line, so a slow call stands out
# in the file stream. Parsed like MEMPALACE_MCP_WRITE_STALL_WARN_SECS (see
# protocol.py); 0 disables the warning entirely.
_HTTP_SLOW_CALL_WARN_ENV = "MEMPALACE_SLOW_CALL_WARN_SECS"
_HTTP_SLOW_CALL_WARN_DEFAULT = 20.0


def _http_slow_call_warn_secs() -> float:
    """Seconds at or above which a palace call is also logged as ``SLOW CALL``.

    Parsed the same way as ``MEMPALACE_MCP_WRITE_STALL_WARN_SECS`` (see
    ``protocol.py``); ``0`` disables the warning entirely.
    """
    return _write_stall_secs(_HTTP_SLOW_CALL_WARN_ENV, _HTTP_SLOW_CALL_WARN_DEFAULT)


@contextlib.contextmanager
def _http_call_timing(tool_name, mode: str, locks: tuple = ()):
    """Time one locked palace tool call and log a single line for it.

    ``locks`` is the tuple of context managers the caller would otherwise enter
    around the handler — timed *inside* this block so the wait is the time spent
    queued for the dispatch lock and the run is the handler's own time. Timing
    them together (wrapping the whole locked region from outside) would report
    the queue wait as part of the run, which is exactly the distinction the line
    exists to make: with the writer-preferring dispatch lock a call that queued
    behind a long writer is otherwise indistinguishable from a slow one.

    Emits one ``CALL <tool> <read|write> wait=<ms> run=<ms> <ok|error>`` line at
    INFO, and the same line at WARNING as ``SLOW CALL`` once either half reaches
    ``MEMPALACE_SLOW_CALL_WARN_SECS``. A raised handler still gets its line —
    with ``error`` — before the exception propagates, so a failing call is
    visible in the file rather than only as a transport-level 500.

    The lock is released before the line is logged: a logging failure must never
    be able to hold it, and the run measurement should not include the release.
    Logging never raises; a diagnostic must not be able to fail the tool call it
    describes.
    """
    warn_secs = _http_slow_call_warn_secs()
    started = time.monotonic()
    locked_at = ended = started
    outcome = "ok"
    try:
        with contextlib.ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            locked_at = time.monotonic()
            try:
                yield
            except BaseException:
                outcome = "error"
                raise
            finally:
                ended = time.monotonic()
    finally:
        # Outside the ExitStack, so the dispatch lock is already released: a
        # logging failure must never hold it, and the run must not include the
        # release. A failure while *taking* a lock leaves wait at 0ms, which
        # says the call never ran rather than inventing a queue time for it.
        wait_ms = int((locked_at - started) * 1000)
        run_ms = int((ended - locked_at) * 1000)
        try:
            slow = warn_secs > 0 and max(wait_ms, run_ms) >= warn_secs * 1000
            logger.log(
                logging.WARNING if slow else logging.INFO,
                "%sCALL %s %s wait=%dms run=%dms %s",
                "SLOW " if slow else "",
                tool_name,
                mode,
                wait_ms,
                run_ms,
                outcome,
            )
        except Exception:  # pragma: no cover - logging must never fail a call
            logger.debug("call timing log failed", exc_info=True)


@contextlib.contextmanager
def _http_embedding_lifecycle():
    """Hold the embedding lifecycle lock. Reentrant on this thread.

    HTTP dispatch for reconnect acquires this before the request lock. The
    reconnect tool acquires it again, and that nested enter is a no-op, so
    stdio (which has no dispatch wrapper) still waits out an embedding window.
    """
    if getattr(_http_embedding_lifecycle_tls, "held", False):
        yield
        return
    _HTTP_EMBEDDING_LIFECYCLE_LOCK.acquire()
    _http_embedding_lifecycle_tls.held = True
    try:
        yield
    finally:
        _http_embedding_lifecycle_tls.held = False
        _HTTP_EMBEDDING_LIFECYCLE_LOCK.release()


def _call_arguments(request):
    if not isinstance(request, dict):
        return None
    params = request.get("params")
    if not isinstance(params, dict):
        return None
    arguments = params.get("arguments")
    return arguments if isinstance(arguments, dict) else None


def _embedding_release_mode(tool_name, request, access):
    """Return ``access`` when this call may drop the request lock around inference.

    ``mempalace_search(cli_compatible=True)`` holds the CLI capture lock across
    its embed. Dropping the request lock there lets a second search keep a read
    lease while waiting for that capture lock, and a queued writer then stops
    the first search from taking its lease back.
    """
    if tool_name not in _HTTP_EMBEDDING_RELEASE_TOOLS:
        return None
    if tool_name == "mempalace_search":
        arguments = _call_arguments(request)
        if arguments and arguments.get("cli_compatible"):
            return None
    return access


@contextlib.contextmanager
def _http_release_request_lock_for_embedding(mode: str):
    """Release the held request lock only around embedding inference.

    ``mode`` is ``"read"`` or ``"write"`` and must match how ``_http_dispatch``
    acquired ``_HTTP_REQUEST_LOCK`` for this request. Nested embedding calls
    on the same thread do not double-release.

    Reserve lifecycle protection before dropping the request lease. If it is
    already held, keep the request lease through inference: its owner may be
    a reconnect waiting for this lease, so waiting here would deadlock. On
    the responsive path the lease is taken back before lifecycle is dropped.
    """
    depth = getattr(_http_embedding_release_tls, "depth", 0)
    _http_embedding_release_tls.depth = depth + 1
    try:
        if depth > 0:
            yield
            return
        if not _HTTP_EMBEDDING_LIFECYCLE_LOCK.acquire(blocking=False):
            yield
            return
        try:
            if mode == "read":
                _HTTP_REQUEST_LOCK.release_read()
            else:
                _HTTP_REQUEST_LOCK.release_write()
            try:
                yield
            finally:
                # Reacquire even when inference raises, before reconnect can
                # obtain lifecycle protection and close the captured handle.
                if mode == "read":
                    _HTTP_REQUEST_LOCK.acquire_read()
                else:
                    _HTTP_REQUEST_LOCK.acquire_write()
        finally:
            _HTTP_EMBEDDING_LIFECYCLE_LOCK.release()
    finally:
        _http_embedding_release_tls.depth = depth


@contextlib.contextmanager
def _http_embedding_release_installed(mode: str):
    """Install this thread's embedding-section hook for one dispatch."""
    from ..embedding import set_embedding_section_hook

    set_embedding_section_hook(lambda: _http_release_request_lock_for_embedding(mode))
    try:
        yield
    finally:
        set_embedding_section_hook(None)


def _http_reconnect_refused_during_mine(request):
    """Tool result for a reconnect that found a hub mine still running."""
    req_id = request.get("id")
    if req_id is None:
        return None
    payload = {
        "success": False,
        "error": (
            "a mine is running on this hub; reconnect closes the backend handles "
            f"that mine is writing through, so it was not run (waited "
            f"{_HTTP_RECONNECT_MINE_WAIT_S:g}s)"
        ),
        "error_class": "MineInProgress",
        "hint": "Retry mempalace_reconnect after the mine finishes.",
    }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}]
        },
    }


def _http_dispatch(request):
    """Dispatch one JSON-RPC request with the transport's locking policy.

    Protocol methods and independent stores are lock-free. Palace reads share
    the lock; palace writes take it exclusively. Unclassified tools fail
    closed onto the exclusive side.
    """
    # Same envelope trap as handle_request, on a dispatcher added after it: the
    # `or ""` fallback only rescues falsy values, so a truthy non-string method
    # reached .startswith() below and raised out of the handler thread.
    method, _ = _normalize_envelope(request) if isinstance(request, dict) else ("", {})
    if method in _HTTP_PROTOCOL_METHODS or method.startswith("notifications/"):
        return handle_request(request)
    tool_name = None
    if method == "tools/call" and isinstance(request.get("params"), dict):
        tool_name = request["params"].get("name")
    if not isinstance(tool_name, str):
        return handle_request(request)
    if tool_name in _HTTP_LOCK_FREE_TOOLS or _acl.denies_tool(tool_name):
        return handle_request(request)
    if _tool_capabilities.classify_tool(tool_name) == "read":
        release_mode = _embedding_release_mode(tool_name, request, "read")
        if release_mode:
            with _http_call_timing(tool_name, "read", (_HTTP_REQUEST_LOCK.read_lock(),)):
                with _http_embedding_release_installed(release_mode):
                    return handle_request(request)
        with _http_call_timing(tool_name, "read", (_HTTP_REQUEST_LOCK.read_lock(),)):
            return handle_request(request)
    if tool_name in _HTTP_YIELDING_TOOLS:
        # A mine held the exclusive lock for its whole run, so every other
        # palace request, status included, waited for all of it. It still runs
        # exclusively, but hands the lock to waiting requests between files.
        from ..palace import mine_yield_hook

        locks = (
            _HTTP_MINE_LOCK,
            _HTTP_REQUEST_LOCK,
            mine_yield_hook(
                _HTTP_REQUEST_LOCK.yield_write,
                readers_fn=_HTTP_REQUEST_LOCK.yield_to_waiting_readers,
            ),
        )
        with _http_call_timing(tool_name, "write", locks):
            return handle_request(request)
    if tool_name == "mempalace_reconnect":
        # A mine hands the request lock to queued requests between files but
        # keeps the collection handles it opened at the start. Reconnect closes
        # every backend handle, so letting it into that handoff left the mine
        # writing through closed handles for the rest of its files. Take the
        # mine lock first. Lock order is mine -> lifecycle -> request, the mine
        # path's mine -> request with lifecycle between; nothing that holds
        # lifecycle or the request lock ever waits for the mine lock.
        #
        # Lifecycle before the request lease. An in-flight embed holds the
        # lifecycle lock across the window where it does not hold the lease,
        # and takes the lease back before releasing lifecycle.
        if not _HTTP_MINE_LOCK.acquire(timeout=_HTTP_RECONNECT_MINE_WAIT_S):
            return _http_reconnect_refused_during_mine(request)
        try:
            with _http_embedding_lifecycle(), _HTTP_REQUEST_LOCK:
                return handle_request(request)
        finally:
            _HTTP_MINE_LOCK.release()
    release_mode = _embedding_release_mode(tool_name, request, "write")
    if release_mode:
        with _http_call_timing(tool_name, "write", (_HTTP_REQUEST_LOCK,)):
            with _http_embedding_release_installed(release_mode):
                return handle_request(request)
    with _http_call_timing(tool_name, "write", (_HTTP_REQUEST_LOCK,)):
        return handle_request(request)


def _http_dispatch_light(request):
    """Dispatch the lightweight catalog through the same locks and guards as /mcp."""
    from ..mcp_light_server import _dispatch_light_request

    return _dispatch_light_request(request, _http_dispatch, read_lock=_HTTP_REQUEST_LOCK.read_lock)


def _http_mcp_method_not_allowed(handler) -> None:
    """Answer a non-POST request to an MCP endpoint with 405 ``Allow: POST``.

    Both endpoints reply to POST with JSON and offer no SSE stream and no
    sessions. Streamable HTTP asks for 405 on GET from such a server, and
    permits 405 on DELETE from a server that does not let clients end a
    session. Auth runs first, so an anonymous caller learns nothing more
    than it would from a POST.
    """
    if not handler._request_rejected(require_auth=True):
        handler._record_request(405)
        handler.send_response(405)
        handler.send_header("Allow", "POST")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        handler.close_connection = True


def _http_handle_delete(handler) -> None:
    """Route DELETE: no sessions to end, so 405 on the MCP endpoints instead
    of the stdlib's 501, which clients read as an unsupported transport."""
    if urlparse(handler.path).path in _HTTP_MCP_PATHS:
        _http_mcp_method_not_allowed(handler)
    elif not handler._request_rejected(require_auth=False):
        handler.send_error(404, "Not Found")


def _http_send_bytes(
    handler,
    status: int,
    body: bytes,
    content_type: str,
    *,
    headers: dict | None = None,
    keep_alive: bool = False,
) -> None:
    handler._record_request(status)
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    if not keep_alive:
        handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)
    handler.close_connection = not keep_alive


def _http_send_healthz(handler, query: str) -> None:
    """``ok``, plus proof that this process is the hub its serverinfo names.

    A local client sends ``?nonce=`` and checks the proof before it sends a
    credential on the same connection, so the reply keeps the connection open.
    """
    from urllib.parse import parse_qs

    from .. import server_registry

    nonce = (parse_qs(query).get("nonce") or [""])[0]
    key = getattr(handler.server, "listener_key", None)
    if not (key and server_registry.valid_listener_nonce(nonce)):
        handler._send_bytes(200, b"ok\n", "text/plain; charset=utf-8")
        return
    proof = server_registry.listener_proof(key, nonce, handler.connection.getsockname())
    handler._send_bytes(
        200,
        b"ok\n",
        "text/plain; charset=utf-8",
        headers={server_registry.LISTENER_PROOF_HEADER: proof},
        keep_alive=True,
    )


def _http_handle_get(handler) -> None:
    """Route GET requests. Module-level (like the other _http_* helpers) to
    keep _build_http_server under the C901 complexity ceiling.

    /healthz is the only credential-free route (liveness probes); everything
    else follows the bearer policy because it exposes palace/ops metadata.
    """
    parsed = urlparse(handler.path)
    path = parsed.path
    if path == "/healthz":
        if not handler._request_rejected(require_auth=False):
            _http_send_healthz(handler, parsed.query)
        return
    if path == "/statusz":
        if not handler._request_rejected(require_auth=True):
            handler._send_json(200, handler._status_payload())
        return
    if path in _HTTP_MCP_PATHS:
        _http_mcp_method_not_allowed(handler)
        return
    if path == "/logstream/stream":
        # Events and artifacts expose work metadata and patch contents;
        # the stream always follows the bearer policy.
        if not handler._request_rejected(require_auth=True):
            _http_serve_logstream_stream(handler)
        return
    if path.startswith("/sync/"):
        if handler._request_rejected(require_auth=True):
            return
        if not _http_serve_sync(handler, path):
            handler.send_error(404, "Not Found")
        return
    if handler._request_rejected(require_auth=False):
        return
    handler.send_error(404, "Not Found")


def _http_serve_sync(handler, path: str) -> bool:
    """RFC 004 step 0: pull-based anti-entropy endpoints for peer replicas.

    GET /sync/version_vector           → {replica_id, version_vector}
    GET /sync/ops?origin=&after=&limit → {origin, events, count} (author order)
    GET /sync/artifact?id=             → {artifact} (exact content + sha256)

    Bearer policy enforced by the caller; served lock-free like all
    logstream traffic. Returns False when the path is not a sync route.
    """
    from urllib.parse import parse_qsl

    query = dict(parse_qsl(urlparse(handler.path).query))

    def send(status: int, payload: dict) -> None:
        # Peers replicate what they read here, so stray bytes travel exact.
        handler._send_json(status, payload, exact=True)

    try:
        if path == "/sync/version_vector":
            send(
                200,
                {
                    "replica_id": _call_logstream(lambda ls: ls.replica_id),
                    "version_vector": _call_logstream(lambda ls: ls.version_vector()),
                    # Node-profile advertisement (additive): our own
                    # self-description plus every profile we can relay, so
                    # carriers propagate profiles for transitively-known
                    # origins. Old peers ignore these fields.
                    "profile": _node_profile(),
                    "profiles": _known_profiles_snapshot(),
                },
            )
            return True
        if path == "/sync/ops":
            origin = query.get("origin") or ""
            after = int(query.get("after", "0") or 0)
            limit = int(query.get("limit", "500") or 500)
            events = _call_logstream(lambda ls: ls.list_ops(origin, after_seq=after, limit=limit))
            send(200, {"origin": origin, "events": events, "count": len(events)})
            return True
        if path == "/sync/artifact":
            artifact_id = query.get("id") or ""
            artifact = _call_logstream(lambda ls: ls.get_artifact(artifact_id))
            if artifact is None:
                send(404, {"error": f"artifact {artifact_id!r} not found"})
            else:
                send(200, {"artifact": artifact})
            return True
        if path == "/sync/peers":
            send(200, _mesh_peers_payload())
            return True
    except (ValueError, TypeError) as exc:
        send(400, {"error": str(exc)})
        return True
    return False


# Estate data (RFC 004 A.1): what the mesh looks like from THIS replica.
# Written by the sync loop after every round, read by /sync/peers. Values
# are whole-entry replacements under the GIL, so readers never see a
# half-updated peer record.
_MESH_STATE_LOCK = threading.RLock()
_PEER_SYNC_STATE: dict = {}

# Node profiles learned from peers (their self-descriptions, relayed
# transitively), keyed by replica_id. LWW by advertised_at. The estate
# renders roles/accelerator/counts from these instead of UI guesses.
_KNOWN_PROFILES: dict = {}

# Self profile is recomputed at most every TTL seconds — peers request it
# every sync round and the drawer count / provider probe should not run
# per request.
_NODE_PROFILE_TTL_S = 60.0
_node_profile_cache: dict = {}

_ACCELERATOR_NAMES = {"cuda": "CUDA", "dml": "DirectML", "coreml": "CoreML", "cpu": "CPU"}


_last_profile_drawer_count = None


def _drawer_count_for_profile():
    """Drawer count for the node profile.

    ``_get_collection`` writes the process-wide collection cache, so the count
    needs the request lock's read side. Lock-free routes (/sync/version_vector,
    mempalace_mesh_peers) call this and must not queue behind a write, so when
    the read side is not free at once they get the last count taken.
    """
    global _last_profile_drawer_count
    lock = _HTTP_REQUEST_LOCK
    owned = lock.owns_write()
    if not owned and not lock.try_acquire_read():
        return _last_profile_drawer_count
    try:
        col = _get_collection(create=False)
        _last_profile_drawer_count = None if col is None else col.count()
    finally:
        if not owned:
            lock.release_read()
    return _last_profile_drawer_count


def _node_profile() -> dict:
    """This node's self-described profile — every field is pure derivation
    (palace presence, logstream authorship, resolved onnxruntime provider),
    never configuration, so the estate can render truth without guesses."""
    import platform

    cached = _node_profile_cache.get("profile")
    if cached and time.monotonic() - _node_profile_cache.get("at", 0) < _NODE_PROFILE_TTL_S:
        return cached

    roles = []
    drawers = None
    try:
        drawers = _drawer_count_for_profile()
        if drawers is not None:
            roles.append("replica")
    except Exception:
        logger.debug("node profile: drawer count unavailable", exc_info=True)
    try:
        authored = _call_logstream(lambda ls: ls.version_vector().get(ls.replica_id, 0))
        if authored:
            roles.append("agents")
    except Exception:
        logger.debug("node profile: logstream authorship unavailable", exc_info=True)
    accelerator = None
    try:
        from ..embedding import current_model_name, describe_device

        device = getattr(_config, "embedding_device", None) or "auto"
        model = getattr(_config, "embedding_model", None)
        # A mesh profile advertises compute capabilities, not endpoint URLs
        # that may contain credentials or private hostnames.
        effective = "openai-compat" if model == "openai-compat" else describe_device(device, model)
        accelerator = {
            "provider": _ACCELERATOR_NAMES.get(effective, effective),
            "embedder": current_model_name(),
        }
        roles.append("compute")
    except Exception:
        logger.debug("node profile: embedder resolution unavailable", exc_info=True)

    profile = {
        "roles": roles,
        "accelerator": accelerator,
        "drawers": drawers,
        "hardware": platform.platform(),
        "advertised_at": utc_now_z(),
    }
    _node_profile_cache["profile"] = profile
    _node_profile_cache["at"] = time.monotonic()
    return profile


def _merge_known_profiles(profiles: dict) -> None:
    """Fold relayed profiles in, last-writer-wins by advertised_at."""
    if not isinstance(profiles, dict):
        return
    with _MESH_STATE_LOCK:
        for origin, profile in profiles.items():
            if not isinstance(origin, str) or not isinstance(profile, dict):
                continue
            prior = _KNOWN_PROFILES.get(origin)
            if prior and (prior.get("advertised_at") or "") >= (profile.get("advertised_at") or ""):
                continue
            _KNOWN_PROFILES[origin] = profile


def _known_profiles_snapshot(published: dict = None) -> dict:
    """Every origin profile this node can vouch for having seen.

    Published profiles first (the hub's, when this process is not the one
    syncing), then any learned in this process, then our own fresh
    self-profile last so it always wins for self.
    """
    if published is None:
        published = _published_mesh_state()
    with _MESH_STATE_LOCK:
        learned = dict(_KNOWN_PROFILES)
    snapshot = dict(published.get("profiles") or {})
    snapshot.update(learned)
    try:
        snapshot[_call_logstream(lambda ls: ls.replica_id)] = _node_profile()
    except Exception:
        logger.debug("node profile: self profile unavailable", exc_info=True)
    return snapshot


def _publish_mesh_state(palace_path: str) -> None:
    """Write this process's estate where other local processes can read it.

    The sync loop runs only in the HTTP transport, so without this the stdio
    MCP servers agents connect through answer ``mempalace_mesh_peers`` from a
    permanently empty ``_PEER_SYNC_STATE`` -- peers with a name and a url and
    nothing else, and ``origin_profiles`` holding only this node. Never fatal:
    a publish failure costs other processes their estate view, not this
    process's convergence.
    """
    from .. import server_registry

    try:
        with _MESH_STATE_LOCK:
            peers = dict(_PEER_SYNC_STATE)
            profiles = dict(_KNOWN_PROFILES)
        server_registry.write_mesh_state(
            palace_path,
            peers=peers,
            profiles=profiles,
        )
    except Exception:
        logger.debug("mesh state publish failed", exc_info=True)


def _published_mesh_state() -> dict:
    """Read the estate published by this palace's hub, if any."""
    from .. import server_registry

    palace_path = getattr(_config, "palace_path", None)
    if not palace_path:
        return {"peers": {}, "profiles": {}, "written_at": None, "writer_alive": False}
    try:
        return server_registry.read_mesh_state(palace_path)
    except Exception:
        logger.debug("mesh state read failed", exc_info=True)
        return {"peers": {}, "profiles": {}, "written_at": None, "writer_alive": False}


def _record_peer_sync(stats: dict) -> None:
    """Fold one peer's round outcome into the estate state."""
    name = stats.get("peer_name") or stats.get("peer_url") or "?"
    now = utc_now_z()
    with _MESH_STATE_LOCK:
        _record_peer_sync_locked(stats, name, now)


def _record_peer_sync_locked(stats: dict, name: str, now: str) -> None:
    prior = _PEER_SYNC_STATE.get(name) or {}
    if stats.get("error"):
        entry = {
            "url": stats.get("peer_url") or prior.get("url"),
            "replica_id": prior.get("replica_id"),
            "reachable": False,
            "last_error": stats["error"],
            "last_error_at": now,
            "last_success_at": prior.get("last_success_at"),
            "remote_version_vector": prior.get("remote_version_vector"),
            # Unreachable peers keep their last advertised profile — the
            # estate renders "last seen as", never a blank node.
            "profile": prior.get("profile"),
        }
    else:
        entry = {
            "url": stats.get("peer_url"),
            "replica_id": stats.get("peer_replica"),
            "reachable": True,
            "last_error": None,
            "last_error_at": prior.get("last_error_at"),
            "last_success_at": now,
            "last_pulled_events": stats.get("pulled_events", 0),
            "last_pulled_artifacts": stats.get("pulled_artifacts", 0),
            "remote_version_vector": stats.get("remote_version_vector") or {},
            "profile": stats.get("remote_profile") or prior.get("profile"),
        }
        _merge_known_profiles(stats.get("remote_profiles") or {})
        if stats.get("remote_profile") and stats.get("peer_replica"):
            _merge_known_profiles({stats["peer_replica"]: stats["remote_profile"]})
    _PEER_SYNC_STATE[name] = entry


def _mesh_peers_payload() -> dict:
    """The estate answer for one replica: who its peers are, whether they
    were reachable last round, their vectors (drift is peer vector vs
    self vector — computed by the consumer), and origins known only
    transitively. peers.json tokens are NEVER included.
    """
    import socket

    from ..logsync import load_peers

    replica_id = _call_logstream(lambda ls: ls.replica_id)
    local_vector = _call_logstream(lambda ls: ls.version_vector())
    try:
        configured = load_peers(getattr(_config, "palace_path", None) or "")
    except (ValueError, TypeError):
        configured = []
    # The peer sync loop lives in the HTTP transport, so in every other
    # process _PEER_SYNC_STATE is empty and the only honest source is what
    # the hub published. Prefer our own state when we have it (this process
    # is the one syncing, so it is fresher than anything on disk) and fall
    # back to the published estate per peer.
    published = _published_mesh_state()
    published_peers = published.get("peers") or {}
    with _MESH_STATE_LOCK:
        local_peers = {key: dict(value) for key, value in _PEER_SYNC_STATE.items()}
        in_process = bool(local_peers)
    named_origins = {replica_id}
    peers = []
    for peer in configured:
        name = peer.get("name") or peer["url"]
        state = dict(local_peers.get(name) or published_peers.get(name) or {})
        state.pop("url", None)  # peers.json is authoritative for the url
        if state.get("replica_id"):
            named_origins.add(state["replica_id"])
        peers.append({"name": name, "url": peer["url"], **state})
    return {
        "self": {
            "replica_id": replica_id,
            "name": socket.gethostname(),
            "version_vector": local_vector,
            "profile": _node_profile(),
        },
        "peers": peers,
        # Origins present in the local log but not configured as peers —
        # replicas this node only knows transitively (gossip carriers).
        "unnamed_origins": sorted(set(local_vector) - named_origins),
        # Every self-described profile known here, keyed by replica_id —
        # including profiles of unnamed origins relayed through carriers.
        "origin_profiles": _known_profiles_snapshot(published),
        "sync_interval_s": _peer_sync_interval_s(),
        # Where the peer status above came from. in_process means this
        # process runs the sync loop; otherwise the estate was published by
        # the hub at published_at, and writer_alive says whether that hub is
        # still running (a dead hub leaves a last-known-good reading).
        "estate_source": {
            "in_process": in_process,
            "published_at": published.get("written_at"),
            "writer_alive": published.get("writer_alive", False),
        },
    }


_peer_sync_thread: Optional[threading.Thread] = None
_peer_sync_stop_event: Optional[threading.Event] = None


def _peer_sync_interval_s() -> float:
    return env_float("MEMPALACE_SYNC_INTERVAL", 15.0)


def _stop_peer_sync_thread(timeout: float = 5.0) -> bool:
    """Signal shutdown to the peer sync thread and wait for it to exit.

    Returns True if the thread stopped (or was not running), False if it timed out.
    """
    global _peer_sync_thread, _peer_sync_stop_event
    if _peer_sync_stop_event is not None:
        _peer_sync_stop_event.set()
    stopped = True
    if _peer_sync_thread is not None and _peer_sync_thread.is_alive():
        _peer_sync_thread.join(timeout=timeout)
        stopped = not _peer_sync_thread.is_alive()
        if not stopped:
            logger.warning("peer sync thread did not terminate within %.1fs", timeout)
    if stopped:
        _peer_sync_thread = None
        _peer_sync_stop_event = None
    return stopped


def _start_peer_sync_thread(
    stop_event: Optional[threading.Event] = None,
) -> Optional[threading.Thread]:
    """Background anti-entropy loop for the logstream (RFC 004 step 0).

    Runs in the serving process so a hub with configured peers converges
    with zero extra processes. Interval via MEMPALACE_SYNC_INTERVAL
    (seconds, default 15; 0 disables). Errors are logged, never fatal —
    a dead peer must not take the loop down (R1).

    Membership is re-read from peers.json every round, never latched at
    startup: joining the mesh is "write peers.json", and requiring a hub
    restart for a file the docs describe as picked up "within one sync
    cycle" is a silent no-op for anyone following the guide in order (hub
    first, peers after). A malformed peers.json logs once per transition
    rather than every round, so a typo is visible without flooding the log.
    """
    from ..logsync import sync_all

    global _peer_sync_thread, _peer_sync_stop_event
    if not _stop_peer_sync_thread():
        logger.warning("cannot start peer sync thread: previous thread is still alive")
        return None

    palace_path = getattr(_config, "palace_path", None)
    if not palace_path:
        return None
    interval = _peer_sync_interval_s()
    if interval <= 0:
        return None

    canonical_ls_path = _canonicalize_kg_path(
        os.path.join(os.path.expanduser(palace_path), LOGSTREAM_DB_FILENAME)
    )
    stop = stop_event if stop_event is not None else threading.Event()

    def _loop():
        malformed_logged = False
        while not stop.wait(interval):
            if stop.is_set():
                break
            try:
                ls = _get_logstream(canonical_ls_path)
                for stats in sync_all(ls, palace_path):
                    if stop.is_set():
                        break
                    _record_peer_sync(stats)
                    if stats.get("error"):
                        logger.warning("peer sync %s: %s", stats.get("peer_name"), stats["error"])
                    elif stats.get("pulled_events"):
                        logger.info(
                            "peer sync %s: pulled %d event(s), %d artifact(s)",
                            stats.get("peer_name"),
                            stats["pulled_events"],
                            stats["pulled_artifacts"],
                        )
                if stop.is_set():
                    break
                # Publish once per round, not per peer: the estate is only
                # coherent after every configured peer has been attempted.
                _publish_mesh_state(palace_path)
                malformed_logged = False
            except ValueError as exc:
                if not malformed_logged:
                    logger.error("peers.json is malformed; skipping peer sync: %s", exc)
                    malformed_logged = True
            except Exception:
                logger.warning("peer sync round failed", exc_info=True)

    thread = threading.Thread(target=_run_internal(_loop), name="mempalace-logsync", daemon=True)
    _peer_sync_thread = thread
    _peer_sync_stop_event = stop
    thread.start()
    logger.info("peer sync thread started (interval %.0fs)", interval)
    return thread


def _sse_acquire_slot(httpd) -> bool:
    with httpd.sse_lock:
        if httpd.sse_clients >= httpd.sse_max_clients:
            return False
        httpd.sse_clients += 1
        return True


def _sse_release_slot(httpd) -> None:
    with httpd.sse_lock:
        httpd.sse_clients -= 1


def _http_serve_logstream_stream(handler) -> None:
    """RFC 003 phase 5: live logstream tail over Server-Sent Events.

    Query params are the live-tail subset of ``event_list`` filters (stream,
    room, topic, type, to/from agent, correlation id, and status), plus
    ``since_event_id`` (or the standard ``Last-Event-ID`` header): with a
    cursor the server replays everything after it, then tails live; without
    one it tails only post-connect events. Each event is one SSE frame
    (``id:`` = event id, ``event: logstream``, ``data:`` = the same JSON
    envelope event_list returns), with a ``: ping`` comment every ~15s so
    proxies keep the pipe open. Never touches _HTTP_REQUEST_LOCK — the
    stream must coexist with normal tool traffic, not starve it. Defined at
    module level (like the other _http_* helpers) to keep
    _build_http_server under the C901 complexity ceiling.
    """
    import random
    from urllib.parse import parse_qsl

    global _last_request_time

    query = dict(parse_qsl(urlparse(handler.path).query))
    filters = {
        key: (query.get(key) or None)
        for key in (
            "stream",
            "room",
            "topic",
            "type",
            "to_agent",
            "from_agent",
            "correlation_id",
            "status",
        )
    }
    cursor = query.get("since_event_id") or handler.headers.get("Last-Event-ID") or None

    def _list_after(after_id):
        return _call_logstream(
            lambda ls: ls.list_events(since_event_id=after_id, limit=_SSE_BATCH_LIMIT, **filters)
        )

    try:
        if cursor is None:
            # Live tail: only post-connect events. On an empty log the
            # cursor stays None and the whole log is post-connect.
            cursor = _call_logstream(lambda ls: ls.latest_event_id())
        # Validate filters (and an explicit cursor) before committing to a
        # streaming response — errors must be a clean 400, not a half-open
        # stream.
        if cursor:
            _list_after(cursor)
        else:
            _call_logstream(lambda ls: ls.list_events(limit=1, **filters))
    except ValueError as exc:
        handler._send_json(400, {"error": str(exc)})
        return

    if not _sse_acquire_slot(handler.server):
        handler._record_request(503)
        handler.send_response(503)
        handler.send_header("Retry-After", "5")
        handler.send_header("Content-Length", "0")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        return

    try:
        handler._record_request(200)
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()

        last_write = time.monotonic()
        while True:
            _last_request_time = time.monotonic()
            events = (
                _list_after(cursor)
                if cursor
                else _call_logstream(lambda ls: ls.list_events(limit=_SSE_BATCH_LIMIT, **filters))
            )
            for event in events:
                # One SSE field per id: a line break in an id (a remote event
                # applied before ids were checked) must not open another field.
                event_id = str(event["id"]).replace("\r", " ").replace("\n", " ")
                frame = f"id: {event_id}\nevent: logstream\ndata: {dumps_internal(event)}\n\n"
                handler.wfile.write(frame.encode("utf-8"))
                cursor = event["id"]
                last_write = time.monotonic()
            if events:
                handler.wfile.flush()
            elif time.monotonic() - last_write >= _SSE_HEARTBEAT_S:
                handler.wfile.write(b": ping\n\n")
                handler.wfile.flush()
                last_write = time.monotonic()
            time.sleep(_SSE_POLL_BASE_S + random.random() * _SSE_POLL_JITTER_S)
    except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
        pass  # client went away — the normal way an SSE stream ends
    finally:
        _sse_release_slot(handler.server)
        handler.close_connection = True


def _http_local_only(host: str) -> bool:
    """A loopback bind that no fronting proxy publishes to other machines.

    ``MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS`` names the public host a proxy such as
    ``tailscale serve`` forwards under, so such a hub is treated as remote.
    """
    return _http_is_loopback(host) and not env_str(_HTTP_EXTRA_ALLOWED_HOSTS_ENV)


def _http_resolve_token(host: str) -> str:
    """The bearer token /mcp requires, or "" when serving without one.

    ``MEMPALACE_MCP_HTTP_TOKEN`` (or its ``_FILE`` form) wins. Otherwise every
    bind, loopback included, reuses or mints the palace's stored 0600 token,
    which local clients read from the same place: another process or OS user
    on this machine can reach a loopback port too, and the Host pin and Origin
    check stop only browsers. ``MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN``
    (``mempalace serve --no-token`` on loopback, ``--allow-insecure`` behind a
    trusted proxy) is the explicit opt-out.
    """
    from ..secret_env import read_secret_env

    # MEMPALACE_MCP_HTTP_TOKEN_FILE (a Compose secret, a systemd credential)
    # keeps the token out of the environment; a bad one raises before bind.
    token = (read_secret_env("MEMPALACE_MCP_HTTP_TOKEN") or "").strip()
    if token or env_bool(_HTTP_ALLOW_INSECURE_NO_TOKEN_ENV, False):
        return token
    if not _config.palace_path:
        raise ValueError(
            "MCP HTTP needs a bearer token: set MEMPALACE_MCP_HTTP_TOKEN (or "
            "MEMPALACE_MCP_HTTP_TOKEN_FILE) or a palace path, or set "
            f"{_HTTP_ALLOW_INSECURE_NO_TOKEN_ENV}=1 to serve without one."
        )
    from .. import server_registry

    token, _created = server_registry.load_or_create_server_token(_config.palace_path)
    return token


def _http_load_grants(host: str, auth_token: str):
    """``(GrantStore, resolver)`` for MEMPALACE_MCP_GRANTS_FILE, or ``(None, None)``."""
    raw = os.environ.get("MEMPALACE_MCP_GRANTS_FILE")  # set-but-blank must not mean "off"
    if raw is None:
        _acl.disable()  # the flag is process-wide: a server without grants is not locked
        return None, None
    from ..acl.grants import GrantsError, TokenResolver, load_for_server

    if not raw.strip():
        raise GrantsError("MEMPALACE_MCP_GRANTS_FILE is set but blank; refusing to start open")
    grants = load_for_server(raw.strip(), auth_token, _http_local_only(host) and not auth_token)
    _acl.enable()
    return grants, TokenResolver(grants, auth_token)


def _build_http_server(host: str, port: int):
    """Construct (but do not start) the MCP HTTP server.

    Split out from :func:`_serve_http` so tests can bind an ephemeral port,
    exercise the *real* handler, and shut it down — the previous test reached
    for Starlette/uvicorn (neither a dependency) and so was silently skipped in
    CI. Returns a bound ``ThreadingHTTPServer`` whose request policy (Host
    allowlist, Origin check, optional bearer token) is attached as attributes.
    """
    import socket
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from .._net import bind_without_reverse_dns

    auth_token = _http_resolve_token(host)
    grants, resolver = _http_load_grants(host, auth_token)

    # Resolve TLS before bind so a bad cert/key fails loudly rather than at the
    # first request. TLS is transport encryption only — the bearer-token guard
    # above still applies on a non-loopback bind.
    tls_cert, tls_key = _resolve_tls_paths()

    class _MCPHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        # Windows SO_REUSEADDR lets a second socket bind a port that is already
        # listening, and that socket then takes connections meant for this one.
        # Windows gets SO_EXCLUSIVEADDRUSE instead (see server_bind); POSIX keeps
        # SO_REUSEADDR, which there only allows a rebind past TIME_WAIT.
        allow_reuse_address = sys.platform != "win32"
        allow_reuse_port = False

        def server_bind(self):
            if sys.platform == "win32":
                import socket

                # Reserve the port before binding, so a server that binds it
                # later fails instead of sharing it.
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            # Not super().server_bind(): HTTPServer's resolves the bind address
            # back to a name, and a host without reverse DNS for it waits out
            # the resolver before the first request is served.
            bind_without_reverse_dns(self)

        # socketserver's default listen backlog is 5. The palace RWLock means
        # one slow request can hold every handler thread while new sessions
        # keep arriving; a backlog of 5 drops the 7th+ pending connection and
        # the client sees a connect timeout. Queue a realistic burst instead:
        # 128 is a floor, not a tuning claim — take the platform default
        # where it is larger.
        request_queue_size = max(socket.SOMAXCONN, 128)

        def handle_error(self, request, client_address):
            # A client hanging up mid-response makes the send path raise
            # ConnectionError (BrokenPipeError / ConnectionResetError), or
            # ssl.SSLEOFError over TLS. That is a routine disconnect, not a
            # server fault, so log it at DEBUG rather than let the default
            # handler dump a per-request traceback. Real errors (including
            # genuine TLS handshake/cert failures) still reach that handler.
            exc = sys.exc_info()[1]
            is_disconnect = isinstance(exc, ConnectionError)
            if not is_disconnect:
                import ssl

                # Only the abrupt-EOF SSLError; genuine TLS errors must surface.
                is_disconnect = isinstance(exc, ssl.SSLEOFError)
            if is_disconnect:
                logger.debug(
                    "HTTP client %s disconnected before the response completed",
                    client_address,
                )
                return
            super().handle_error(request, client_address)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10

        def log_message(self, fmt, *args):
            logger.info("HTTP %s - " + fmt, self.client_address[0], *args)

        def send_error(self, code, message=None, explain=None):
            self._record_request(code)
            return super().send_error(code, message, explain)

        def _record_request(self, status: int) -> None:
            _http_record_request(self.server, self, status)

        def _status_payload(self) -> dict:
            return _http_status_payload(self.server)

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            headers: dict | None = None,
            keep_alive: bool = False,
        ) -> None:
            _http_send_bytes(
                self, status, body, content_type, headers=headers, keep_alive=keep_alive
            )

        def _send_json(self, status: int, payload: dict, *, exact: bool = False) -> None:
            # MCP clients get stray source bytes as U+FFFD; peers replicating
            # through /sync get them exact.
            dumps = dumps_internal if exact else dumps_client
            body = dumps(payload).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _request_rejected(self, require_auth: bool) -> bool:
            return _http_request_rejected(self, require_auth)

        def do_GET(self):
            _http_handle_get(self)

        do_DELETE = _http_handle_delete

        def do_POST(self):
            if self._request_rejected(require_auth=True):
                return
            path = urlparse(self.path).path
            if path not in _HTTP_MCP_PATHS:
                _http_refuse(self, 404, "Not Found")
                return
            # A browser can send text/plain cross-origin without a CORS preflight;
            # it cannot send application/json, so only JSON reaches the dispatcher.
            media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0]
            if media_type.strip().lower() != "application/json":
                _http_refuse(
                    self, 415, "Unsupported Media Type", f"POST {path} needs application/json"
                )
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0") or "0")
            except (TypeError, ValueError):
                content_length = 0

            if content_length < 0 or content_length > _HTTP_MAX_REQUEST_BYTES:
                self._send_json(
                    413,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Request too large"},
                    },
                )
                _http_linger(self)
                return

            try:
                raw = self.rfile.read(content_length)
                request = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                logger.warning("HTTP JSON-RPC read or parse error: %s", exc)
                self._send_json(400, _json_rpc_parse_error())
                return

            # Locking policy lives in _http_dispatch: global lock for
            # Chroma-touching tools, lock-free for logstream tools.
            # Tools run on this thread; mempalace_mine reads the flag to confine
            # what a caller on another machine may read from the host.
            network_flag = _mine_network_request.set(_http_request_may_be_remote(self))
            try:
                dispatch = _http_dispatch_light if path == _HTTP_LIGHT_MCP_PATH else _http_dispatch
                with _acl.request_scope(getattr(self, "acl_scope", None)):
                    response = dispatch(request)
            except Exception:
                # Without this the exception escaped into BaseHTTPRequestHandler,
                # which closes the connection with no reply at all -- the client
                # sees a dropped socket instead of a JSON-RPC error. Log with the
                # traceback: -32603 tells the client nothing diagnostic, so the
                # stack is the only record of what actually failed.
                logger.exception("HTTP JSON-RPC dispatch error")
                req_id = request.get("id") if isinstance(request, dict) else None
                if req_id is None:
                    # A notification is owed no response body, failure included,
                    # matching the 202 branch below and the stdio loop. The
                    # status still reports the failure at the transport level.
                    self._record_request(500)
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    return
                self._send_json(500, _json_rpc_internal_error(req_id))
                return
            finally:
                _mine_network_request.reset(network_flag)

            if response is None:
                # JSON-RPC notifications intentionally have no response body.
                self._record_request(202)
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                return

            # Another MemPalace process (proxy, hub client) asks for the exact
            # text; it shows the result to its own client the client's way.
            self._send_json(200, response, exact=self.headers.get(EXACT_WIRE_HEADER) == "1")

    httpd = _MCPHTTPServer((host, port), _Handler)
    bound_port = httpd.server_address[1]
    # Pin Host only on a loopback bind (the security-critical default). A
    # deliberately network-exposed bind is the operator's call and may sit
    # behind a proxy that rewrites Host, so we relax the pin there and lean on
    # the Origin check + optional token instead.
    httpd.enforce_host_pin = _http_is_loopback(host)
    httpd.allowed_hosts = _http_allowed_host_values(host, bound_port)
    httpd.auth_token = auth_token
    httpd.grants = grants
    httpd.resolver = resolver
    httpd.scheme = "http"
    httpd.bind_host = host
    httpd.started_at = utc_now_iso()
    httpd.started_monotonic = time.monotonic()
    httpd.stats_lock = threading.Lock()
    httpd.request_count = 0
    httpd.status_counts = {}
    httpd.recent_clients = {}
    httpd.sse_lock = threading.Lock()
    httpd.sse_clients = 0
    httpd.sse_max_clients = _sse_max_clients()
    if tls_cert:
        httpd.socket = _wrap_tls(httpd.socket, tls_cert, tls_key)
        httpd.scheme = "https"
    httpd.local_only_tokenless = not auth_token and _http_local_only(host)
    # Reachable from other machines: every mine is confined to allowed roots.
    httpd.network_reachable = not _http_local_only(host)
    httpd.same_origins = _http_same_origins(httpd.scheme, bound_port)
    return httpd


def _serve_http(host: str, port: int) -> None:
    """Serve JSON-RPC over HTTP in-process.

    This transport intentionally reuses the same ``handle_request`` dispatcher
    as stdio. The only change is the framing layer: HTTP mode avoids a
    long-lived stdout pipe for operators who run MemPalace behind an HTTP MCP
    client/proxy for days at a time.
    """
    try:
        httpd = _build_http_server(host, port)
    except (OSError, ValueError) as exc:
        logger.error("Failed to start MCP HTTP server on %s:%s: %s", host, port, exc)
        sys.exit(1)

    bound_port = httpd.server_address[1]

    # Register this process as the palace's hub so local short-lived writers
    # (save hooks, plain `mempalace mine`) forward their writes here instead
    # of colliding with the MCP writer lease. Best-effort: discovery is an
    # optimization, serving must not fail because the record could not be
    # written.
    _registered_palace = _config.palace_path
    if _registered_palace:
        try:
            from .. import server_registry

            httpd.listener_key = server_registry.new_listener_key()
            server_registry.write_serverinfo(
                _registered_palace,
                host=host,
                port=bound_port,
                scheme=getattr(httpd, "scheme", "http"),
                read_only=_READ_ONLY,
                capabilities=[
                    "mine_include_ignored",
                    "mine_include_subagents",
                    "mine_keep_wing",
                    "search_cli_compatible",
                    "search_cli_max_distance",
                    "search_lexical",
                    "list_drawers_recent",
                ],
                search_config_fingerprint=_config.search_config_fingerprint,
                listener_key=httpd.listener_key,
            )
            import atexit

            atexit.register(server_registry.clear_serverinfo, _registered_palace)
        except Exception:
            logger.debug("Failed to write hub serverinfo", exc_info=True)
            _registered_palace = None

    if not _http_is_loopback(host):
        if httpd.auth_token:
            logger.warning(
                "MemPalace MCP HTTP server bound to non-loopback host %s; /mcp "
                "requires the configured bearer token.",
                host,
            )
        else:
            logger.warning(
                "MemPalace MCP HTTP server bound to non-loopback host %s without "
                "a bearer token because %s is set.",
                host,
                _HTTP_ALLOW_INSECURE_NO_TOKEN_ENV,
            )

    # RFC 004 step 0: converge with peer replicas when peers.json exists.
    _start_peer_sync_thread()

    with httpd:
        logger.info(
            "MemPalace MCP HTTP server listening on %s://%s:%s/mcp%s%s",
            getattr(httpd, "scheme", "http"),
            host,
            bound_port,
            " (TLS)" if getattr(httpd, "scheme", "http") == "https" else "",
            " (read-only)" if _READ_ONLY else "",
        )
        try:
            httpd.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            logger.info("MemPalace MCP HTTP server shutting down")
        finally:
            _stop_peer_sync_thread()
            if _registered_palace:
                try:
                    from .. import server_registry

                    server_registry.clear_serverinfo(_registered_palace)
                except Exception:
                    logger.debug("Failed to clear hub serverinfo", exc_info=True)
