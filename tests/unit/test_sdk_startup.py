"""A module process's loop keeps serving while its private routes are built (standard 15)."""

from __future__ import annotations

import asyncio
import threading

from talyx_sdk import process
from talyx_sdk.declare import Module


def test_private_routes_are_built_off_the_loop():
    module = Module("slow")
    main_thread = threading.current_thread()
    route_thread: list[threading.Thread] = []
    routes_entered = threading.Event()
    allow_routes_finish = threading.Event()

    @module.private_routes
    def routes(ctx):
        route_thread.append(threading.current_thread())
        routes_entered.set()
        assert allow_routes_finish.wait(timeout=5.0), "event loop was blocked while building routes"

        async def app(scope, receive, send):
            raise AssertionError("not called")
        return app

    async def main():
        loop_ticks = 0

        async def release_from_loop():
            nonlocal loop_ticks
            while not routes_entered.is_set():
                loop_ticks += 1
                await asyncio.sleep(0.005)
            # Tick once more on the event loop while routes() is still blocked in its worker thread.
            loop_ticks += 1
            await asyncio.sleep(0)
            allow_routes_finish.set()

        releaser = asyncio.create_task(release_from_loop())
        served = await asyncio.wait_for(process._run_routes(module, None), timeout=5.0)
        await releaser
        return served, loop_ticks

    served, loop_ticks = asyncio.run(main())
    assert served["port"] > 0 and served["secret"]
    assert route_thread and route_thread[0] is not main_thread
    assert loop_ticks >= 1
