"""Start the installed desktop with the bundled frontend served directly by the Host."""

import argparse
import ctypes
import hashlib
import os
import socket
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NODE = ROOT / ".venv/Lib/site-packages/nodejs_wheel/node.exe"
DEFAULT_BACKEND_PORT = 8751


def launch_arguments(argv):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--data-root", type=Path)
    args, desktop_args = parser.parse_known_args(argv)
    data = args.data_root or os.environ.get("TALYX_DATA_DIR") or Path(os.environ["LOCALAPPDATA"]) / "TALYX" / "Data"
    return Path(data).resolve(), desktop_args


def pick_backend_port(preferred: int = DEFAULT_BACKEND_PORT) -> int:
    """Use the preferred loopback port when free; otherwise bind an ephemeral loopback port."""
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
                return int(sock.getsockname()[1])
            except OSError:
                if candidate == 0:
                    raise
    return preferred


def _configure_stdio(log: Path):
    """Under pythonw.exe, redirect standard streams in-process so no outer wrapper process stays alive."""
    log_handle = None
    if sys.stdin is None:
        sys.stdin = open(os.devnull, encoding="utf8")
    if sys.stdout is None or sys.stderr is None:
        log_handle = log.open("a", encoding="utf8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_handle
        if sys.stderr is None:
            sys.stderr = log_handle
    return log_handle


def main(data):
    os.chdir(ROOT)
    os.environ.update(
        TALYX_DATA_DIR=str(data),
        TALYX_RELEASE_LAUNCHER=str(ROOT / "launch.py"),
        PATH=os.pathsep.join([str(NODE.parent), str(ROOT / ".venv/Scripts"), os.environ["PATH"]]),
        PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "sdk")]),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        UV_CACHE_DIR=str(data / "cache/uv"),
        UV_PYTHON_INSTALL_DIR=str(data / "runtime/python"),
    )
    from host.desktop.__main__ import main as desktop
    from host.desktop.instance import HostInstance

    if sys.argv[1:] == ["--uninstall"]:
        from host.desktop.settings import LoginStartup
        LoginStartup(data).configure(False)
        return
    if HostInstance.running(data):
        desktop()
        return
    backend_port = pick_backend_port()
    build = hashlib.sha256((ROOT / "web/dist/index.html").read_bytes()).hexdigest()
    url = f"http://127.0.0.1:{backend_port}/?build={build}"
    sys.argv.extend(["--ui-url", url, "--backend-port", str(backend_port)])
    desktop()


if __name__ == "__main__":
    data, desktop_args = launch_arguments(sys.argv[1:])
    data.mkdir(parents=True, exist_ok=True)
    log = data / "desktop.log"
    is_pythonw = Path(sys.executable).name.lower() == "pythonw.exe"
    log_handle = _configure_stdio(log)
    try:
        sys.argv[1:] = desktop_args
        main(data)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
        if code and is_pythonw:
            ctypes.windll.user32.MessageBoxW(None, f"TALYX could not start. See {log}", "TALYX", 16)
        raise
    except Exception:
        traceback.print_exc()
        if log_handle is not None:
            log_handle.flush()
        if is_pythonw:
            ctypes.windll.user32.MessageBoxW(None, f"TALYX could not start. See {log}", "TALYX", 16)
        sys.exit(1)
    finally:
        if log_handle is not None:
            log_handle.close()
