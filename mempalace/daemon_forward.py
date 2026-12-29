"""Hand a refused MCP write to the daemon that owns the palace.

An MCP server that cannot take the palace writer lease refuses every mutating
tool. When the lease belongs to the palace's own registered daemon, that refusal
never clears: the daemon keeps the lease for its whole life. The daemon already
runs write tools through its ``mcp_tool`` job kind, so instead of refusing, the
call is queued there and its result returned as if it had run here.

The rules, all of which fall back to the caller's ordinary refusal:

* Only the daemon registered for this palace, alive, answering ``/health``
  with the same pid and palace, and whose pid is the one recorded in the lock
  file, is a forwarding target. An unknown, dead, or different holder is not.
  Neither is this process: the daemon must never queue a job for itself.
* Only ``write``-classified tools; maintenance tools have their own job kinds.
* The submit is sent once and never repeated. A submit the daemon provably did
  not accept (it answered with an HTTP error, or the request never finished
  sending) leaves the caller to refuse. One whose fate is unknown (the reply
  was lost), or a job that does not finish within the wait, is reported as
  possibly applied, never as a refusal, because a client that retries a
  refusal could apply the write twice.
* Nothing here ever writes the palace locally.

``MEMPALACE_HUB_FORWARD=0`` turns this off along with hub forwarding.
"""

from __future__ import annotations

import logging
import os
import urllib.error
from typing import Any, Mapping, Optional

from .hub_client import forwarding_disabled
from .tool_capabilities import classify_tool

logger = logging.getLogger(__name__)

# Payload flag asking the daemon's mcp_tool job to keep the exact reply.
MCP_REPLY_FLAG = "mcp_reply"
# Payload key naming the MCP client whose write this is (attribution only).
MCP_CLIENT_KEY = "mcp_client"
# Job-result keys carrying that reply: the tool's own result, or the JSON-RPC
# error object a refused call answered with.
MCP_RESULT_KEY = "mcp_result"
MCP_ERROR_KEY = "mcp_error"

# How long a forwarded call waits for its job. The daemon runs jobs one at a
# time, so this also covers a short queue ahead of it.
FORWARD_WAIT_SECONDS = 60.0
_HEALTH_TIMEOUT_SECONDS = 2.0

# What execute_job/run_mcp_tool add around a tool result. Stripped only for a
# daemon too old to send MCP_RESULT_KEY.
_JOB_ENVELOPE_KEYS = frozenset({"exit_code", "stdout", "stderr", MCP_RESULT_KEY, MCP_ERROR_KEY})

_announced_pids: set = set()


class NotForwarded(Exception):
    """The call was not handed to a daemon; the caller keeps its refusal."""


def lease_holder_is_daemon(palace_path: Optional[str], holder_pid: Optional[int]) -> bool:
    """Whether ``holder_pid`` is the live daemon registered for this palace.

    Reads only the daemon's registration files and the process table, no
    network, so a contended call can afford it. Never true for this process.
    """
    if not palace_path or not isinstance(holder_pid, int) or holder_pid <= 0:
        return False
    if holder_pid == os.getpid() or forwarding_disabled():
        return False
    try:
        from . import daemon

        state, pid = daemon._registration_state(daemon.canonical_palace_path(palace_path))
    except Exception:
        logger.debug("daemon registration unreadable", exc_info=True)
        return False
    return state == "live" and pid == holder_pid


def _submit_not_accepted(exc: BaseException) -> bool:
    """Whether a failed submit provably left nothing queued.

    The client raises ``DaemonNotAccepted`` when the listener was not reached
    or did not prove it is the daemon, when sending failed before the daemon
    had the whole body, and when it answered with an error status; ``/jobs``
    answers 202 only after the job is queued. Anything else (a timeout or
    reset while waiting for the reply, a reply that cannot be read) may follow
    a successful enqueue. A urllib connect or HTTP error means the same.
    """
    from . import daemon

    if isinstance(exc, daemon.DaemonNotAccepted):
        return True
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    return isinstance(cause, urllib.error.URLError)


def _rpc_error(req_id, error: Mapping[str, Any]) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": dict(error)}


def _outcome_unknown(
    req_id,
    tool_name: str,
    palace_path: str,
    daemon_pid: int,
    job_id: Optional[str],
    job_state: str,
) -> dict:
    """The error for a forwarded write that may still be applied."""
    if job_state == "queued":
        message = "Write queued in the palace daemon; it has not run yet"
    else:
        message = "Write forwarded to the palace daemon did not report an outcome"
    return _rpc_error(
        req_id,
        {
            "code": -32000,
            "message": message,
            "data": {
                "tool": tool_name,
                "palace": palace_path,
                "daemon_pid": daemon_pid,
                "job_id": job_id,
                "job_state": job_state,
                "failure_kind": "forwarded_outcome_unknown",
                "hint": (
                    "The palace daemon owns this palace's writes and this call was "
                    "handed to it. It may still apply the write, so do not retry "
                    "blindly: a retry could apply it twice. Check `mempalace daemon "
                    "jobs` for this job's outcome."
                ),
            },
        },
    )


