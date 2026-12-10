"""Local stdio <-> Streamable HTTP MCP bridge for TALYX (``python -m host.mcp_bridge``).

Discovers the running TALYX Host port via ``HostInstance.running(data_dir)`` so clients work even when
the default port changes, returns readable JSON-RPC errors when TALYX is not running, and automatically
re-discovers the new port after TALYX restarts.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

import httpx

from .files import default_data_dir

NOT_RUNNING_MESSAGE = "TALYX is not running. Start TALYX first."
STARTING_MESSAGE = "TALYX is still starting. Retry in a moment."
SESSION_ENDED_MESSAGE = "TALYX MCP session ended or was disconnected. Reconnect to start a new session."


class HostStartingError(RuntimeError):
    """Raised while the Host mutex exists but instance.json has not been written yet."""


def discover_host(data_dir: Path) -> tuple[int | None, int] | None:
    """Return ``(pid, port)`` of the running Host for ``data_dir``, or ``None`` if TALYX is not running."""
    if sys.platform == "win32":
        from .desktop.instance import HostAlreadyRunning, HostInstance

        deadline = time.monotonic() + 3.0
        while True:
            try:
                info = HostInstance.running(data_dir)
                break
            except HostAlreadyRunning as exc:
                if time.monotonic() >= deadline:
                    raise HostStartingError(STARTING_MESSAGE) from exc
                time.sleep(0.1)
            except (OSError, ValueError):
                return None
    else:
        path = Path(data_dir).resolve() / "host" / "instance.json"
        if not path.is_file():
            return None
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(info, dict) or not info.get("port"):
        return None
    try:
        port = int(info["port"])
    except (TypeError, ValueError):
        return None
    pid = info.get("pid")
    return (int(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None, port)


def build_mcp_url(port: int, workspace_id: str | None = None) -> str:
    if workspace_id:
        return f"http://127.0.0.1:{port}/mcp/workspaces/{quote(workspace_id, safe='')}"
    return f"http://127.0.0.1:{port}/mcp"


def _jsonrpc_error(request_id: Any, message: str, *, code: int = -32000) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _error_replies(payload: Any, message: str, *, code: int = -32000) -> list[dict[str, Any]]:
    messages = payload if isinstance(payload, list) else [payload]
    replies: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, dict) and "id" in item:
            replies.append(_jsonrpc_error(item["id"], message, code=code))
    return replies


def _parse_sse_json(text: str) -> list[Any]:
    events: list[Any] = []
    data_lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            if data_lines:
                raw = "\n".join(data_lines)
                data_lines.clear()
                with contextlib.suppress(ValueError):
                    events.append(json.loads(raw))
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if data_lines:
        with contextlib.suppress(ValueError):
            events.append(json.loads("\n".join(data_lines)))
    return events


def _extract_http_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return text or f"TALYX returned HTTP {response.status_code}"
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
            return err["message"]
        if isinstance(err, str) and err:
            return err
    return f"TALYX returned HTTP {response.status_code}"


def _extract_initialize_message(payload: Any) -> dict[str, Any] | None:
    messages = payload if isinstance(payload, list) else [payload]
    for item in messages:
        if isinstance(item, dict) and item.get("method") == "initialize":
            return item
    return None


class MCPStdioBridge:
    """Forwards newline-delimited JSON-RPC over stdio to the running TALYX Streamable HTTP MCP endpoint."""

    def __init__(
        self,
        data_dir: Path,
        *,
        workspace_id: str | None = None,
        discover: Callable[[Path], tuple[int | None, int] | None] = discover_host,
        client: httpx.Client | None = None,
    ):
        self.data_dir = Path(data_dir).resolve()
        self.workspace_id = workspace_id
        self._discover = discover
        self._owns_client = client is None
        self._client = client or httpx.Client(trust_env=False, timeout=None)
        self.pid: int | None = None
        self.port: int | None = None
        self.base_url: str | None = None
        self.session_id: str | None = None
        self._cached_initialize: dict[str, Any] | None = None
        self._disconnected_instance: tuple[int | None, int | None] | None = None

    def close(self) -> None:
        try:
            if self.session_id and self.base_url:
                with contextlib.suppress(httpx.HTTPError, OSError):
                    self._client.delete(
                        self.base_url,
                        headers={"Mcp-Session-Id": self.session_id},
                        timeout=2.0,
                    )
        finally:
            self.session_id = None
            if self._owns_client:
                self._client.close()

    def _refresh_target(self) -> tuple[int | None, int] | None:
        found = self._discover(self.data_dir)
        if found is None:
            self.pid = None
            self.port = None
            self.base_url = None
            self.session_id = None
            return None
        pid, port = found
        self.pid = pid
        self.port = port
        self.base_url = build_mcp_url(port, self.workspace_id)
        return found

    def _headers(self, *, include_session: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if include_session and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _post(self, payload: Any, *, include_session: bool = True) -> httpx.Response:
        assert self.base_url is not None
        return self._client.post(
            self.base_url,
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(include_session=include_session),
        )

    def _reinitialize_on_current_target(self) -> bool:
        if self._cached_initialize is None or self.base_url is None:
            return False
        self.session_id = None
        init_response = self._post(self._cached_initialize, include_session=False)
        if init_response.status_code >= 400:
            return False
        new_session = init_response.headers.get("mcp-session-id")
        if new_session:
            self.session_id = new_session
        with contextlib.suppress(httpx.HTTPError):
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, include_session=True)
        return True

    def _decode_response(self, response: httpx.Response, payload: Any) -> list[Any]:
        session_header = response.headers.get("mcp-session-id")
        if session_header:
            self.session_id = session_header
        if response.status_code == 202 or not response.content.strip():
            return []
        content_type = response.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type:
            return _parse_sse_json(response.content.decode("utf-8", errors="replace"))
        try:
            body = response.json()
        except ValueError:
            return _error_replies(payload, f"Invalid JSON response from TALYX (HTTP {response.status_code})")
        return body if isinstance(body, list) else [body]

    def handle_message(self, payload: Any) -> list[Any]:
        init_message = _extract_initialize_message(payload)
        is_init = init_message is not None
        if is_init:
            self._cached_initialize = init_message
            self.session_id = None
            self._disconnected_instance = None
            try:
                if self._refresh_target() is None:
                    return _error_replies(payload, NOT_RUNNING_MESSAGE)
            except HostStartingError as exc:
                return _error_replies(payload, str(exc))
        elif self.base_url is None or self.session_id is None:
            try:
                current = self._refresh_target()
            except HostStartingError as exc:
                return _error_replies(payload, str(exc))
            if current is None:
                return _error_replies(payload, NOT_RUNNING_MESSAGE)
            if self._disconnected_instance is not None and current == self._disconnected_instance:
                return _error_replies(payload, SESSION_ENDED_MESSAGE)
            self._disconnected_instance = None
            if self.session_id is None and self._cached_initialize is not None:
                try:
                    if not self._reinitialize_on_current_target():
                        return _error_replies(payload, SESSION_ENDED_MESSAGE)
                except httpx.HTTPError:
                    return _error_replies(payload, NOT_RUNNING_MESSAGE)

        previous = (self.pid, self.port)
        try:
            response = self._post(payload, include_session=not is_init)
        except httpx.HTTPError:
            return self._recover_and_retry(payload, previous, is_init=is_init, connection_lost=True)

        if response.status_code == 404 and self.session_id and not is_init:
            return self._recover_and_retry(payload, previous, is_init=False, connection_lost=False)

        if response.status_code >= 400:
            return _error_replies(payload, _extract_http_error(response))

        return self._decode_response(response, payload)

    def _recover_and_retry(
        self,
        payload: Any,
        previous: tuple[int | None, int | None],
        *,
        is_init: bool,
        connection_lost: bool,
    ) -> list[Any]:
        try:
            current = self._refresh_target()
        except HostStartingError as exc:
            return _error_replies(payload, str(exc))
        if current is None:
            return _error_replies(payload, NOT_RUNNING_MESSAGE)

        restarted = current != previous
        if not connection_lost and not restarted:
            # Same Host instance rejected the session (e.g., user clicked Disconnect in Settings).
            self.session_id = None
            self._disconnected_instance = current
            return _error_replies(payload, SESSION_ENDED_MESSAGE)

        if connection_lost and not restarted and not is_init and self.session_id:
            # Transient socket close (e.g., Uvicorn keep-alive timeout) on the same Host:
            # retry on a fresh connection with the existing session first so the bound workspace is kept.
            try:
                retry = self._post(payload, include_session=True)
            except httpx.HTTPError:
                return _error_replies(payload, NOT_RUNNING_MESSAGE)
            if retry.status_code == 404:
                self.session_id = None
                self._disconnected_instance = current
                return _error_replies(payload, SESSION_ENDED_MESSAGE)
            if retry.status_code >= 400:
                return _error_replies(payload, _extract_http_error(retry))
            return self._decode_response(retry, payload)

        self._disconnected_instance = None
        try:
            if not is_init and not self._reinitialize_on_current_target():
                return _error_replies(payload, SESSION_ENDED_MESSAGE)
            retry = self._post(payload, include_session=not is_init)
        except httpx.HTTPError:
            return _error_replies(payload, NOT_RUNNING_MESSAGE)

        if retry.status_code >= 400:
            return _error_replies(payload, _extract_http_error(retry))
        return self._decode_response(retry, payload)

    def serve(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        while True:
            raw_line = stdin.readline()
            if not raw_line:
                break
            text = raw_line.decode("utf-8-sig", errors="replace").strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except ValueError:
                replies: list[Any] = [_jsonrpc_error(None, "Parse error", code=-32700)]
            else:
                replies = self.handle_message(payload)
            try:
                for item in replies:
                    stdout.write((json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                if replies:
                    stdout.flush()
            except BrokenPipeError:
                break


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="TALYX local MCP stdio bridge")
    parser.add_argument("--data-dir", default=None, help="TALYX data directory (defaults to TALYX_DATA_DIR or daily store)")
    parser.add_argument("--workspace", default=None, help="Optional workspace ID to lock the MCP connection to")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir).resolve() if args.data_dir else default_data_dir()
    bridge = MCPStdioBridge(data_dir, workspace_id=args.workspace)
    try:
        bridge.serve(sys.stdin.buffer, sys.stdout.buffer)
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
