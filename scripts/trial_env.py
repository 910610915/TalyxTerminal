"""One-click isolated trial environment launcher and teardown for real-app verification.

Allocates free localhost ports, isolates data under `output/trial/<name>` (never touching `data/store` or `user/`),
starts Host (`scripts.dev_host`) and optionally Vite (`npm --prefix web run dev`), waits until `/api/platform/health`
and the UI URL both respond HTTP 200, writes `.trial.json`, and tears down the exact process trees cleanly on `stop`.

Usage:
    python -B scripts/trial_env.py start --name verify [--clean] [--backend-only] [--workspace id]
    python -B scripts/trial_env.py stop  --name verify [--keep-data]
    python -B scripts/trial_env.py status [--name verify]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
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
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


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
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return str(pid) in res.stdout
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


def _spawn_detached(cmd: list[str], cwd: Path, env: dict[str, str], log_path: Path) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out = log_path.open("wb")
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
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
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        for key in ("webPid", "hostPid"):
            _kill_tree(meta.get(key))
        # Give Windows a brief moment to release log file handles before removing the directory.
        time.sleep(0.5)
    if not keep_data and folder.exists():
        for _ in range(5):
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                break
            time.sleep(0.4)
    elif meta_file.exists():
        meta_file.unlink(missing_ok=True)
    if not quiet:
        print(json.dumps({"stopped": name, "removedData": not keep_data, "folder": str(folder)}, ensure_ascii=False))


def start_trial(
    name: str,
    *,
    clean: bool = False,
    backend_only: bool = False,
    workspace: str | None = None,
    timeout: float = 90.0,
) -> dict:
    folder = TRIAL_ROOT / _safe_name(name)
    meta_file = folder / META_NAME
    if meta_file.is_file():
        try:
            existing = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        host_up = _pid_alive(existing.get("hostPid")) and _http_ready(f"{existing.get('backendUrl', '')}/api/platform/health")
        web_up = backend_only or (
            _pid_alive(existing.get("webPid")) and _http_ready(str(existing.get("uiUrl", "")))
        )
        if not clean and host_up and web_up:
            print(json.dumps(existing, indent=2, ensure_ascii=False))
            return existing
        stop_trial(name, keep_data=not clean, quiet=True)
    elif clean and folder.exists():
        shutil.rmtree(folder, ignore_errors=True)

    folder.mkdir(parents=True, exist_ok=True)
    backend_port = _free_port()
    web_port = None if backend_only else _free_port({backend_port})
    backend_url = f"http://127.0.0.1:{backend_port}"
    ui_url = backend_url + "/" if backend_only else f"http://127.0.0.1:{web_port}/"

    py_exe = str(PYTHON if PYTHON.is_file() else sys.executable)
    host_cmd = [
        py_exe, "-B", "-m", "scripts.dev_host",
        "--data-dir", str(folder),
        "--port", str(backend_port),
        "--ui-url", ui_url,
    ]
    if workspace:
        host_cmd += ["--workspace", workspace]

    host_log = folder / "host.log"
    web_log = folder / "web.log"
    host_proc = _spawn_detached(host_cmd, ROOT, _tool_env(), host_log)
    web_proc: subprocess.Popen | None = None
    if not backend_only:
        npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
        web_cmd = [npm, "--prefix", "web", "run", "dev", "--", "--port", str(web_port), "--strictPort"]
        web_proc = _spawn_detached(web_cmd, ROOT, _tool_env(TALYX_DEV_BACKEND=backend_url), web_log)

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
        "dataDir": str(folder),
        "backendUrl": backend_url,
        "uiUrl": ui_url,
        "hostPid": host_proc.pid,
        "webPid": web_proc.pid if web_proc else None,
        "hostLog": str(host_log),
        "webLog": str(web_log) if web_proc else None,
        "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    meta_file.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return info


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
        rows.append(meta)
    print(json.dumps(rows, indent=2, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start isolated trial Host + Vite server")
    p_start.add_argument("--name", default="dev", help="Trial folder name under output/trial/<name>")
    p_start.add_argument("--clean", action="store_true", help="Stop any running instance and wipe trial data first")
    p_start.add_argument("--backend-only", action="store_true", help="Start Host only (no Vite frontend)")
    p_start.add_argument("--workspace", help="Open a disposable workspace id for MCP-only trials")
    p_start.add_argument("--timeout", type=float, default=90.0, help="Startup readiness timeout in seconds")

    p_stop = sub.add_parser("stop", help="Stop a running trial environment and clean up")
    p_stop.add_argument("--name", default="dev", help="Trial folder name under output/trial/<name>")
    p_stop.add_argument("--keep-data", action="store_true", help="Keep output/trial/<name> data after stopping processes")

    p_status = sub.add_parser("status", help="Show active trial environments")
    p_status.add_argument("--name", help="Optional single trial name")

    args = parser.parse_args()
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
