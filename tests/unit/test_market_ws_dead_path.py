"""A live connection whose path goes dead without closing (the proxy node switched away) is replaced within a few
WebSocket pings, not after the venue's 60 s silence limit."""
import asyncio
import json

import aiohttp
from aiohttp import web

from modules.market.backend.sources import stream


class Hop:
    """A TCP hop that can stop passing bytes while both sockets stay open."""

    def __init__(self, target):
        self.target, self.dead = target, False
        self.closed = asyncio.Event()

    async def handle(self, reader, writer):
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.target)

        async def pipe(source, sink):
            while data := await source.read(65536):
                while self.dead and not self.closed.is_set():
                    try:
                        await asyncio.wait_for(self.closed.wait(), 0.05)
                    except TimeoutError:
                        pass
                if self.closed.is_set():
                    break
                sink.write(data)
                await sink.drain()
        try:
            await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer), return_exceptions=True)
        finally:
            for sock in (writer, up_writer):
                sock.close()


class Egress:
    session = None

    async def websocket(self, source_id, url, *, heartbeat=None, headers=None):
        self.session = self.session or aiohttp.ClientSession()
        return await self.session.ws_connect(url, heartbeat=heartbeat)


def test_a_dead_path_is_replaced_within_a_few_pings(monkeypatch):
    monkeypatch.setattr(stream, "PING", 0.3)

    async def scenario():
        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            while not ws.closed:
                await ws.send_str(json.dumps({"stream": "s"}))
                await asyncio.sleep(0.05)
            return ws
        app = web.Application()
        app.router.add_get("/ws", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        hop = Hop(site._server.sockets[0].getsockname()[1])
        server = await asyncio.start_server(hop.handle, "127.0.0.1", 0)
        egress = Egress()
        pool = stream.WsPool(egress, "binance", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws",
                             route=lambda data: [("s", {"type": "bar"})], subscribe=lambda s: [],
                             unsubscribe=lambda s: [], heartbeat=60.0)
        try:
            queue = await pool.subscribe("s")
            while (await queue.get())["type"] != "bar":
                pass
            hop.dead = True
            while (await asyncio.wait_for(queue.get(), 5.0))["type"] != "gap":
                pass
            hop.dead = False  # the new connection goes the working way
            while (await asyncio.wait_for(queue.get(), 10))["type"] != "bar":
                pass
        finally:
            hop.closed.set()
            for connection in list(pool.connections):
                await connection.close()
            server.close()
            await runner.cleanup()
            await egress.session.close()
    asyncio.run(scenario())
