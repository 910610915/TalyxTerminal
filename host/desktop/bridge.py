"""The desktop's own connection to the Host, as a window has one: binary frames on /ws/bridge (an envelope line, then
the body). The desktop only calls public platform actions; it runs none of the window's own actions."""

import contextlib
import json
import threading
import time
from concurrent.futures import Future
from itertools import count
from pathlib import Path

from talyx_sdk.i18n import t
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import connect

RECONNECT_DELAYS = (0.5, 1.0, 2.0, 5.0)


class BridgeError(RuntimeError):
    def __init__(self, error: dict):
        super().__init__(error.get("message") or error.get("code"))
        self.code = error.get("code")


class Bridge:
    def __init__(self, url, data_root, *, on_reconnect=None, reconnect_delays=RECONNECT_DELAYS):
        self.url = url
        self.data_root = Path(data_root)
        self.on_reconnect = on_reconnect
        self._reconnect_delays = tuple(reconnect_delays) or (0.5,)
        self.pending: dict[str, Future] = {}
        self.ids = count(1)
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.connected = threading.Event()
        self.session: str | None = None
        self.boot_id: str | None = None
        self.socket = None
        self._initial_ready = threading.Event()
        self._initial_error: BaseException | None = None
        self.reader = threading.Thread(target=self.receive, name="desktop-bridge", daemon=True)
        self.reader.start()
        self._initial_ready.wait()
        if self._initial_error is not None:
            self.close()
            raise self._initial_error

    def _open(self):
        instance = json.loads((self.data_root / "host" / "instance.json").read_bytes())
        return connect(
            self.url,
            additional_headers={"Authorization": f"Bearer {instance['desktopToken']}"},
            proxy=None,
            max_size=None,
            compression=None,
            ping_interval=60,
            ping_timeout=None,
        )

    def _send_on(self, sock, envelope: dict, body=None) -> None:
        sock.send(json.dumps(envelope).encode() + b"\n" + (b"" if body is None else json.dumps(body).encode()))

    def send(self, envelope: dict, body=None) -> None:
        with self.lock:
            sock = self.socket
        if sock is None:
            raise RuntimeError("The desktop's connection to the Host closed")
        self._send_on(sock, envelope, body)

    def _fail_pending(self, message: str) -> None:
        with self.lock:
            pending = list(self.pending.values())
            self.pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(RuntimeError(message))

    def _run_reconnect_hook(self) -> None:
        if self.closed.is_set() or self.on_reconnect is None:
            return
        with contextlib.suppress(OSError, RuntimeError, BridgeError):
            self.on_reconnect()

    def _serve_connection(self, *, initial: bool) -> None:
        with self._open() as sock:
            welcome = json.loads(sock.recv(timeout=180).partition(b"\n")[0])
            if welcome.get("t") != "welcome":
                raise RuntimeError(welcome)
            self.session = welcome.get("session")
            self.boot_id = welcome.get("bootId")
            with self.lock:
                if self.closed.is_set():
                    return
                self.socket = sock
                self.connected.set()
            if initial:
                self._initial_ready.set()
            elif self.on_reconnect is not None:
                threading.Thread(target=self._run_reconnect_hook, name="desktop-bridge-sync", daemon=True).start()
            try:
                for message in sock:
                    head, _, body = message.partition(b"\n")
                    envelope = json.loads(head)
                    kind = envelope.get("t")
                    if kind in ("result", "error"):
                        with self.lock:
                            future = self.pending.pop(envelope["id"], None)
                        if future is None:
                            continue
                        if kind == "error":
                            future.set_exception(BridgeError(envelope["err"]))
                        else:
                            future.set_result(json.loads(body) if body else None)
                    elif kind == "call":
                        # The Host asks a window to act on its panels; the desktop shows none itself.
                        self._send_on(sock, {"t": "error", "id": envelope["id"], "err": {
                            "code": "not_found", "message": t("The desktop has no panels"), "execution": "not_started",
                            "effects": "none"}})
            except (ConnectionClosed, OSError, WebSocketException):
                pass  # transient disconnect (OS sleep, ping reset) or Host shutdown; reconnect unless closed
            finally:
                with self.lock:
                    if self.socket is sock:
                        self.socket = None
                    self.connected.clear()
                self._fail_pending("The desktop's connection to the Host closed")

    def _reconnect(self) -> None:
        attempt = 0
        while not self.closed.is_set():
            delay = self._reconnect_delays[min(attempt, len(self._reconnect_delays) - 1)]
            attempt += 1
            if self.closed.wait(delay):
                return
            try:
                self._serve_connection(initial=False)
                attempt = 0
            except (OSError, WebSocketException, TimeoutError, ValueError, KeyError, RuntimeError):
                continue

    def receive(self):
        try:
            self._serve_connection(initial=True)
        except BaseException as exc:
            if not self._initial_ready.is_set():
                self._initial_error = exc
                self._initial_ready.set()
                return
            if not isinstance(exc, (OSError, WebSocketException, TimeoutError, ValueError, KeyError, RuntimeError)):
                raise
        if not self.closed.is_set():
            self._reconnect()

    def call(self, capability, value=None, timeout=60):
        deadline = time.monotonic() + timeout
        request_id, future = f"d{next(self.ids)}", Future()
        while True:
            while not self.connected.is_set():
                if self.closed.is_set():
                    raise RuntimeError("The desktop's connection to the Host closed")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("The desktop's connection to the Host closed")
                self.connected.wait(min(remaining, 0.25))
            with self.lock:
                if self.closed.is_set():
                    raise RuntimeError("The desktop's connection to the Host closed")
                sock = self.socket
                if sock is not None:
                    self.pending[request_id] = future
                    break
            if deadline - time.monotonic() <= 0:
                raise TimeoutError("The desktop's connection to the Host closed")
        try:
            self._send_on(sock, {"t": "call", "id": request_id, "cap": capability}, {} if value is None else value)
            return future.result(timeout=max(0.01, deadline - time.monotonic()))
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def close(self):
        self.closed.set()
        self.connected.clear()
        with self.lock:
            sock = self.socket
            self.socket = None
        if sock is not None:
            with contextlib.suppress(OSError, RuntimeError):
                sock.close()
        self._fail_pending("The desktop's connection to the Host closed")
        if self.reader is not threading.current_thread():
            self.reader.join(10)
