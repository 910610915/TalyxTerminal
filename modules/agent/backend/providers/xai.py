"""Preserve xAI billing fields that ChatOpenAI's Responses projection omits."""

import json

import httpx2
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr


class ResponseUsage:
    def __init__(self):
        self.responses = {}

    def parser(self, response):
        ok = 200 <= response.status_code < 300
        content_type = response.headers.get("content-type", "")
        streaming = "text/event-stream" in content_type
        json_body = "application/json" in content_type or not content_type
        pending = bytearray()

        def receive(chunk, *, final=False):
            if not ok:
                return
            pending.extend(chunk)
            if streaming:
                while b"\n" in pending:
                    line, _, rest = pending.partition(b"\n")
                    pending[:] = rest
                    if line.startswith(b"data:") and line[5:].strip() not in (b"[DONE]", b""):
                        try:
                            value = json.loads(line[5:].lstrip())
                        except ValueError:
                            continue
                        if isinstance(value, dict) and value.get("type") in {"response.completed", "response.incomplete"}:
                            if isinstance(value.get("response"), dict):
                                self.remember(value["response"])
            elif final and json_body and pending.strip():
                try:
                    value = json.loads(pending)
                except ValueError:
                    return
                if isinstance(value, dict):
                    self.remember(value)
        return receive

    def remember(self, response):
        if "id" in response and "usage" in response:
            self.responses[response["id"]] = response["usage"]

    def sync_hook(self, response):
        response.stream = UsageStream(response.stream, self.parser(response))

    async def async_hook(self, response):
        response.stream = AsyncUsageStream(response.stream, self.parser(response))

    def attach(self, message, response_id=None):
        metadata = message.response_metadata
        # Keep LangChain's OpenAI block decoder; this is the actual endpoint identity.
        metadata["talyxProvider"] = "xai"
        response_id = metadata["id"] if "id" in metadata else response_id
        if response_id in self.responses and message.usage_metadata is not None:
            metadata["rawUsage"] = self.responses.pop(response_id)


class UsageStream(httpx2.SyncByteStream):
    def __init__(self, stream, receive):
        self.stream, self.receive = stream, receive

    def __iter__(self):
        for chunk in self.stream:
            self.receive(chunk)
            yield chunk
        self.receive(b"", final=True)

    def close(self):
        self.stream.close()


class AsyncUsageStream(httpx2.AsyncByteStream):
    def __init__(self, stream, receive):
        self.stream, self.receive = stream, receive

    async def __aiter__(self):
        async for chunk in self.stream:
            self.receive(chunk)
            yield chunk
        self.receive(b"", final=True)

    async def aclose(self):
        await self.stream.aclose()


class XAIResponses(ChatOpenAI):
    _response_usage: ResponseUsage = PrivateAttr()

    def set_response_usage(self, usage):
        self._response_usage = usage

    async def _agenerate(self, *args, **kwargs):
        result = await super()._agenerate(*args, **kwargs)
        for generation in result.generations:
            self._response_usage.attach(generation.message)
        return result

    def _generate(self, *args, **kwargs):
        result = super()._generate(*args, **kwargs)
        for generation in result.generations:
            self._response_usage.attach(generation.message)
        return result

    async def _astream(self, *args, **kwargs):
        response_id = None
        async for chunk in super()._astream(*args, **kwargs):
            if "id" in chunk.message.response_metadata:
                response_id = chunk.message.response_metadata["id"]
            self._response_usage.attach(chunk.message, response_id)
            yield chunk

    def _stream(self, *args, **kwargs):
        response_id = None
        for chunk in super()._stream(*args, **kwargs):
            if "id" in chunk.message.response_metadata:
                response_id = chunk.message.response_metadata["id"]
            self._response_usage.attach(chunk.message, response_id)
            yield chunk
