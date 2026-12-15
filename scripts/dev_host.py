"""Start the real Host on disposable data (a trial app): its own data, user files and third-party modules."""

import argparse
import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from host.app import ROOT, Host, HostConfig
from host.server import HostServer, create_app

log = logging.getLogger("talyx.dev_host")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--signal-port", type=int, default=0,
                        help="Dedicated signal webhook port (0 = ephemeral loopback free port)")
    parser.add_argument("--ui-url", default="http://127.0.0.1:5174/")
    parser.add_argument("--workspace", help="Open this disposable workspace for backend-only MCP trials")
    parser.add_argument("--dev", action="store_true", help="every process reports where its event loop gets stuck")
    args = parser.parse_args()
    root = args.data_dir.resolve()
    if root == (ROOT / "data" / "store").resolve():
        parser.error("Choose a disposable data directory, not the daily data root")
    if args.dev:
        os.environ["TALYX_DEV"] = "1"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s host %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    config = HostConfig(
        data_dir=root,
        user_dir=root,
        port=args.port,
        ui_url=args.ui_url,
        signal_port=args.signal_port,
    )
    first_boot = True
    while True:
        host = Host(config)
        app = create_app(host)
        lifespan = app.router.lifespan_context
        configure_on_boot = first_boot

        @asynccontextmanager
        async def configured(application, _host=host, _lifespan=lifespan, _first=configure_on_boot):
            async with _lifespan(application):
                if _first and args.workspace:
                    await _host.workspaces.open({"workspaceId": args.workspace, "name": args.workspace})
                    print(f"TALYX MCP: http://127.0.0.1:{args.port}/mcp/workspaces/{args.workspace}", flush=True)
                yield

        app.router.lifespan_context = configured
        server = HostServer(app, args.port, args.ui_url)
        host._restart_trigger = lambda srv=server: setattr(srv, "should_exit", True)
        server.run()
        if not host._restart_requested:
            break
        first_boot = False
        log.info("Restarting dev_host cleanly after configuration migration...")


if __name__ == "__main__":
    main()
