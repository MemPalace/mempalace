"""Shared service operations used by daemon-backed entry points.

The MCP server remains the owner of MCP transport details. This module owns the
small, transport-neutral execution surface the daemon needs: classify known
tools and execute durable background jobs without printing directly to the
caller's terminal.
"""

from __future__ import annotations

import contextlib
import functools
import io
import os
import sys
from typing import Any

from .config import MempalaceConfig
from .tool_capabilities import classify_tool

_EXPLICIT_BACKEND_ENV = "MEMPALACE_BACKEND_EXPLICIT"
_PALACE_PATH_ENV = "MEMPALACE_PALACE_PATH"


def _restores_palace_env(fn):
    """Restore ``MEMPALACE_PALACE_PATH`` after the call that stamped it.

    Each ``run_*`` entrypoint sets the variable so downstream config resolution sees THIS
    call's palace. In the daemon that costs nothing — one call, one process. In any process
    that makes two calls it leaks: ``config.py`` reads this variable with priority OVER the
    config file, so the first call's palace silently becomes the second caller's, and a
    tmpdir palace that has since been removed reads back as ``PalaceNotFoundError`` from an
    unrelated code path.

    ``daemon.py`` already saves and restores exactly these keys around its own dispatch.
    This gives the service entrypoints the same discipline.
    """

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        previous = os.environ.get(_PALACE_PATH_ENV)
        try:
            return fn(*args, **kwargs)
        finally:
            if previous is None:
                os.environ.pop(_PALACE_PATH_ENV, None)
            else:
                os.environ[_PALACE_PATH_ENV] = previous

    return _wrapped


_BACKEND_ENV = "MEMPALACE_BACKEND"
# Env vars a job may mutate via _apply_backend / palace_path injection. They are
# snapshotted per job and restored afterward so a job that switches the backend
# (e.g. qdrant) cannot poison every later job in the same daemon process —
# including mcp_tool jobs, which read MempalaceConfig (and thus the leaked env).
_PER_JOB_ENV = (_PALACE_PATH_ENV, _BACKEND_ENV, _EXPLICIT_BACKEND_ENV)


def _apply_backend(backend: str | None) -> None:
    if not backend:
        return
    backend_name = str(backend).strip().lower()
    from .backends import get_backend_class

    get_backend_class(backend_name)
    os.environ[_EXPLICIT_BACKEND_ENV] = backend_name
    os.environ[_BACKEND_ENV] = backend_name


def _capture(fn):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        result = fn()
    return result, stdout.getvalue(), stderr.getvalue()


