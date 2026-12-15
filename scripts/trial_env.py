"""One-click isolated trial environment launcher, foreground supervisor, and teardown for real-app verification.

Allocates free localhost ports, isolates data under `output/trial/<name>` (never touching `data/store` or `user/`),
starts Host (`scripts.dev_host`) and optionally Vite (`npm --prefix web run dev`), waits until `/api/platform/health`
and the UI URL both respond HTTP 200, writes `.trial.json`, and tears down the exact process trees cleanly on `stop`.

Subcommands:
    serve  - Foreground supervisor (recommended for agent / Windows Job-Object shells launched with IsDaemon=true).
             Prints the ready `.trial.json` payload, flushes stdout, monitors child processes, and tears them down on
             Ctrl+C, SIGTERM, or `trial_env.py stop`.
    start  - Detached launcher for normal interactive desktop terminals (attempts CREATE_BREAKAWAY_FROM_JOB on Windows).
    stop   - Stops a running `start` or `serve` trial environment cleanly and removes `output/trial/<name>` unless
             `--keep-data` is passed.
    status - Reports active trial environments and live process status.

Usage:
    python -B scripts/trial_env.py serve  --name verify [--clean] [--backend-only] [--workspace id]
    python -B scripts/trial_env.py start  --name verify [--clean] [--backend-only] [--workspace id]
    python -B scripts/trial_env.py stop   --name verify [--keep-data]
    python -B scripts/trial_env.py status [--name verify]
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "output"
TRIAL_ROOT = OUTPUT / "trial"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
META_NAME = ".trial.json"
STOP_NAME = ".stop"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)


def _tool_env(**extra: str) -> dict[str, str]:
    tmp = OUTPUT / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return {
        **os.environ,
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "UV_CACHE_DIR": str(OUTPUT / "uv-cache"),
        "npm_config_cache": str(OUTPUT / "npm-cache"),
        "PYTHONUTF8": "1",
        **extra,
    }


def _safe_name(name: str) -> str:
    if not NAME_PATTERN.match(name):
        raise SystemExit(f"Invalid trial name {name!r}; use 1-64 characters of [A-Za-z0-9._-]")
    return name


def _free_port(exclude: set[int] | None = None) -> int:
    skip = exclude or set()
    for _ in range(32):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in skip:
            return port
    raise RuntimeError("Could not allocate a free localhost port")


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_bool
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_uint32()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_tree(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def _http_ready(url: str, timeout: float = 2.0) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "talyx-trial-env"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _tail(path: Path, max_lines: int = 25) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _spawn_process(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    *,
    breakaway: bool = False,
) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out = log_path.open("wb")
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        if os.name == "nt" and breakaway:
            try:
                return subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    creationflags=flags | CREATE_BREAKAWAY_FROM_JOB,
                    close_fds=True,
                )
            except OSError:
                # Job Object disallows breakaway; fall back cleanly (use `serve` with IsDaemon=true in Job-Object shells).
                pass
        return subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
    finally:
        out.close()


def _meta_path(name: str) -> Path:
    return TRIAL_ROOT / _safe_name(name) / META_NAME


def stop_trial(name: str, *, keep_data: bool = False, quiet: bool = False) -> None:
    folder = TRIAL_ROOT / _safe_name(name)
    meta_file = folder / META_NAME
    stop_flag = folder / STOP_NAME
    supervisor_pid: int | None = None
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        supervisor_pid = meta.get("supervisorPid")
        if supervisor_pid and folder.is_dir():
            with contextlib.suppress(OSError):
                stop_flag.write_text("stop\n", encoding="utf-8")
        for key in ("webPid", "hostPid"):
            _kill_tree(meta.get(key))
        if supervisor_pid and supervisor_pid != os.getpid() and _pid_alive(supervisor_pid):
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline and _pid_alive(supervisor_pid):
                time.sleep(0.1)
            if _pid_alive(supervisor_pid):
                _kill_tree(supervisor_pid)
                time.sleep(0.3)
        # Give Windows a brief moment to release log and SQLite file handles before removing the directory.
        time.sleep(0.3)
    if not keep_data and folder.exists():
        for _ in range(12):
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                break
            time.sleep(0.3)
    else:
        meta_file.unlink(missing_ok=True)
        stop_flag.unlink(missing_ok=True)
    if not quiet:
        print(
            json.dumps(
                {"stopped": name, "removedData": (not keep_data) and (not folder.exists()), "folder": str(folder)},
                ensure_ascii=False,
            ),
            flush=True,
        )


def _launch_trial(
    name: str,
    *,
    clean: bool = False,
    backend_only: bool = False,
    workspace: str | None = None,
    timeout: float = 90.0,
    foreground: bool = False,
) -> tuple[dict, subprocess.Popen | None, subprocess.Popen | None, Path, Path]:
    folder = TRIAL_ROOT / _safe_name(name)
    meta_file = folder / META_NAME
    stop_flag = folder / STOP_NAME
    if meta_file.is_file():
        try:
            existing = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        if not foreground and not clean:
            host_up = _pid_alive(existing.get("hostPid")) and _http_ready(f"{existing.get('backendUrl', '')}/api/platform/health")
            web_up = backend_only or (
                _pid_alive(existing.get("webPid")) and _http_ready(str(existing.get("uiUrl", "")))
            )
            if host_up and web_up:
                print(json.dumps(existing, indent=2, ensure_ascii=False), flush=True)
                return existing, None, None, folder, meta_file
        stop_trial(name, keep_data=not clean, quiet=True)
    elif clean and folder.exists():
        shutil.rmtree(folder, ignore_errors=True)

    folder.mkdir(parents=True, exist_ok=True)
    stop_flag.unlink(missing_ok=True)
    backend_port = _free_port()
    signal_port = _free_port({backend_port})
    web_port = None if backend_only else _free_port({backend_port, signal_port})
    backend_url = f"http://127.0.0.1:{backend_port}"
    signal_url = f"http://127.0.0.1:{signal_port}"
    ui_url = backend_url + "/" if backend_only else f"http://127.0.0.1:{web_port}/"

    py_exe = str(PYTHON if PYTHON.is_file() else sys.executable)
    host_cmd = [
        py_exe, "-B", "-m", "scripts.dev_host",
        "--data-dir", str(folder),
        "--port", str(backend_port),
        "--signal-port", str(signal_port),
        "--ui-url", ui_url,
    ]
    if workspace:
        host_cmd += ["--workspace", workspace]

    host_log = folder / "host.log"
    web_log = folder / "web.log"
    # In `start` mode attempt breakaway from Job Object for terminal persistence; in `serve` mode keep children in the
    # supervisor's Job Object so terminating the daemon cleans up the entire tree.
    host_proc = _spawn_process(host_cmd, ROOT, _tool_env(), host_log, breakaway=not foreground)
    web_proc: subprocess.Popen | None = None
    if not backend_only:
        npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
        web_cmd = [npm, "--prefix", "web", "run", "dev", "--", "--port", str(web_port), "--strictPort"]
        web_proc = _spawn_process(
            web_cmd, ROOT, _tool_env(TALYX_DEV_BACKEND=backend_url), web_log, breakaway=not foreground
        )

    deadline = time.monotonic() + timeout
    host_ok = False
    web_ok = backend_only
    while time.monotonic() < deadline:
        if host_proc.poll() is not None:
            _kill_tree(web_proc.pid if web_proc else None)
            raise SystemExit(f"dev_host exited early ({host_proc.returncode}):\n{_tail(host_log)}")
        if web_proc is not None and web_proc.poll() is not None:
            _kill_tree(host_proc.pid)
            raise SystemExit(f"web dev server exited early ({web_proc.returncode}):\n{_tail(web_log)}")
        if not host_ok:
            host_ok = _http_ready(f"{backend_url}/api/platform/health")
        if not web_ok:
            web_ok = _http_ready(ui_url)
        if host_ok and web_ok:
            break
        time.sleep(0.5)
    else:
        _kill_tree(host_proc.pid)
        _kill_tree(web_proc.pid if web_proc else None)
        raise SystemExit(
            f"Timed out after {timeout:.0f}s waiting for trial env (host_ok={host_ok}, web_ok={web_ok}).\n"
            f"--- host.log ---\n{_tail(host_log)}\n--- web.log ---\n{_tail(web_log)}"
        )

    info = {
        "name": name,
        "mode": "serve" if foreground else "start",
        "dataDir": str(folder),
        "backendUrl": backend_url,
        "signalPort": signal_port,
        "signalUrl": signal_url,
        "uiUrl": ui_url,
        "hostPid": host_proc.pid,
        "webPid": web_proc.pid if web_proc else None,
        "supervisorPid": os.getpid() if foreground else None,
        "hostLog": str(host_log),
        "webLog": str(web_log) if web_proc else None,
        "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    meta_file.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(info, indent=2, ensure_ascii=False), flush=True)
    return info, host_proc, web_proc, folder, meta_file


def start_trial(
    name: str,
    *,
    clean: bool = False,
    backend_only: bool = False,
    workspace: str | None = None,
    timeout: float = 90.0,
) -> dict:
    info, _host_proc, _web_proc, _folder, _meta = _launch_trial(
        name,
        clean=clean,
        backend_only=backend_only,
        workspace=workspace,
        timeout=timeout,
        foreground=False,
    )
    return info


def serve_trial(
    name: str,
    *,
    clean: bool = False,
    backend_only: bool = False,
    workspace: str | None = None,
    timeout: float = 90.0,
) -> int:
    _info, host_proc, web_proc, folder, meta_file = _launch_trial(
        name,
        clean=clean,
        backend_only=backend_only,
        workspace=workspace,
        timeout=timeout,
        foreground=True,
    )
    assert host_proc is not None
    stop_flag = folder / STOP_NAME
    stopping = False

    def _request_stop(_signum, _frame) -> None:
        nonlocal stopping
        stopping = True

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(sig, _request_stop)

    rc = 0
    try:
        while not stopping:
            if stop_flag.exists() or not meta_file.exists():
                rc = 0
                break
            if host_proc.poll() is not None:
                if stopping or stop_flag.exists() or not meta_file.exists():
                    rc = 0
                else:
                    print(f"trial_env serve: dev_host exited unexpectedly ({host_proc.returncode})", file=sys.stderr, flush=True)
                    rc = host_proc.returncode or 1
                break
            if web_proc is not None and web_proc.poll() is not None:
                if stopping or stop_flag.exists() or not meta_file.exists():
                    rc = 0
                else:
                    print(f"trial_env serve: web dev server exited unexpectedly ({web_proc.returncode})", file=sys.stderr, flush=True)
                    rc = web_proc.returncode or 1
                break
            time.sleep(0.25)
    finally:
        if web_proc is not None:
            _kill_tree(web_proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                web_proc.wait(timeout=5)
        _kill_tree(host_proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            host_proc.wait(timeout=5)
        if not stop_flag.exists():
            meta_file.unlink(missing_ok=True)
    return rc


def status_trials(name: str | None = None) -> None:
    if not TRIAL_ROOT.is_dir():
        print("[]")
        return
    dirs = [TRIAL_ROOT / _safe_name(name)] if name else sorted(p for p in TRIAL_ROOT.iterdir() if p.is_dir())
    rows = []
    for d in dirs:
        mf = d / META_NAME
        if not mf.is_file():
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        meta["hostAlive"] = _pid_alive(meta.get("hostPid"))
        meta["webAlive"] = _pid_alive(meta.get("webPid")) if meta.get("webPid") else None
        if meta.get("supervisorPid") is not None:
            meta["supervisorAlive"] = _pid_alive(meta.get("supervisorPid"))
        rows.append(meta)
    print(json.dumps(rows, indent=2, ensure_ascii=False))


def _add_launch_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", default="dev", help="Trial folder name under output/trial/<name>")
    parser.add_argument("--clean", action="store_true", help="Stop any running instance and wipe trial data first")
    parser.add_argument("--backend-only", action="store_true", help="Start Host only (no Vite frontend)")
    parser.add_argument("--workspace", help="Open a disposable workspace id for MCP-only trials")
    parser.add_argument("--timeout", type=float, default=90.0, help="Startup readiness timeout in seconds")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser(
        "serve",
        help="Start and supervise isolated trial Host + Vite in foreground (use with IsDaemon=true in Job-Object shells)",
    )
    _add_launch_args(p_serve)

    p_start = sub.add_parser("start", help="Start detached isolated trial Host + Vite server (desktop terminals)")
    _add_launch_args(p_start)

    p_stop = sub.add_parser("stop", help="Stop a running trial environment and clean up")
    p_stop.add_argument("--name", default="dev", help="Trial folder name under output/trial/<name>")
    p_stop.add_argument("--keep-data", action="store_true", help="Keep output/trial/<name> data after stopping processes")

    p_status = sub.add_parser("status", help="Show active trial environments")
    p_status.add_argument("--name", help="Optional single trial name")

    args = parser.parse_args()
    if args.command == "serve":
        return serve_trial(
            args.name,
            clean=args.clean,
            backend_only=args.backend_only,
            workspace=args.workspace,
            timeout=args.timeout,
        )
    if args.command == "start":
        start_trial(
            args.name,
            clean=args.clean,
            backend_only=args.backend_only,
            workspace=args.workspace,
            timeout=args.timeout,
        )
    elif args.command == "stop":
        stop_trial(args.name, keep_data=args.keep_data)
    elif args.command == "status":
        status_trials(args.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