def _answer_from_job(req_id, tool_name: str, palace_path: str, daemon_pid: int, job: dict):
    """Turn a finished or parked daemon job back into ``(error_response, result)``."""
    state = str(job.get("state") or "unknown")
    job_id = job.get("id")
    result = job.get("result")
    if state in ("succeeded", "failed") and isinstance(result, dict):
        error = result.get(MCP_ERROR_KEY)
        if isinstance(error, dict):
            return _rpc_error(req_id, error), None
        if MCP_RESULT_KEY in result:
            return None, result[MCP_RESULT_KEY]
        # A daemon whose mcp_tool job predates MCP_REPLY_FLAG.
        if "jsonrpc_code" in result:
            return _rpc_error(
                req_id,
                {"code": result["jsonrpc_code"], "message": str(result.get("error") or "")},
            ), None
        crashed = isinstance(job.get("error"), dict) and "error_class" in job["error"]
        if state == "succeeded" or not crashed:
            return None, {k: v for k, v in result.items() if k not in _JOB_ENVELOPE_KEYS}
    # Cancelled by a daemon shutdown, parked behind the lock, or a worker
    # crash: whether the write landed is not known here.
    return _outcome_unknown(req_id, tool_name, palace_path, daemon_pid, job_id, state), None


def forward_write(
    palace_path: Optional[str],
    req_id,
    tool_name: str,
    arguments: Mapping[str, Any],
    holder_pid: Optional[int],
    *,
    wait_seconds: Optional[float] = None,
    client_name: str = "",
):
    """Run one refused write in the palace's daemon.

    Returns ``(error_response, result)`` shaped like ``call_tool``'s return.
    Raises :class:`NotForwarded` when no forward happened and nothing was
    queued, so the caller's refusal still stands. ``client_name`` is the MCP
    client the write is attributed to.
    """
    if classify_tool(tool_name) != "write":
        raise NotForwarded(f"{tool_name} is not a daemon-forwardable write tool")
    if not lease_holder_is_daemon(palace_path, holder_pid):
        raise NotForwarded("the lease holder is not this palace's registered daemon")

    from . import daemon

    canonical = daemon.canonical_palace_path(palace_path)
    try:
        client = daemon.DaemonClient(canonical)
        health = client.health(timeout=_HEALTH_TIMEOUT_SECONDS)
    except Exception as exc:
        raise NotForwarded(f"palace daemon did not answer: {exc}") from exc
    if not (
        isinstance(health, dict)
        and health.get("ok") is True
        and health.get("worker_alive") is True
        and health.get("pid") == holder_pid
        and isinstance(health.get("palace_path"), str)
        and daemon.palace_key(health["palace_path"]) == daemon.palace_key(canonical)
    ):
        raise NotForwarded("palace daemon is not the healthy lease holder for this palace")

    if holder_pid not in _announced_pids:
        _announced_pids.add(holder_pid)
        logger.info(
            "Palace daemon pid %s owns the writer lease; forwarding mutating tools to it",
            holder_pid,
        )

    payload = {
        "name": tool_name,
        "arguments": dict(arguments),
        "palace_path": canonical,
        MCP_REPLY_FLAG: True,
    }
    if client_name:
        payload[MCP_CLIENT_KEY] = client_name
    try:
        job_id = client.submit("mcp_tool", payload)["id"]
    except Exception as exc:
        if _submit_not_accepted(exc):
            raise NotForwarded(f"palace daemon did not accept the write: {exc}") from exc
        logger.warning("Forwarded %s to daemon pid %s; its reply was lost", tool_name, holder_pid)
        return _outcome_unknown(req_id, tool_name, canonical, holder_pid, None, "unknown"), None

    wait = FORWARD_WAIT_SECONDS if wait_seconds is None else wait_seconds
    try:
        job = client.wait(job_id, timeout=wait, stop_on_lock_deferral=True)
    except daemon.DaemonWaitTimeout as exc:
        return _outcome_unknown(req_id, tool_name, canonical, holder_pid, job_id, exc.state), None
    except Exception:
        logger.warning(
            "Lost track of forwarded %s job %s in daemon pid %s",
            tool_name,
            job_id,
            holder_pid,
            exc_info=True,
        )
        return _outcome_unknown(req_id, tool_name, canonical, holder_pid, job_id, "unknown"), None
    return _answer_from_job(req_id, tool_name, canonical, holder_pid, job)
