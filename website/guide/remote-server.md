# Remote / Team Server

Run MemPalace as a **central memory service** that a whole team connects to:
one host stores the palace, does the embedding (optionally on a GPU), and
serves MCP over HTTP. Every teammate's AI reads and writes the same shared
memory instead of a palace on each laptop.

This is built from three pieces that already ship in MemPalace:

- the **HTTP transport** for the MCP server (`mempalace-mcp --transport http`),
- a **networked storage backend** ([Milvus / Zilliz Cloud](https://milvus.io/),
  [Qdrant](https://qdrant.tech/), or [Postgres + pgvector](/guide/configuration)),
- optional **GPU embedding** on the server.

::: warning This is a deliberate step away from single-machine local-first
By default MemPalace keeps everything on your own machine. A central server is
still **your** infrastructure — no telemetry, nothing phones home — but your
verbatim memory now lives on a server you operate and travels over your
network. If you choose a managed backend such as Zilliz Cloud, that backend
also receives the vectors and text by design. Run every self-hosted component
(Milvus, Qdrant, Postgres, the MCP host) on hardware you control, put it on a
private network or VPN, and treat the bearer token and TLS setup below as
mandatory, not optional. Embeddings are still produced locally on the server by
MemPalace.
:::

## Architecture

```
  Teammate A ─┐
  Teammate B ─┤  MCP over HTTP        ┌─ mempalace-mcp --transport http
  Teammate C ─┴──(bearer token, TLS)─▶│   (one host: embedding + GPU)
                                      └─────────────┬───────────────
                                                    │ vectors + verbatim text
                                                    ▼
                                              Milvus / Qdrant / pgvector
                                              (central storage)
```

## 1. Central storage

Pick a networked backend so all clients share one palace. **Milvus** can point
at a self-hosted Milvus server or Zilliz Cloud. Milvus Lite is still local to
one palace directory, so use a server URI for team mode.

Install the optional Milvus driver on the server host:

```bash
pip install mempalace[milvus]
```

Point MemPalace at the shared Milvus endpoint:

```bash
export MEMPALACE_BACKEND=milvus
export MEMPALACE_MILVUS_URI=https://your-cluster.api.region.zillizcloud.com
export MEMPALACE_MILVUS_TOKEN=your-token
```

Prefer Qdrant? It needs no extra Python package — MemPalace talks to its REST
API directly.

Run Qdrant (Docker shown; use a managed/self-hosted instance you control):

```bash
docker run -d --name qdrant -p 6333:6333 \
  -v "$HOME/qdrant_storage:/qdrant/storage" \
  qdrant/qdrant
```

Point MemPalace at it on the server host:

```bash
export MEMPALACE_BACKEND=qdrant
export MEMPALACE_QDRANT_URL=http://localhost:6333
export MEMPALACE_QDRANT_API_KEY=your-qdrant-api-key   # if your Qdrant requires one
```

The Qdrant API key can come from a file instead: see
[Secrets from files](#secrets-from-files).

| Variable | Default | Purpose |
|---|---|---|
| `MEMPALACE_BACKEND` | `chroma` | Set to `milvus`, `qdrant`, or `pgvector` to select the backend |
| `MEMPALACE_MILVUS_URI` | per-palace Milvus Lite | Milvus server / Zilliz Cloud URI |
| `MEMPALACE_MILVUS_TOKEN` | _(none)_ | Token for Milvus server / Zilliz Cloud |
| `MEMPALACE_MILVUS_DB_NAME` | _(none)_ | Optional Milvus database name |
| `MEMPALACE_MILVUS_NAMESPACE` | _(none)_ | Optional Milvus collection namespace prefix |
| `MEMPALACE_MILVUS_CONSISTENCY_LEVEL` | `Strong` | Milvus consistency level |
| `MEMPALACE_QDRANT_URL` | `http://localhost:6333` | Qdrant REST endpoint |
| `MEMPALACE_QDRANT_API_KEY` | _(none)_ | Sent as the `api-key` header when set |
| `MEMPALACE_QDRANT_API_KEY_FILE` | _(none)_ | File holding the API key, instead of `MEMPALACE_QDRANT_API_KEY` |
| `MEMPALACE_QDRANT_NAMESPACE` | _(none)_ | Optional collection namespace prefix |
| `MEMPALACE_QDRANT_TIMEOUT` | backend default | REST request timeout (seconds) |

The backend can also be set with `--backend milvus` (or `qdrant` /
`pgvector`) on any `mempalace` / `mempalace-mcp` command, or with
`"backend": "milvus"` in `config.json`.

Prefer Postgres? Install `pip install mempalace[pgvector]`, point
`MEMPALACE_BACKEND=pgvector` at a database with the `vector` extension, and
the rest of this guide applies unchanged. If more than one machine talks to
that database and they are meant to share one palace, set the same
`MEMPALACE_PGVECTOR_SHARED_NAMESPACE` on each — without it, pgvector table
names include each node's local palace path and the nodes silently end up with
separate tables. See
[Sharing one palace across machines](/guide/configuration#sharing-one-palace-across-machines).

## 2. GPU embedding (optional)

Embedding is the heaviest step; running it on the server's GPU keeps recall
fast for everyone. Install one acceleration extra and select the device:

```bash
pip install mempalace[gpu]            # NVIDIA CUDA (onnxruntime-gpu)
export MEMPALACE_EMBEDDING_DEVICE=cuda
```

Other targets: `mempalace[dml]` + `MEMPALACE_EMBEDDING_DEVICE=dml` (DirectML,
Windows AMD/Intel/NVIDIA), `mempalace[coreml]` + `=coreml` (Apple Neural
Engine), or `=auto` to pick the best available provider. CPU is the default
and needs no extra.

## 3. Serve MCP over HTTP

One command — `mempalace serve` — runs the server with secure defaults. A
network bind, or a loopback bind a proxy publishes (see *Fronting proxies*
below), **requires a bearer token**: unless you pass one, the server reuses or
auto-generates a strong token stored `0600` at
`~/.mempalace/server/<key>/token`, where local `mempalace` clients (the CLI,
the save hooks, the stdio proxy) read it automatically. A plain loopback bind
serves local clients with no token unless you pass `--token`. It prints the
token's path and a ready-to-paste client config, never the token itself, and
runs in the foreground so Docker/systemd own the lifecycle.

```bash
mempalace serve --host 0.0.0.0 --port 8765 --backend milvus
```

Read the token from the printed path to hand it to remote clients. Useful flags:

| Flag | Default | Purpose |
|---|---|---|
| `--host` | `127.0.0.1` | Bind address (`0.0.0.0` to accept remote clients) |
| `--port` | `8765` | Listen port |
| `--backend` | config/env | Storage backend (e.g. `qdrant`) |
| `--tls-cert` / `--tls-key` | _(none)_ | PEM cert + key to terminate **TLS natively** (server speaks `https`) |
| `--read-only` | off | Expose recall only — the tools that change state are hidden and refused |
| `--token` | auto on network binds | Use a specific bearer token (also enforces one on loopback) |
| `--no-token` | off | Accepted for compatibility: a plain loopback bind already needs none (refused on a network bind or a proxied loopback bind) |
| `--allow-insecure` | off | Permit a non-loopback bind with no token (only behind a trusted proxy) |

`mempalace serve` hands the server its token through the environment, or by
path when it comes from a file, never on the server's command line, where `ps`
would show it. Off loopback, or behind a proxy, the server never runs
tokenless without `--allow-insecure`; `mempalace-mcp --transport http` follows
the same rule, and `MEMPALACE_MCP_HTTP_ALLOW_INSECURE_NO_TOKEN=1` is its
explicit opt-out.
Tool arguments are checked against each tool's schema before any handler runs,
and an internal error reaches a client as its error class only. The server also guards against
DNS-rebinding with a `Host` allowlist and an `Origin` loopback check, and
serializes concurrent writes — so multiple teammates can write to the shared
palace at once over HTTP.

::: tip TLS
Pass `--tls-cert`/`--tls-key` to terminate TLS in the server itself
(`https://…`). Otherwise the server is plaintext and you should front it with a
TLS-terminating reverse proxy (nginx/Caddy/Traefik) — never expose plaintext
`/mcp` beyond a trusted private network.
:::

The underlying server is `mempalace-mcp --transport http` (the same flags exist
there if you'd rather wire the token/TLS yourself); `mempalace serve` is the
turnkey wrapper over it.

## 4. Connect a client

Point each teammate's MCP client at the server's `/mcp` endpoint with the
shared token. For Claude Code:

```bash
claude mcp add --transport http mempalace https://memory.example.com/mcp \
  --header "Authorization: Bearer $MEMPALACE_MCP_HTTP_TOKEN"
```

Other MCP clients use the same two ingredients — the `…/mcp` URL and an
`Authorization: Bearer <token>` header. Verify connectivity from any host:

```bash
curl https://memory.example.com/healthz        # -> ok
curl https://memory.example.com/statusz \
  -H "Authorization: Bearer $MEMPALACE_MCP_HTTP_TOKEN"
```

Once connected, all of MemPalace's [MCP tools](/guide/mcp-integration) operate
against the shared palace — searches and saved memories are visible to the
whole team.

A shared hub also gives your agents a coordination channel: the
[agent logstream](/concepts/agent-logstream) lets one agent delegate work
(`mempalace_event_append`), another long-poll for it
(`mempalace_event_wait`), and patches move as verified artifacts
(`mempalace_patch_submit` / `mempalace_artifact_get`) — no human relaying
messages between machines.

## 5. Save hooks on client machines

The MCP client connection above does not cover the save hooks. By default a
hook writes to the palace on its own machine. To send hook writes to the
server, set the URL in `~/.mempalace/config.json` (or the config file in your
XDG config directory):

```json
{
  "hooks": {
    "remote_url": "https://memory.example.com/mcp",
    "remote_token": "your-bearer-token"
  }
}
```

With a remote URL set, the hooks send the **verbatim transcript** to the
server, not only a checkpoint. Nothing is written to the local palace.

The URL is read from the config file only. Hooks inherit the harness
environment, and a repository's checked-in harness settings can set
environment variables, so an environment URL would let a cloned repository
send your session to a server you never chose. The token can come from the
environment instead of the file:

| Setting | Default | Purpose |
|---|---|---|
| `hooks.remote_url` | _(none)_ | Server URL. Without it the hooks stay local. `/mcp` is added when the URL has no path |
| `hooks.remote_token` / `MEMPALACE_HOOK_REMOTE_TOKEN` | _(none)_ | Bearer token. Required unless the host is loopback. The environment wins |
| `MEMPALACE_HOOK_REMOTE_TIMEOUT` | `30` | Seconds the detached save waits for each request |

The first time a session runs in remote mode, and again whenever the URL
changes, the hook shows a message that names the server host.

What the hooks send:

- Stop, SessionEnd and PreCompact queue a save. A detached process does the
  sending, so a slow or stopped server does not hold up your session.
- The transcript is cut into chunks the same way `mempalace mine --mode convos`
  cuts it. Each chunk not yet sent for that session goes to
  `mempalace_add_drawer` with your exact words. The wing is the project wing,
  and the room is fixed at the first send for the session. `source_file` is
  `remote-hook/<transcript file name>`, a relative marker, so
  `mempalace_sync` on the server never prunes these drawers as missing files.
- After the chunks, a diary checkpoint goes to `mempalace_diary_write`.
- When the last exchange of a transcript grows after it was sent (for example,
  a short exchange merged into the chunk before it), the server gets the new
  version as a new drawer and keeps the old one. Text is never lost; a few
  lines can appear twice.

When a save fails:

- **Nothing is written to the local palace.** A URL that is not usable (plain
  `http` to a non-loopback host, a missing token) blocks the save and says so.
  If `config.json` cannot be read on a machine that used a remote server
  before, the hooks block instead of writing locally. Hook write-routing
  settings are ignored in remote mode.
- The failed save is kept in `remote_pending/` in the hook state directory
  (it holds no token). The next save sends the kept ones first, oldest first,
  then its own. Each request is sent once per attempt. When a kept save fails
  again, the rest wait for the next attempt. Up to 50 are kept; past that the
  oldest is dropped, and its transcript chunks still go with any later save
  for the same session.
- The failure goes to `hook.log` with the server's own error text. The next
  Stop, PreCompact or session start shows it once in the session by HTTP
  status or error class only.

**Limits.** Project mining (`MEMPAL_DIR`) is skipped
in this mode, because `mempalace_mine` reads paths on the server and the
server cannot read files on your machine. Mine project files on a host that
can reach both the files and the backend. The Cursor and Antigravity hook
scripts call `mempalace mine` directly and do not read these settings.

## Operating notes

- **Mining** still happens via the CLI (`mempalace mine …`) on the server host
  against the same backend, so the central palace stays populated. While the
  server is running it owns the palace's writer lease, so the CLI (and the
  save hooks, which spawn it) automatically detect the live server and hand
  the mine to it over HTTP instead of being refused. This needs nothing from
  you — the server records its endpoint under `~/.mempalace/server/` at
  startup. Set `MEMPALACE_HUB_FORWARD=0` to force direct mines (they will be
  refused while the server holds the lease).
- **One writer-lease per process**: a single `mempalace-mcp --transport http`
  process safely handles concurrent reads and writes. Don't point two server
  processes at the same backend collection.
- **Health checks**: `GET /healthz` returns `200 ok` without a token, so it
  works as a load-balancer/Kubernetes liveness probe. For machine-readable
  server state, `GET /statusz` returns JSON with version, uptime, request
  counters, SQLite integrity, writer mode, and recent observed MCP clients.
  `/statusz` follows the bearer-token policy because it exposes operational
  metadata; it is not a public liveness probe. Probe traffic does **not**
  count as activity for the idle watchdog below; only MCP requests do.
- **Waiting for the writer lease**: a writable server that finds another
  process holding the palace's writer lease (a session's MCP server, a hook
  mine, a CLI write) waits for it instead of refusing at once, retrying with
  backoff for `MEMPALACE_MCP_WRITER_WAIT_SECONDS` (default `120`). It logs
  once when the wait starts. If the lease is still held when the wait runs
  out, it exits with status `2`, which the systemd template does not restart,
  so the unit lands in `failed` with the reason in the journal. Set it to `0`
  to refuse immediately. A backend or lock-directory failure is never waited
  on.
- **Idle shutdown**: the server exits by itself once `MEMPALACE_MCP_IDLE_HOURS`
  have passed with no MCP request (default `8`). That default is there to reap
  the per-session stdio servers that would otherwise pile up holding ChromaDB
  and HNSW file handles, which is not the case a dedicated always-on server is
  in. Set `MEMPALACE_MCP_IDLE_HOURS=0` to disable it, and make sure your
  supervisor restarts on a *clean* exit (`Restart=always` rather than
  `Restart=on-failure`), because the watchdog exits `0`.
- **Fronting proxies (Tailscale, nginx)**: the recommended personal-fleet
  setup is a loopback bind behind a tailnet-only proxy — nothing touches the
  physical LAN and the tailnet provides encryption plus device identity:

  ```bash
  MEMPALACE_MCP_HTTP_TOKEN="$(cat ~/.mempalace/server/<key>/token)" \
  MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS="yourbox.your-tailnet.ts.net" \
    mempalace serve --host 127.0.0.1 --port 8765
  tailscale serve --bg --https=443 http://127.0.0.1:8765
  ```

  Clients connect to `https://yourbox.your-tailnet.ts.net/mcp` with the same
  bearer token. `MEMPALACE_MCP_EXTRA_ALLOWED_HOSTS` (comma-separated `host`
  or `host:port` values) lists the public names a proxy may pass through in
  the `Host` header (`tailscale serve` and many nginx setups do), which the
  loopback bind's DNS-rebinding pin would otherwise reject. Setting it also
  marks the hub as reachable from other machines, so it requires a token like
  a network bind, and `--no-token` is refused.

  **Configure a token whenever anything forwards to the hub.** A loopback hub
  serving without one refuses requests carrying the usual proxy headers
  (`X-Forwarded-*`, `X-Real-IP`, `X-Client-IP`, `X-Original-Host`,
  `CF-Connecting-IP`, `True-Client-IP`, `Forwarded`, `Via`, `Tailscale-*`), but
  that check is best effort. An nginx `proxy_pass` that rewrites `Host` to
  `127.0.0.1` and adds no headers, or a TCP forwarder such as `ssh -R`, `socat`,
  HAProxy in TCP mode or `tailscale serve --tcp`, makes a tokenless hub public
  with nothing for it to detect.
- **Backups** are now your storage backend's responsibility (Milvus / Zilliz
  Cloud backups, Qdrant snapshots, or Postgres backups) rather than a single
  laptop's palace directory.

## One-command deployments

The repo ships ready-to-edit deployment files under
[`deploy/`](https://github.com/MemPalace/mempalace/tree/main/deploy):

**Docker Compose (server + Qdrant):**

```bash
cp deploy/server.env.example deploy/.env      # set MEMPALACE_MCP_HTTP_TOKEN
docker compose -f deploy/docker-compose.server.yml --env-file deploy/.env up -d
```

This brings up a Qdrant container and a MemPalace server running
`serve --host 0.0.0.0 --backend qdrant`, with a `/healthz` healthcheck and
persistent volumes. Embeddings stay local to the MemPalace container. The
bearer token reaches the server as a Compose secret, a file under
`/run/secrets`, so it is not in the container's environment and
`docker inspect` does not show it.

**systemd:**

`deploy/mempalace-server.service` is a hardened unit template
(`NoNewPrivileges`, `ProtectSystem=strict`, dedicated user) that runs
`mempalace serve` with its config from `/etc/mempalace/server.env`. Install
steps are in the file's header comment.

**launchd (macOS):**

`deploy/com.mempalace.server.plist` is a LaunchAgent template that runs
`mempalace serve` on loopback at login. Install steps are in the file's header
comment.

It sets `ProcessType` to `Interactive`, which matters more than it looks.
`launchd.plist(5)`: "If left unspecified, the system will apply light resource
limits to the job, throttling its CPU usage and I/O bandwidth." A throttled
server still answers, just slowly and erratically, so it reads as MemPalace
being slow rather than as a launchd policy. Check a running agent with
`ps -o pri= -p <pid>`: a throttled job sits at `PRI 20` where a normal process
sits at `31`, while `nice` stays `0` in both cases, so `nice` and `renice` give
no hint.

One more launchd difference: the job gets the minimal
`/usr/bin:/bin:/usr/sbin:/sbin` PATH rather than your shell's, so
`ProgramArguments` needs the absolute path to `mempalace` (`which mempalace`
prints it).
## Secrets from files

The bearer token and the Qdrant API key can be read from a file rather than
from the environment, so they do not appear in `docker inspect`,
`docker compose config`, or the process environment:

| Variable | Instead of |
|---|---|
| `MEMPALACE_MCP_HTTP_TOKEN_FILE` | `MEMPALACE_MCP_HTTP_TOKEN` |
| `MEMPALACE_QDRANT_API_KEY_FILE` | `MEMPALACE_QDRANT_API_KEY` |

Each names a file whose contents are the secret; a trailing newline is
ignored. This is the `_FILE` convention of the official postgres and mysql
images, and it fits Docker Compose secrets (`/run/secrets/<name>`, which
`deploy/docker-compose.server.yml` uses for the token) and systemd's
`LoadCredential=` (`%d/<name>`):

```ini
# in the [Service] section of the unit
LoadCredential=mempalace_mcp_http_token:/etc/mempalace/token
Environment=MEMPALACE_MCP_HTTP_TOKEN_FILE=%d/mempalace_mcp_http_token
```

Set one form or the other. MemPalace refuses to start when both are set, or
when the file cannot be read or is empty, rather than falling back to running
without the secret. An empty value counts as unset. `mempalace serve --token`
still takes precedence over both, as it does over the variable today.

`mempalace serve` passes a token file on to the server by path, including the
stored token it reuses or generates for a bind that requires one, so the token
stays out of the server process's environment too. A token given with `--token` or as
`MEMPALACE_MCP_HTTP_TOKEN` is passed as before.

## See also

- [MCP Integration](/guide/mcp-integration) — the tools clients get once connected
- [Configuration](/guide/configuration) — config file, identity, environment variables
- [Local Models](/guide/local-models) — keeping embedding and any LLM assist local
