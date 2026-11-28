r"""Print each public transport's route and reachability, without credentials or sending a message.

Run from the repository: .venv\Scripts\python.exe -B scripts\net_check.py
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "sdk")]

import aiohttp
import httpx
import httpx2
from ccxt import BaseError
from talyx_sdk import ContractError
from talyx_sdk.network import system_client_session, system_route
from talyx_sdk.uv import uv_environment

from host.updates import FEED, _UpdateTransport
from modules.agent.backend.search.web import WebReader
from modules.market.backend.network import ccxt_client, open_tcp

PING = "https://data-api.binance.vision/api/v3/ping"
STREAM = "wss://fstream.binance.com/market/stream?streams=aiotusdt@kline_1m"


async def aio(url):
    async with system_client_session(timeout=aiohttp.ClientTimeout(total=12)) as session:
        async with session.get(url, allow_redirects=False) as response:
            return f"HTTP {response.status}"


async def websocket(url):
    async with system_client_session() as session, session.ws_connect(url) as ws:
        frame = await ws.receive()
        if frame.type != aiohttp.WSMsgType.TEXT:
            raise OSError(f"WebSocket {frame.type.name}")
        return "WebSocket ✓"


async def pro_websocket(url):
    client = ccxt_client("binance", pro=True)
    try:
        await client.client(url).connect(client.session, 0)
        return "WebSocket ✓"
    finally:
        await client.close()


async def exchange(url):
    client = ccxt_client("binance")
    try:
        await client.fetch(url)
        return "HTTP 200"
    finally:
        await client.close()


def sync_exchange(url):
    client = ccxt_client("binance", sync=True)
    try:
        client.fetch(url)
        return "HTTP 200"
    finally:
        client.session.close()


async def agent_http(url, package):
    route = await asyncio.to_thread(system_route, url)
    async with package.AsyncClient(proxy=route.proxy, trust_env=False, timeout=12) as client:
        return f"HTTP {(await client.get(url)).status_code}"


async def webpage(url):
    page = await WebReader().read(url)
    return f"HTTP ✓ ({page['characters']})"


async def updates(url):
    async with httpx.AsyncClient(transport=_UpdateTransport(), trust_env=False, timeout=12) as client:
        return f"HTTP {(await client.get(url)).status_code}"


def package_index(url):
    env = uv_environment()
    tmp = ROOT / "output" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env.update(TEMP=str(tmp), TMP=str(tmp), UV_CACHE_DIR=str(ROOT / "output" / "uv-cache"))
    result = subprocess.run(["uv", "--no-config", "--no-cache", "pip", "compile", "-", "--python", sys.executable,
                             "--no-deps", "--no-build", "--default-index", url],
                            input=b"socksio==1.0.0", capture_output=True, timeout=12, env=env)
    return "uv ✓" if result.returncode == 0 else f"uv × ({result.returncode})"


def raw(url):
    target = urlsplit(url)
    with open_tcp(target.hostname, target.port, timeout=12):
        return "TCP ✓"


async def main():
    probes = [
        ("Market HTTP", PING, aio),
        ("Market futures history", "https://fapi.binance.com/fapi/v1/ping", aio),
        ("Market WebSocket", STREAM, websocket),
        ("CCXT Pro WebSocket", "wss://data-stream.binance.vision/ws", pro_websocket),
        ("CCXT async REST", PING, exchange),
        ("CCXT sync REST", PING, lambda url: asyncio.to_thread(sync_exchange, url)),
        ("Baostock TCP", "https://public-api.baostock.com:10030", lambda url: asyncio.to_thread(raw, url)),
        ("Telegram", "https://api.telegram.org/", aio),
        ("Discord", "https://discord.com/api/gateway", aio),
        ("Feishu", "https://open.feishu.cn/", aio),
        ("Agent models", "https://api.openai.com/v1/models", lambda url: agent_http(url, httpx2)),
        ("Agent model catalog", "https://models.dev/api.json", lambda url: agent_http(url, httpx2)),
        ("Agent exchange rates", "https://api.frankfurter.dev/v2/providers/ECB/rates", lambda url: agent_http(url, httpx2)),
        ("Agent search", "https://mcp.exa.ai/mcp", lambda url: agent_http(url, httpx)),
        ("Agent web", "https://example.com/", webpage),
        ("Update check", FEED + "/latest", updates),
        ("uv package index", os.environ.get("UV_DEFAULT_INDEX") or os.environ.get("UV_INDEX_URL") or "https://pypi.org/simple",
         lambda url: asyncio.to_thread(package_index, url)),
    ]
    async def probe(label, url, connect):
        route_name = "—"
        try:
            route = await asyncio.to_thread(system_route, url)
            name = "Direct" if not route.proxy else ("SOCKS5" if route.proxy.startswith("socks5:") else "HTTP") + " " + urlsplit(route.proxy).netloc
            route_name = f"PAC → {name}" if route.pac else name
            async with asyncio.timeout(15):
                result = await connect(url)
        except (OSError, ValueError, aiohttp.ClientError, httpx.HTTPError, httpx2.HTTPError, BaseError, ContractError, subprocess.TimeoutExpired) as error:
            reason = type(error).__name__ if isinstance(error, subprocess.TimeoutExpired) else str(error) or type(error).__name__
            result = f"× {reason}"
        print(f"{label:<20} {route_name:<32} {urlsplit(url).hostname}  {result}", flush=True)

    await asyncio.gather(*(probe(*row) for row in probes))


if __name__ == "__main__":
    asyncio.run(main())