def execute_job(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Execute one daemon job and return a JSON-serializable result."""

    def _run():
        if kind == "mine":
            return run_mine(payload)
        if kind == "sync":
            return run_sync(payload)
        if kind == "unmine":
            return run_unmine(payload)
        if kind == "sweep":
            return run_sweep(payload)
        if kind == "diary_write":
            return run_diary_write(payload)
        if kind == "mcp_tool":
            return run_mcp_tool(payload)
        return {"success": False, "error": f"unknown daemon job kind: {kind}", "exit_code": 2}

    # Per-job env isolation: snapshot the backend/palace env vars and restore
    # them after the job so one job's _apply_backend / palace_path injection
    # can't leak into the next job in the same long-lived process.
    saved_env = {key: os.environ.get(key) for key in _PER_JOB_ENV}
    try:
        result, stdout, stderr = _capture(_run)
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    if result is None:
        result = {}
    if not isinstance(result, dict):
        result = {"success": True, "value": result}
    result.setdefault("success", True)
    result.setdefault("exit_code", 0 if result.get("success") else 1)
    if stdout:
        result["stdout"] = stdout
    if stderr:
        result["stderr"] = stderr
    return result


@_restores_palace_env
def run_mine(payload: dict[str, Any]) -> dict[str, Any]:
    """Run the same mine operation as the CLI, without daemon transport concerns."""
    palace_path = os.path.abspath(
        os.path.expanduser(payload.get("palace_path") or MempalaceConfig().palace_path)
    )
    os.environ["MEMPALACE_PALACE_PATH"] = palace_path
    _apply_backend(payload.get("backend"))

    source = payload.get("source") or payload.get("dir")
    source_adapter = payload.get("source_adapter")
    mode = payload.get("mode") or "projects"
    wing = payload.get("wing")
    agent = payload.get("agent") or "mempalace"
    limit = int(payload.get("limit") or 0)
    dry_run = bool(payload.get("dry_run"))

    raw_files = payload.get("files")
    files = None

    if raw_files is not None:
        if source_adapter:
            return {
                "success": False,
                "error": ("mine files payload cannot be combined with a source adapter"),
                "exit_code": 2,
            }

        if mode != "projects":
            return {
                "success": False,
                "error": "mine files payload is supported only in projects mode",
                "exit_code": 2,
            }

        if not isinstance(raw_files, list):
            return {
                "success": False,
                "error": "mine files payload must be a list",
                "exit_code": 2,
            }

        if not isinstance(source, str) or not source.strip():
            return {
                "success": False,
                "error": "mine source is required when files are provided",
                "exit_code": 2,
            }

        from pathlib import Path

        project_root = Path(source).expanduser().resolve(strict=False)
        files = []

        for index, raw_file in enumerate(raw_files):
            if not isinstance(raw_file, str) or not raw_file.strip():
                return {
                    "success": False,
                    "error": (
                        "mine files payload entries must be non-empty strings; "
                        f"invalid entry at index {index}"
                    ),
                    "exit_code": 2,
                }

            candidate = Path(raw_file).expanduser()
            if not candidate.is_absolute():
                candidate = project_root / candidate

            resolved_file = candidate.resolve(strict=False)

            try:
                resolved_file.relative_to(project_root)
            except ValueError:
                return {
                    "success": False,
                    "error": (
                        f"mine files payload contains a path outside the project root: {raw_file}"
                    ),
                    "exit_code": 2,
                }

            files.append(resolved_file)

    if payload.get("redetect_origin") and not source_adapter:
        from .cli import _run_pass_zero

        _run_pass_zero(project_dir=source, palace_dir=palace_path, llm_provider=None)

    from .daemon import LOCK_REFUSAL_ERROR_CLASS
    from .palace import MineAlreadyRunning, MineFileErrors, MineValidationError

    try:
        if source_adapter:
            from .cli import mine_source_adapter

            mine_source_adapter(
                source_name=source_adapter,
                source_path=source,
                palace_path=palace_path,
                dry_run=dry_run,
                project=wing,
                related_drawer_id=payload.get("related_drawer_id"),
                explicit_palace=bool(payload.get("explicit_palace")),
            )
        elif mode == "convos":
            from .convo_miner import mine_convos

            mine_convos(
                convo_dir=source,
                palace_path=palace_path,
                wing=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                extract_mode=payload.get("extract") or "exchange",
                include_subagents=bool(payload.get("include_subagents")),
                keep_wing=bool(payload.get("keep_wing")),
            )
        elif mode == "extract":
            from .format_miner import mine_formats

            mine_formats(
                format_dir=source,
                palace_path=palace_path,
                wing=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
            )
        elif mode == "projects":
            include_ignored = payload.get("include_ignored") or []
            from .miner import mine

            mine(
                project_dir=source,
                palace_path=palace_path,
                wing_override=wing,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                respect_gitignore=not bool(payload.get("no_gitignore")),
                include_ignored=include_ignored,
                max_chunks_per_file=payload.get("max_chunks_per_file"),
                files=files,
            )
        else:
            return {"success": False, "error": f"invalid mine mode: {mode}", "exit_code": 2}
    except MineAlreadyRunning as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_class": LOCK_REFUSAL_ERROR_CLASS,
            "exit_code": 1,
        }
    except MineFileErrors as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_class": "MineFileErrors",
            "files_failed": len(exc.failed_files),
            "exit_code": 1,
        }
    except MineValidationError as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_class": "MineValidationError",
            "exit_code": 1,
        }
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        return {
            "success": code == 0,
            "error": str(exc),
            "error_class": "SystemExit",
            "exit_code": code,
        }
    except Exception as exc:
        return {"success": False, "error": f"mine failed: {exc}", "exit_code": 1}

    result_mode = "source" if source_adapter else mode
    return {
        "success": True,
        "kind": "mine",
        "mode": result_mode,
        "dry_run": dry_run,
        "exit_code": 0,
    }


@_restores_palace_env
def run_sweep(payload: dict[str, Any]) -> dict[str, Any]:
    """Run transcript sweep through the daemon worker."""

    palace_path = os.path.abspath(
        os.path.expanduser(payload.get("palace_path") or MempalaceConfig().palace_path)
    )
    os.environ["MEMPALACE_PALACE_PATH"] = palace_path
    _apply_backend(payload.get("backend"))

    target_raw = payload.get("target")
    if not isinstance(target_raw, str) or not target_raw.strip():
        return {
            "success": False,
            "error": "sweep target must be a non-empty path",
            "exit_code": 2,
        }

    target = os.path.abspath(os.path.expanduser(target_raw))

    from .daemon import LOCK_REFUSAL_ERROR_CLASS
    from .palace import MineAlreadyRunning
    from .sweeper import sweep, sweep_directory

    try:
        if os.path.isfile(target):
            result = sweep(target, palace_path)
            print(
                f" Swept {target}: +{result['drawers_added']} new, "
                f"{result['drawers_already_present']} already present, "
                f"{result['drawers_skipped']} skipped (< cursor)."
            )
        elif os.path.isdir(target):
            result = sweep_directory(target, palace_path)
            print(
                f" Swept {result['files_succeeded']}/"
                f"{result['files_attempted']} files from {target}: "
                f"+{result['drawers_added']} new, "
                f"{result['drawers_already_present']} already present, "
                f"{result['drawers_skipped']} skipped (< cursor)."
            )
        else:
            return {
                "success": False,
                "error": f"Not a file or directory: {target}",
                "exit_code": 1,
            }
    except MineAlreadyRunning as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_class": LOCK_REFUSAL_ERROR_CLASS,
            "exit_code": 1,
        }
    except Exception as exc:
        return {
            "success": False,
            "error": f"sweep failed: {exc}",
            "exit_code": 1,
        }

    failures = result.get("failures") or []
    if failures:
        print(
            f" WARNING: {len(failures)} file(s) failed to sweep - see stderr / logs for details.",
            file=sys.stderr,
        )
        return {
            "success": False,
            "kind": "sweep",
            "target": target,
            "result": result,
            "error": f"{len(failures)} file(s) failed to sweep",
            "exit_code": 2,
        }

    return {
        "success": True,
        "kind": "sweep",
        "target": target,
        "result": result,
        "exit_code": 0,
    }


@_restores_palace_env
def run_sync(payload: dict[str, Any]) -> dict[str, Any]:
    """Run sync and render the same operator-facing summary shape as the CLI."""
    palace_path = os.path.abspath(
        os.path.expanduser(payload.get("palace_path") or MempalaceConfig().palace_path)
    )
    os.environ["MEMPALACE_PALACE_PATH"] = palace_path
    _apply_backend(payload.get("backend"))

    from .backends import detect_backend_for_path
    from .daemon import LOCK_REFUSAL_ERROR_CLASS
    from .palace import MineAlreadyRunning, _backend_artifact_label, resolve_backend_name

    if not os.path.isdir(palace_path):
        print(f"\n  No palace found at {palace_path}")
        return {"success": True, "exit_code": 0}

    try:
        backend_name = resolve_backend_name(palace_path)
    except Exception as exc:
        return {
            "success": False,
            "error": f"Could not resolve palace backend: {exc}",
            "exit_code": 1,
        }

    if detect_backend_for_path(palace_path) is None:
        print(
            f"\n  Palace dir at {palace_path} exists but has no "
            f"{_backend_artifact_label(backend_name)} yet."
        )
        print("  Run: mempalace mine <dir>")
        return {"success": True, "exit_code": 0}

    project_dirs = []
    if payload.get("dir"):
        project_dirs.append(os.path.expanduser(str(payload["dir"])))
    project_dirs.extend(os.path.expanduser(str(root)) for root in payload.get("root") or [])
    project_dirs = project_dirs or None
    dry_run = bool(payload.get("dry_run", True))

    print(f"\n{'=' * 55}")
    print("  MemPalace Sync -- Gitignore-aware drawer prune")
    print(f"{'=' * 55}")
    print(f"  Palace:   {palace_path}")
    if payload.get("wing"):
        print(f"  Wing:     {payload['wing']}")
    if project_dirs:
        for project_dir in project_dirs:
            print(f"  Project:  {project_dir}")
    print(
        "  Mode:     DRY RUN (no deletions)" if dry_run else "  Mode:     APPLY (deleting drawers)"
    )
    print(f"{'-' * 55}\n")

    try:
        from .sync import sync_palace
        from .wal import _wal_log

        report = sync_palace(
            palace_path=palace_path,
            project_dirs=project_dirs,
            wing=payload.get("wing"),
            dry_run=dry_run,
            wal_log=_wal_log,
        )
    except MineAlreadyRunning as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_class": LOCK_REFUSAL_ERROR_CLASS,
            "exit_code": 1,
        }
    except ValueError as exc:
        return {"success": False, "error": str(exc), "exit_code": 2}
    except Exception as exc:
        return {"success": False, "error": f"sync failed: {exc}", "exit_code": 1}

    removed_suffix = "(would remove)" if dry_run else "(removed)"
    print(f"  Scanned:        {report['scanned']}")
    print(f"  Kept:           {report['kept']}")
    print(f"  Gitignored:     {report['gitignored']}  {removed_suffix}")
    print(f"  Missing:        {report['missing']}  {removed_suffix}")
    print(f"  Unresolved:     {report['unresolved']}  (kept)")
    print(f"  No source:      {report['no_source']}  (kept)")
    print(f"  Out of scope:   {report['out_of_scope']}  (kept)")
    if report.get("preserved"):
        print(
            f"  Preserved:      {report['preserved']}  (kept: conversation, diary or manual memory)"
        )

    by_source = report.get("by_source") or {}
    if by_source:
        top = sorted(by_source.items(), key=lambda kv: -kv[1])[:5]
        label = "Top sources to remove" if dry_run else "Top sources removed"
        print(f"\n  {label}:")
        for src, n in top:
            print(f"    {src}  ({n})")

    if report["unresolved"]:
        print("\n  Unresolved drawers are kept: nothing here could show their source file is gone.")
        unresolved_sources = report.get("unresolved_by_source") or {}
        if unresolved_sources:
            top = sorted(unresolved_sources.items(), key=lambda kv: -kv[1])[:5]
            for src, n in top:
                print(f"    {src}  ({n})")
            rest = len(unresolved_sources) - len(top)
            if rest:
                print(f"    and {rest} more source file(s)")

    if dry_run:
        if report["gitignored"] + report["missing"] > 0:
            print("\n  Re-run with --apply to commit these deletions.")
    else:
        print(
            f"\n  Removed {report['removed_drawers']} drawers, {report['removed_closets']} closets."
        )

    print(f"\n{'=' * 55}\n")
    return {"success": True, "report": report, "exit_code": 0}


@_restores_palace_env
def run_unmine(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute a source-scoped unmine under the same writer lease as sync."""
    palace_path = os.path.abspath(
        os.path.expanduser(payload.get("palace_path") or MempalaceConfig().palace_path)
    )
    os.environ["MEMPALACE_PALACE_PATH"] = palace_path
    _apply_backend(payload.get("backend"))

    from .daemon import LOCK_REFUSAL_ERROR_CLASS
    from .palace import MineAlreadyRunning
    from .source_delete import print_unmine_report
    from .sync import unmine_source
    from .wal import _wal_log, _wal_result

    try:
        report = unmine_source(
            palace_path,
            payload.get("source_file"),
            wing=payload.get("wing"),
            dry_run=payload.get("dry_run", True),
            fallback_source_file=payload.get("fallback_source_file"),
            wal_log=_wal_log,
            wal_result=_wal_result,
        )
    except MineAlreadyRunning as exc:
        return {
            "success": False,
            "error": str(exc),
            "error_class": LOCK_REFUSAL_ERROR_CLASS,
            "exit_code": 1,
        }
    except ValueError as exc:
        return {"success": False, "error": str(exc), "exit_code": 2}
    except Exception as exc:
        return {"success": False, "error": str(exc), "exit_code": 1}
    print_unmine_report(report)
    if report["success"] is not True:
        return {"success": False, "report": report, "error": report["error"], "exit_code": 1}
    return {"success": True, "report": report, "exit_code": 0}


@_restores_palace_env
def run_diary_write(payload: dict[str, Any]) -> dict[str, Any]:
    palace_path = payload.get("palace_path")
    if palace_path:
        os.environ["MEMPALACE_PALACE_PATH"] = os.path.abspath(os.path.expanduser(palace_path))
    _apply_backend(payload.get("backend"))

    from .mcp_server import tool_diary_write

    result = tool_diary_write(
        agent_name=payload.get("agent_name") or "mempalace",
        entry=payload.get("entry") or "",
        topic=payload.get("topic") or "general",
        wing=payload.get("wing") or "",
        **(
            {"idempotency_key": payload["idempotency_key"]}
            if payload.get("idempotency_key")
            else {}
        ),
    )
    if not isinstance(result, dict):
        return {"success": False, "error": "Malformed diary write result", "exit_code": 1}
    result = dict(result)
    success = result.get("success")
    if success is not True and success is not False:
        # No proof of a completed write or a pre-write lock refusal. Do not
        # let execute_job invent success, or let the daemon retry this write.
        result["success"] = False
        result["error_class"] = "InvalidDiaryResult"
        result.setdefault("error", "Diary write returned no boolean success")
    result.setdefault("exit_code", 0 if result["success"] else 1)
    return result


_MCP_USAGE_ERROR_CODES = frozenset({-32600, -32601, -32602, -32700})


def _daemon_result_from_mcp_refusal(error: dict[str, Any]) -> dict[str, Any]:
    """Turn a refused or failed tools/call into a failed daemon job result.

    A peer writer holding the palace is the same deferral as the write lock
    held by another process, so it carries that ``error_class`` and the worker
    retries it later instead of dead-lettering the write.
    """
    code = error.get("code")
    data = error.get("data") if isinstance(error.get("data"), dict) else {}
    out: dict[str, Any] = {
        "success": False,
        "error": str(data.get("message") or error.get("message") or "MCP tool call failed"),
        "exit_code": 2 if code in _MCP_USAGE_ERROR_CODES else 1,
        "jsonrpc_code": code,
    }
    for key in ("tool", "error_class"):
        if data.get(key):
            out[key] = data[key]
    if data.get("failure_kind") == "peer_contention":
        from .daemon import LOCK_REFUSAL_ERROR_CLASS

        out["error_class"] = LOCK_REFUSAL_ERROR_CLASS
    return out


@_restores_palace_env
def run_mcp_tool(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute an MCP tool by name over the daemon queue.

    The daemon is a durable, retried write surface — not a general MCP transport.
    Restrict ``mcp_tool`` to write-classified tools only: read tools would
    exfiltrate verbatim palace content into the queue DB and the job result,
    and maintenance tools already have their own dedicated kinds (mine/sync).

    Dispatch goes through ``mcp_server.call_tool``, the tools/call path of
    ``handle_request``, so the read-only, sqlite-integrity, stale-library,
    diverged-index, and peer-writer gates run, and argument filtering and type
    coercion match a real tools/call.

    A payload carrying ``daemon_forward.MCP_REPLY_FLAG`` comes from an MCP
    server that handed this call over because the daemon owns the palace. Its
    result also keeps the tool's own return value, or the JSON-RPC error the
    call was refused with, so that server can answer its client exactly as a
    local call would have. Such a call is not ``internal``: the client sees
    what it would have seen locally, not the daemon's fuller error text.
    """
    from .daemon_forward import MCP_ERROR_KEY, MCP_REPLY_FLAG, MCP_RESULT_KEY

    reply_as_mcp = bool(payload.get(MCP_REPLY_FLAG))
    name = payload.get("name")
    arguments = payload.get("arguments") or {}
    if not isinstance(arguments, dict):
        return {"success": False, "error": "arguments must be an object", "exit_code": 2}
    classification = classify_tool(name) if name else "unknown"
    if classification != "write":
        return {
            "success": False,
            "error": f"daemon mcp_tool only accepts write tools; {name!r} is {classification}",
            "exit_code": 2,
        }
    from . import mcp_server

    # A daemon serves the one palace it was started for. Point the server at it
    # as --palace would, which is also what puts knowledge-graph writes beside
    # that palace rather than in the per-user default graph. The decorator
    # restores the environment variable; the server's --palace flag stays raised
    # for the daemon's lifetime, as it would for a server started with --palace.
    mcp_server._apply_server_flags(palace=payload.get("palace_path"))

    if name not in mcp_server.TOOLS:
        return {"success": False, "error": f"unknown MCP tool: {name}", "exit_code": 2}
    refusal, result = mcp_server.call_tool(
        "daemon-mcp-tool", {"name": name, "arguments": arguments}, internal=not reply_as_mcp
    )
    if refusal is not None:
        out = _daemon_result_from_mcp_refusal(refusal["error"])
        if reply_as_mcp:
            out[MCP_ERROR_KEY] = refusal["error"]
        return out
    if reply_as_mcp:
        # Copied before the success/exit_code keys below are added to it.
        reply = dict(result) if isinstance(result, dict) else result
        out = _mcp_tool_job_result(result)
        out[MCP_RESULT_KEY] = reply
        return out
    return _mcp_tool_job_result(result)


def _mcp_tool_job_result(result: Any) -> dict[str, Any]:
    """Shape a tool's raw return value as an ``mcp_tool`` job result."""
    if isinstance(result, dict):
        # Several write tools signal failure with a bare {"error": ...} and no
        # explicit success flag (e.g. tool_create_tunnel / tool_delete_tunnel
        # validation paths). Infer failure from the "error" key so the daemon
        # does not persist a failed write as succeeded with exit_code 0.
        if "success" not in result:
            result["success"] = "error" not in result
        result.setdefault("exit_code", 0 if result.get("success") else 1)
        return result
    return {"success": True, "value": result, "exit_code": 0}


def print_job_result(result: dict[str, Any]) -> int:
    """Replay daemon output; only an explicit boolean success can exit zero."""
    if not isinstance(result, dict):
        print("mempalace: malformed daemon result", file=sys.stderr)
        return 1
    stdout = result.get("stdout")
    stderr = result.get("stderr")
    if stdout:
        print(stdout, end="")
    if stderr:
        print(stderr, end="", file=sys.stderr)
    succeeded = result.get("success") is True
    if not succeeded and result.get("error") and not stderr:
        print(f"mempalace: {result['error']}", file=sys.stderr)
    code = result.get("exit_code", 0 if succeeded else 1)
    # POSIX truncates exit statuses to eight bits: 256 would become success.
    # A supplied null, bool, string or float is not an integer exit status.
    if type(code) is not int or not 0 <= code <= 255:
        return 1
    return code if succeeded or code else 1
