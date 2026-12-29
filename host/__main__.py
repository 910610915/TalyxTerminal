"""``python -m host``: run TALYX's Host."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import secrets
import sys
from pathlib import Path

from talyx_sdk.process import raise_macos_nofile_limit

from .app import ROOT, Host, HostConfig
from .instance import AppInstallMutex, HostInstance
from .server import run

DAILY_DATA = ROOT / "data" / "store"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the TALYX Host")
    parser.add_argument("--data-dir", default=os.environ.get("TALYX_DATA_DIR") or str(DAILY_DATA))
    parser.add_argument("--user-dir", default=None,
                        help="the user's files: default user/ with the daily data (data/store), else the data dir")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--ui-url", default=None)
    parser.add_argument("--web-dist", default=None,
                        help="serve the compiled frontend directory directly from the Host")
    parser.add_argument("--dev", action="store_true",
                        help="development: every process logs where its event loop gets stuck, and its lag each minute")
    parser.add_argument("--desktop", action="store_true",
                        help="run for the desktop app: enable update checks and stop when the desktop closes "
                             "this process's standard input")
    parser.add_argument("--hold-app-mutex", action="store_true",
                        help="hold the Windows installer AppMutex (TALYX.Desktop) while running")
    args = parser.parse_args()
    raise_macos_nofile_limit()
    if args.dev:
        os.environ["TALYX_DEV"] = "1"
    default_dist = ROOT / "web" / "dist"
    web_dist: Path | None = Path(args.web_dist).resolve() if args.web_dist else None
    if web_dist is None and not args.dev and (default_dist / "index.html").is_file() and (default_dist / "entries").is_dir():
        if args.ui_url is None or args.ui_url.rstrip("/") == f"http://127.0.0.1:{args.port}":
            web_dist = default_dist.resolve()
    ui_url = args.ui_url or (f"http://127.0.0.1:{args.port}/" if web_dist is not None else "http://127.0.0.1:5173/")
    data = Path(args.data_dir).resolve()
    user = Path(args.user_dir or (ROOT / "user" if data == DAILY_DATA.resolve() else data)).resolve()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s host %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    desktop_token = secrets.token_urlsafe(32)
    instance = HostInstance(data)   # one Host per data root on all platforms; desktop & MCP find it here
    instance.acquire({"port": args.port, "uiUrl": ui_url, "desktopToken": desktop_token})
    app_mutex = AppInstallMutex() if (args.hold_app_mutex and sys.platform == "win32") else None
    try:
        if app_mutex is not None:
            app_mutex.acquire()
        run(Host(HostConfig(data_dir=data, user_dir=user, port=args.port, ui_url=ui_url,
                             desktop=args.desktop, desktop_token=desktop_token, web_dist=web_dist)),
            args.port, stop_on_stdin_close=args.desktop)
    finally:
        if app_mutex is not None:
            app_mutex.close()
        instance.close()


if __name__ == "__main__":
    main()
