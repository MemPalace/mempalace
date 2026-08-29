"""Per-palace discovery registry for the MemPalace HTTP MCP hub.

``mempalace serve`` (and ``mempalace-mcp --transport http``) is meant to be
the single long-lived writer for a shared palace: once it performs its first
mutating tool call it holds the per-palace MCP writer lease for its
whole lifetime, and every other process is refused palace writes. That is
correct for agents — they talk to the hub — but the background save hooks
and the plain CLI still spawn short-lived ``mempalace mine`` processes,
which would be refused while a hub is up and silently stop transcript
capture on the hub machine.

This module gives those local processes a way to find the hub instead of
fighting it: the HTTP transport records ``{pid, host, port, scheme,
read_only, capabilities, search_config_fingerprint}`` next to the per-palace
bearer token (``~/.mempalace/server/<key>/``), and callers use
:func:`read_live_serverinfo` to decide "forward this write over HTTP" vs
"no hub — do the write directly".

The registry is local-machine only by design: it lives under the user's
home, is keyed by the canonical palace path, and a record is trusted only
while the recorded pid is still alive — a crashed hub leaves a stale file
that every reader ignores and the next hub overwrites.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

from mempalace import paths
from mempalace._proc import pid_alive as _pid_alive
from mempalace.fsio import atomic_write_text, read_published_bytes

from .secret_env import SecretEnvError, read_secret_env
from .timeutil import utc_now_z

logger = logging.getLogger(__name__)

# Bind-address wildcards: a hub bound to "all interfaces" is dialed via
# loopback by local forwarders.
_WILDCARD_HOSTS = {"0.0.0.0", "::", "[::]"}

# Proof that the listener at the recorded address is the hub that wrote the
# record. The hub keeps a random key for its lifetime and writes it into the
# private serverinfo.json; a client sends a fresh nonce to /healthz and checks
# the hub's HMAC over that nonce and the socket address it is connected to
# before it sends a credential or a payload. A process that took the port of
# a hub that died, or that answers on another address the recorded host name
# resolves to, cannot produce it.
LISTENER_PROOF_HEADER = "X-MemPalace-Hub-Proof"
_LISTENER_PROOF_CONTEXT = b"mempalace-hub-listener-proof-v1"
# The palace daemon proves itself the same way under its own context, so a
# proof from one service never stands in for the other.
DAEMON_PROOF_CONTEXT = b"mempalace-daemon-listener-proof-v1"
# The largest proof reply body a client reads: the real ones are a few bytes.
_MAX_PROOF_BODY = 64
_LISTENER_NONCE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_TOKEN_ENV = "MEMPALACE_MCP_HTTP_TOKEN"


def _utc_now() -> str:
    return utc_now_z()


def server_state_dir(palace_path: str) -> Path:
    """Per-palace state directory shared by the token and the serverinfo.

    Keyed by the canonical palace path so one hub per palace reuses a stable
    directory across restarts.
    """
    return paths.state_path("server", paths.palace_key(palace_path))


def server_token_path(palace_path: str) -> Path:
    return server_state_dir(palace_path) / "token"


def serverinfo_path(palace_path: str) -> Path:
    return server_state_dir(palace_path) / "serverinfo.json"


def _read_server_token_file(palace_path: str) -> str:
    """The stored token, or "" when it is missing, unreadable or not text."""
    try:
        return read_published_bytes(server_token_path(palace_path)).decode("utf-8").strip()
    except (OSError, ValueError):
        return ""


def load_or_create_server_token(palace_path: str) -> tuple[str, bool]:
    """Return ``(token, created)`` for the palace's HTTP bearer token.

    Reuses the stored token so it is stable across restarts, or mints one.
    Creation runs under a cross-process lock, so hubs starting together settle
    on one token, and an empty or garbled file left by a crash is replaced.
    The file is published 0600 by rename, so it is never readable half-written;
    a symlink at the path is removed first, never written through.
    """
    import secrets

    from .palace import mine_lock

    path = server_token_path(palace_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    with mine_lock(str(path)):
        existing = _read_server_token_file(palace_path)
        if existing:
            return existing, False
        token = secrets.token_urlsafe(32)
        if path.is_symlink():
            path.unlink()
        atomic_write_text(path, token + "\n")
    return token, True


def new_listener_key() -> str:
    """A fresh key for one hub process to prove it is the listener."""
    return secrets.token_urlsafe(32)


def valid_listener_nonce(nonce) -> bool:
    return isinstance(nonce, str) and _LISTENER_NONCE.fullmatch(nonce) is not None


def _socket_host(host) -> str:
    text = str(host).split("%", 1)[0]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return text.lower()
    mapped = getattr(address, "ipv4_mapped", None)
    return str(mapped or address)


class ListenerIdentityError(ConnectionError):
    """The listener did not prove it holds the key its record names.

    Raised before any credential or payload is sent on the connection.
    """


def listener_proof(
    key: str, nonce: str, address, *, context: bytes = _LISTENER_PROOF_CONTEXT
) -> str:
    """HMAC of ``nonce`` and the socket ``address`` (host, port) under ``key``.

    The server passes the local address of the connection it accepted; the
    client passes the peer address of the connection it opened. The two match
    only on the very socket the server is listening on.
    """
    message = b"\n".join(
        (
            context,
            nonce.encode("ascii"),
            _socket_host(address[0]).encode("ascii", "replace"),
            str(int(address[1])).encode("ascii"),
        )
    )
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def prove_listener(
    conn, key: str, path: str, *, headers=None, context: bytes = _LISTENER_PROOF_CONTEXT
) -> None:
    """Make the listener on ``conn`` prove it holds ``key``, keeping the connection.

    Sends ``GET <path>?nonce=<fresh nonce>`` on the ``http.client`` connection
    and checks the proof header against the address the connection reached.
    On success the connection stays open with reconnecting turned off, so the
    caller's next request goes to the very listener that proved itself. Raises
    :class:`ListenerIdentityError` otherwise; closing ``conn`` is the caller's.
    """
    nonce = secrets.token_urlsafe(24)
    conn.request("GET", f"{path}?nonce={nonce}", headers=dict(headers or {}))
    response = conn.getresponse()
    # Judge the reply from its headers before reading a body whose size the
    # listener chose.
    if response.status != 200 or response.length is None or response.length > _MAX_PROOF_BODY:
        raise ListenerIdentityError("it did not prove it holds the recorded key")
    proof = response.getheader(LISTENER_PROOF_HEADER) or ""
    peer = conn.sock.getpeername() if conn.sock is not None else None
    try:
        expected = listener_proof(key, nonce, peer, context=context) if peer else ""
        proven = bool(expected) and proof.isascii() and hmac.compare_digest(proof, expected)
    except (TypeError, ValueError, IndexError) as exc:
        raise ListenerIdentityError("it did not prove it holds the recorded key") from exc
    if not proven:
        raise ListenerIdentityError("it did not prove it holds the recorded key")
    response.read()
    if response.will_close or conn.sock is None:
        raise ListenerIdentityError("it closed the verified connection")
    # Never reconnect behind the caller's back: a new connection would be an
    # unverified one.
    conn.auto_open = 0


def write_serverinfo(
    palace_path: str,
    *,
    host: str,
    port: int,
    scheme: str,
    read_only: bool,
    capabilities=None,
    search_config_fingerprint=None,
    listener_key: str | None = None,
):
    """Record this process as the palace's HTTP hub. Returns the file path.

    0600 like the token: ``listener_key`` lets local clients check that the
    process answering on the recorded port is this hub before they send it a
    credential, so the record is as private as the token itself.
    """
    from .palace import mine_lock

    path = serverinfo_path(palace_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    payload = {
        "pid": os.getpid(),
        "host": host,
        "port": int(port),
        "scheme": scheme,
        "read_only": bool(read_only),
        "capabilities": sorted(set(capabilities or [])),
        "search_config_fingerprint": search_config_fingerprint,
        "palace_path": paths.canonical_palace_path(palace_path),
    }
    if listener_key:
        payload["listener_key"] = listener_key
    with mine_lock(str(path)):
        atomic_write_text(path, json.dumps(payload) + "\n")
    return path


def mesh_state_path(palace_path: str) -> Path:
    return server_state_dir(palace_path) / "mesh_state.json"


def write_mesh_state(palace_path: str, *, peers: dict, profiles: dict) -> Path:
    """Publish the hub's mesh estate so other local processes can read it.

    The estate — which peers answered last round, their version vectors and
    advertised profiles — is built by the peer sync loop, and that loop only
    runs in the HTTP transport. Every other process for this palace (the
    stdio MCP servers agents actually connect through, the CLI) has the same
    ``mempalace_mesh_peers`` tool and an empty in-memory estate behind it, so
    without this file they answer "two peers, no status at all" while the hub
    next door knows the whole picture.

    0600 like the token and the serverinfo. The contents are not secret —
    peers.json tokens never reach the estate — but the directory convention
    is "private to the user".
    """
    path = mesh_state_path(palace_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    payload = {
        "pid": os.getpid(),
        "written_at": _utc_now(),
        "peers": peers,
        "profiles": profiles,
    }
    # Readers in other processes must never observe a half-serialized
    # estate, and this file is rewritten every sync round.
    atomic_write_text(path, json.dumps(payload) + "\n", follow_symlinks=False)
    return path


def read_mesh_state(palace_path: str) -> dict:
    """Return the published estate for this palace.

    Always a dict with ``peers``/``profiles`` mappings so callers can merge
    without None-checks; empty when no hub has published yet or the file is
    unreadable. ``writer_alive`` reports whether the publishing process is
    still running — a crashed hub leaves a last-known-good estate that is
    worth showing but must not be read as live.
    """
    empty = {"peers": {}, "profiles": {}, "written_at": None, "writer_alive": False}
    try:
        state = json.loads(read_published_bytes(mesh_state_path(palace_path)).decode("utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(state, dict):
        return empty
    peers = state.get("peers")
    profiles = state.get("profiles")
    return {
        "peers": peers if isinstance(peers, dict) else {},
        "profiles": profiles if isinstance(profiles, dict) else {},
        "written_at": state.get("written_at"),
        "writer_alive": _pid_alive(state.get("pid")),
    }


def clear_serverinfo(palace_path: str) -> None:
    """Remove this process's serverinfo record, if it is still ours.

    Guarded on the recorded pid so a slow atexit from an old hub cannot
    delete the record a newer hub just wrote for the same palace.
    """
    path = serverinfo_path(palace_path)
    try:
        recorded = json.loads(read_published_bytes(path).decode("utf-8"))
    except (OSError, ValueError):
        return
    if recorded.get("pid") != os.getpid():
        return
    try:
        path.unlink()
    except OSError:
        logger.debug("serverinfo cleanup failed for %s", path, exc_info=True)


def read_live_serverinfo(palace_path: str):
    """Return the hub record for this palace, or None.

    None when no record exists, the record is unreadable, or the recorded
    pid is no longer alive (crashed hub — stale file, ignore it).
    """
    path = serverinfo_path(palace_path)
    try:
        info = json.loads(read_published_bytes(path).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    if not _pid_alive(info.get("pid")):
        return None
    if not isinstance(info.get("port"), int) or not info.get("host"):
        return None
    return info

def reap_stale_serverinfo(palace_path=None, min_age_seconds: int = 0) -> int:
    """Remove serverinfo records whose recorded hub PID is provably dead.

    ``mempalace serve`` writes a record per palace under
    ``~/.mempalace/server/<key>/serverinfo.json`` and deletes it via
    :func:`clear_serverinfo` on clean exit (atexit). A hub that is killed,
    crashes, or loses its machine never runs that cleanup, so stale records
    with a dead PID accumulate; every reader already ignores them via
    :func:`read_live_serverinfo`, but the files remain.

    Sweeps all palace state directories by default, or just the one for
    ``palace_path`` when given. Only records whose ``pid`` is a positive
    int that :func:`_pid_alive` reports as dead are removed — a live hub's
    record is never touched, no matter how old, and records with a
    missing/non-int/<=0 pid or unparseable JSON are conservatively left in
    place (mirroring the reader's own tolerance).

    The read/check/unlink runs under the same per-palace ``mine_lock`` as
    :func:`write_serverinfo` so a hub that starts between the liveness check
    and the unlink cannot lose its freshly written record. ``min_age_seconds``
    is an optional courtesy throttle for callers that want one; the liveness
    check, not age, is the safety gate, so the default of 0 is always safe.

    Returns the number of records removed.
    """
    from .palace import mine_lock

    server_root = paths.state_path("server")
    if palace_path is not None:
        candidates = [server_state_dir(palace_path)]
    else:
        try:
            candidates = [server_root / entry for entry in os.listdir(str(server_root))]
        except OSError:
            return 0
    removed = 0
    for state_dir in candidates:
        path = state_dir / "serverinfo.json"
        with mine_lock(str(path)):
            try:
                info = json.loads(read_published_bytes(path).decode("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(info, dict):
                continue
            pid = info.get("pid")
            if not isinstance(pid, int) or pid <= 0:
                continue
            if min_age_seconds:
                try:
                    if time.time() - path.stat().st_mtime < min_age_seconds:
                        continue
                except OSError:
                    continue
            if _pid_alive(pid):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                logger.debug("serverinfo reap failed for %s", path, exc_info=True)
    return removed


def client_base_url(info: dict) -> str:
    """Dial address for a local client, from a serverinfo record.

    A wildcard bind ("all interfaces") is dialed via loopback — the record
    is only ever read on the hub's own machine.
    """
    host = str(info.get("host", "")).strip()
    if host.lower() in _WILDCARD_HOSTS:
        host = "127.0.0.1"
    scheme = info.get("scheme") or "http"
    return f"{scheme}://{host}:{info['port']}"


def load_server_tokens(palace_path: str) -> tuple[str, ...]:
    """Return distinct local token candidates in safe retry order.

    The target palace's credential always goes first so a process token for a
    different palace is never sent unnecessarily.  A distinct process token
    is retained as a second candidate for a Hub restarted with ``--token``
    while an older generated palace credential remains on disk.
    """
    palace_token = _read_server_token_file(palace_path)
    try:
        process_token = (read_secret_env(_TOKEN_ENV) or "").strip()
    except SecretEnvError as exc:
        # A client-side fallback candidate, not the Hub's own auth: the palace
        # credential above can still authenticate, so report and drop it.
        logger.warning("Ignoring the process Hub token: %s", exc)
        process_token = ""
    candidates = []
    for token in (palace_token, process_token):
        if token and token not in candidates:
            candidates.append(token)
    return tuple(candidates)
