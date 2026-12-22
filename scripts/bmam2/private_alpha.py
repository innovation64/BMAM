"""Private-alpha operator CLI for the host-process path.

Three subcommands wrap ``run_api.py`` for operators who are NOT
running docker compose or systemd:

    start    daemonize run_api.py, write PID file, redirect logs
    stop     SIGTERM the recorded PID; escalate to SIGKILL after
             a graceful-shutdown window; clean the PID file
    status   PID, port, log path, healthz one-liner; with
             ``--api-key`` also probes
             /v1/system/productization for a quick auth/scope
             readout

The compose path (``make alpha-up``,
``compose.private-alpha.yml``) and the systemd unit
(``deploy/systemd/bmam-alpha.service``) already give operators
supervision and auto-restart; this CLI is for the no-docker /
no-systemd dev-box case where today's only option is bare
``python run_api.py`` with no PID/log/status story.

Defaults:

    PID file:  data/.private_alpha.pid
    log file:  data/logs/private_alpha.log
    port:      8100   (matches compose; override with --port
                       or BMAM_API_PORT env)
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional


DEFAULT_PORT: int = 8100
DEFAULT_HOST: str = "127.0.0.1"
DEFAULT_PID_FILE = Path("data/.private_alpha.pid")
DEFAULT_LOG_FILE = Path("data/logs/private_alpha.log")

# How long to wait after a successful Popen for /healthz to
# answer 200 before declaring the start "warm". Boots are not
# instant — the coordinator imports a chunk of brain code.
START_HEALTH_TIMEOUT_S: float = 20.0
START_HEALTH_POLL_S:    float = 0.5

# How long after SIGTERM to wait before escalating.
STOP_GRACE_S: float = 10.0
STOP_POLL_S:  float = 0.5


# --------------------------------------------------------------- #
# Subcommand handlers                                             #
# --------------------------------------------------------------- #

def cmd_start(args) -> int:
    pid_path = Path(args.pid_file)
    log_path = Path(args.log_file)
    port = args.port

    if _is_running(pid_path):
        existing = _read_pid(pid_path)
        print(
            f"already running (pid={existing}); use `stop` first "
            f"or remove {pid_path} if it is stale.",
            file=sys.stderr,
        )
        return 2

    # Stale pid file from a crashed previous run is fine to drop.
    if pid_path.is_file():
        pid_path.unlink()

    pid_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    # Only set our defaults when not already in the environment so
    # operator overrides (BMAM_API_PORT=9000) keep working.
    env.setdefault("BMAM_API_PORT", str(port))
    env.setdefault("BMAM_API_HOST", DEFAULT_HOST)

    # Append, never truncate — operators reading old logs after a
    # crash would otherwise lose the prior session's output.
    log_fp = log_path.open("a", encoding="utf-8")
    log_fp.write(
        f"\n=== private_alpha CLI start at "
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
        f"(port={port}) ===\n"
    )
    log_fp.flush()

    # start_new_session=True so the child detaches from this CLI's
    # process group; SIGINT to the CLI no longer kills the API.
    proc = subprocess.Popen(
        [sys.executable, "run_api.py"],
        env=env,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        cwd=str(Path.cwd()),
    )
    pid_path.write_text(str(proc.pid), encoding="utf-8")

    # Block briefly until /healthz answers, so `start` exits
    # zero only when the API is actually responsive.
    warm = _wait_for_health(port, timeout=START_HEALTH_TIMEOUT_S)

    if warm:
        print(f"started pid={proc.pid} port={port} log={log_path}")
        print(f"UI:  http://{DEFAULT_HOST}:{port}/ui")
        print(f"API: http://{DEFAULT_HOST}:{port}")
        return 0

    # Process started but didn't go healthy in time. Don't kill it
    # — it may still be importing — but flag clearly so the
    # operator looks at the log instead of assuming success.
    print(
        f"started pid={proc.pid} but /healthz did not answer 200 "
        f"within {START_HEALTH_TIMEOUT_S:.0f}s. The process is "
        f"still running; check {log_path} or run `status` again.",
        file=sys.stderr,
    )
    return 3


def cmd_stop(args) -> int:
    pid_path = Path(args.pid_file)
    if not pid_path.is_file():
        print("not running (no pid file)", file=sys.stderr)
        return 1

    pid = _read_pid(pid_path)
    if pid is None:
        print(
            f"pid file {pid_path} is malformed; removing",
            file=sys.stderr,
        )
        pid_path.unlink()
        return 2

    if not _pid_alive(pid):
        print(f"stale pid file (pid {pid} not alive); cleaning up")
        pid_path.unlink()
        return 0

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pid_path.unlink()
        print(f"pid {pid} disappeared between check and kill")
        return 0
    except PermissionError:
        print(
            f"permission denied signalling pid {pid}; "
            f"another user or root may own the process",
            file=sys.stderr,
        )
        return 4

    # Graceful shutdown window.
    deadline = time.time() + STOP_GRACE_S
    while time.time() < deadline:
        if not _pid_alive(pid):
            pid_path.unlink()
            print(f"stopped pid={pid}")
            return 0
        time.sleep(STOP_POLL_S)

    # Escalate.
    print(
        f"pid {pid} did not exit within {STOP_GRACE_S:.0f}s of "
        f"SIGTERM; sending SIGKILL",
        file=sys.stderr,
    )
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if pid_path.is_file():
        pid_path.unlink()
    return 0


def cmd_status(args) -> int:
    pid_path = Path(args.pid_file)
    log_path = Path(args.log_file)
    port = args.port

    pid = _read_pid(pid_path) if pid_path.is_file() else None
    alive = pid is not None and _pid_alive(pid)

    print(f"pid_file:  {pid_path}")
    print(f"log_file:  {log_path}")
    print(f"port:      {port}")
    print(f"pid:       {pid if pid is not None else '-'}")
    print(f"running:   {'yes' if alive else 'no'}")

    if alive:
        print(f"UI:        http://{DEFAULT_HOST}:{port}/ui")
        print(
            f"healthz:   "
            f"{_probe(f'http://{DEFAULT_HOST}:{port}/healthz')}"
        )
        if args.api_key:
            print(
                f"prod:      "
                f"{_probe(f'http://{DEFAULT_HOST}:{port}/v1/system/productization', api_key=args.api_key)}"
            )
        else:
            print(
                "prod:      "
                "(skipped — pass --api-key or set BMAM_API_KEY "
                "for the productization probe)"
            )

    return 0 if alive else 1


# --------------------------------------------------------------- #
# Helpers                                                         #
# --------------------------------------------------------------- #

def _read_pid(p: Path) -> Optional[int]:
    try:
        return int(p.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we can't signal it; still alive.
        return True
    except OSError:
        return False
    return True


def _is_running(pid_path: Path) -> bool:
    if not pid_path.is_file():
        return False
    pid = _read_pid(pid_path)
    return pid is not None and _pid_alive(pid)


def _probe(url: str, *, api_key: Optional[str] = None,
           timeout: float = 2.0) -> str:
    headers = {"X-API-Key": api_key} if api_key else {}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(120).decode("utf-8", errors="ignore")
            # One-liner-friendly: collapse whitespace so the
            # output column stays aligned even when the response
            # body contains newlines.
            collapsed = " ".join(body.split())
            return f"HTTP {resp.status} {collapsed[:80]}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:
        return f"unreachable ({type(e).__name__})"


def _wait_for_health(port: int, *, timeout: float) -> bool:
    """Poll /healthz until 200 or deadline."""
    url = f"http://{DEFAULT_HOST}:{port}/healthz"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(START_HEALTH_POLL_S)
    return False


# --------------------------------------------------------------- #
# Argparse                                                        #
# --------------------------------------------------------------- #

def _add_common_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--pid-file", default=str(DEFAULT_PID_FILE),
        help=f"PID file path (default: {DEFAULT_PID_FILE})",
    )
    sp.add_argument(
        "--log-file", default=str(DEFAULT_LOG_FILE),
        help=f"Log file path (default: {DEFAULT_LOG_FILE})",
    )
    sp.add_argument(
        "--port", type=int,
        default=int(os.environ.get("BMAM_API_PORT") or DEFAULT_PORT),
        help=(
            f"Port (default: {DEFAULT_PORT}; or BMAM_API_PORT env). "
            f"Compose canonicalises 8100; vLLM is on 8000."
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="private_alpha",
        description=(
            "Host-process operator CLI for BMAM private alpha. "
            "Use this when you are NOT running docker compose / "
            "systemd."
        ),
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser(
        "start",
        help="Daemonize run_api.py, write PID, redirect logs",
    )
    _add_common_args(p_start)

    p_stop = sub.add_parser(
        "stop",
        help="SIGTERM the recorded PID; escalate after grace",
    )
    _add_common_args(p_stop)

    p_status = sub.add_parser(
        "status",
        help="Show PID/port/log/health/UI URL",
    )
    _add_common_args(p_status)
    p_status.add_argument(
        "--api-key",
        default=os.environ.get("BMAM_API_KEY"),
        help=(
            "Probe /v1/system/productization with this key. "
            "Defaults to BMAM_API_KEY env."
        ),
    )

    return p


def main() -> int:
    args = _build_parser().parse_args()
    handler = {
        "start":  cmd_start,
        "stop":   cmd_stop,
        "status": cmd_status,
    }[args.cmd]
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
