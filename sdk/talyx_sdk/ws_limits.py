"""WebSocket dial, connection and message limits, separate from REST weight."""
import asyncio

from . import rest_queue
from .rest_profiles import profiles


def _profiles(api, url, connection=None):
    return profiles().websocket(api, url, connection)


async def _admit(items):
    tickets = []
    token = rest_queue.PRIORITY.set(rest_queue.INTERACTIVE)
    try:
        for profile in items:
            tickets.append(await rest_queue.acquire(profile))
        return tickets
    except BaseException:
        for ticket in tickets:
            rest_queue.owner().finished(ticket)
        raise
    finally:
        rest_queue.PRIORITY.reset(token)


async def message_budget(api, url, connection):
    for ticket in await _admit(await asyncio.to_thread(_profiles, api, url, connection)):
        rest_queue.owner().finished(ticket)


def guard_client(client, api):
    """Keep the client's own WebSocket lifecycle and throttler, adding the shared dial limit."""
    connect, close, send = client.connect, client.close, client.send
    original_on_close = getattr(client, "on_close", None)
    original_aiohttp_close = getattr(client, "aiohttp_close", None)
    pending, tickets = None, []

    def release():
        nonlocal pending
        for ticket in tickets:
            rest_queue.owner().finished(ticket)
        tickets.clear()
        if pending is not None and pending.done():
            pending = None

    async def connect_once(session, delay):
        nonlocal pending
        acquired = await _admit(await asyncio.to_thread(_profiles, api, client.url))
        tickets.extend(acquired)
        try:
            return await connect(session, delay)
        except BaseException:
            release()
            pending = None
            raise

    def guarded_connect(session, backoff_delay=0):
        nonlocal pending
        if pending is None:
            pending = asyncio.create_task(connect_once(session, backoff_delay))
        return pending

    async def guarded_close(*args, **kwargs):
        nonlocal pending
        try:
            if pending is not None and not pending.done() and pending is not asyncio.current_task():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            return await close(*args, **kwargs)
        finally:
            release()
            pending = None

    async def guarded_send(message):
        await message_budget(api, client.url, id(client))
        return await send(message)

    client.connect, client.close, client.send = guarded_connect, guarded_close, guarded_send

    if callable(original_on_close):
        def guarded_on_close(*args, **kwargs):
            nonlocal pending
            try:
                return original_on_close(*args, **kwargs)
            finally:
                release()
                pending = None

        client.on_close = guarded_on_close

    if callable(original_aiohttp_close):
        async def guarded_aiohttp_close(*args, **kwargs):
            nonlocal pending
            try:
                return await original_aiohttp_close(*args, **kwargs)
            finally:
                release()
                pending = None

        client.aiohttp_close = guarded_aiohttp_close
