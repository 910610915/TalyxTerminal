"""Process-owned OS network route/proxy change observation; no transport or source policy."""
from __future__ import annotations

import atexit
import ctypes
import sys
import threading
from collections.abc import Callable

# Modules report only origins where the OS actually rejected a proxy script. The Host owns the settings view.
pac_failures: set[str] = set()
report_pac_failure = pac_failures.add

_MACOS_COREFOUNDATION_LIB = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_MACOS_SYSTEMCONFIGURATION_LIB = "/System/Library/Frameworks/SystemConfiguration.framework/SystemConfiguration"
_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_RUNLOOP_SLICE_SECONDS = 0.5
MACOS_WATCHED_KEYS: tuple[str, ...] = (
    "State:/Network/Global/IPv4",
    "State:/Network/Global/IPv6",
    "State:/Network/Global/Proxies",
)
_SC_CALLBACK = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


class _MacOSDynamicStoreWatcher:
    """Background daemon thread running a CFRunLoop subscribed to SystemConfiguration network/proxy keys."""

    def __init__(
        self,
        on_change: Callable[[], None],
        *,
        keys: tuple[str, ...] = MACOS_WATCHED_KEYS,
    ) -> None:
        self._on_change = on_change
        self._keys = keys
        self._lock = threading.Lock()
        self._started = threading.Event()
        self._ok = False
        self._stop_requested = False
        self._runloop: int | None = None
        self._thread: threading.Thread | None = None

        self._cf = ctypes.CDLL(_MACOS_COREFOUNDATION_LIB)
        self._sc = ctypes.CDLL(_MACOS_SYSTEMCONFIGURATION_LIB)

        p = ctypes.c_void_p

        def bind(lib, name: str, restype, *argtypes):
            fn = getattr(lib, name)
            fn.argtypes = list(argtypes)
            fn.restype = restype
            return fn

        self._CFRetain = bind(self._cf, "CFRetain", p, p)
        self._CFRelease = bind(self._cf, "CFRelease", None, p)
        self._CFStringCreateWithCString = bind(
            self._cf, "CFStringCreateWithCString", p, p, ctypes.c_char_p, ctypes.c_uint32
        )
        self._CFArrayCreate = bind(self._cf, "CFArrayCreate", p, p, ctypes.POINTER(p), ctypes.c_long, p)
        self._CFRunLoopGetCurrent = bind(self._cf, "CFRunLoopGetCurrent", p)
        self._CFRunLoopAddSource = bind(self._cf, "CFRunLoopAddSource", None, p, p, p)
        self._CFRunLoopRemoveSource = bind(self._cf, "CFRunLoopRemoveSource", None, p, p, p)
        self._CFRunLoopRunInMode = bind(
            self._cf, "CFRunLoopRunInMode", ctypes.c_int32, p, ctypes.c_double, ctypes.c_bool
        )
        self._CFRunLoopStop = bind(self._cf, "CFRunLoopStop", None, p)

        self._SCDynamicStoreCreate = bind(self._sc, "SCDynamicStoreCreate", p, p, p, _SC_CALLBACK, p)
        self._SCDynamicStoreSetNotificationKeys = bind(
            self._sc, "SCDynamicStoreSetNotificationKeys", ctypes.c_bool, p, p, p
        )
        self._SCDynamicStoreCreateRunLoopSource = bind(
            self._sc, "SCDynamicStoreCreateRunLoopSource", p, p, p, ctypes.c_long
        )

        self._default_mode = ctypes.c_void_p.in_dll(self._cf, "kCFRunLoopDefaultMode").value
        self._array_callbacks_ptr = ctypes.addressof(ctypes.c_byte.in_dll(self._cf, "kCFTypeArrayCallBacks"))
        self._callback = _SC_CALLBACK(self._handle_change)

    def _handle_change(self, _store, _changed_keys, _info) -> None:
        if not self._stop_requested:
            self._on_change()

    def _run(self) -> None:
        cf_name = None
        key_refs: list[int] = []
        cf_keys = None
        store = None
        source = None
        runloop = None
        try:
            cf_name = self._CFStringCreateWithCString(None, b"talyx.network_changes", _K_CF_STRING_ENCODING_UTF8)
            if not cf_name:
                return
            store = self._SCDynamicStoreCreate(None, cf_name, self._callback, None)
            if not store:
                return
            for key in self._keys:
                ref = self._CFStringCreateWithCString(None, key.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8)
                if not ref:
                    return
                key_refs.append(ref)
            arr_buf = (ctypes.c_void_p * len(key_refs))(*key_refs)
            cf_keys = self._CFArrayCreate(None, arr_buf, len(key_refs), self._array_callbacks_ptr)
            if not cf_keys:
                return
            if not self._SCDynamicStoreSetNotificationKeys(store, cf_keys, None):
                return
            source = self._SCDynamicStoreCreateRunLoopSource(None, store, 0)
            if not source:
                return
            runloop = self._CFRunLoopGetCurrent()
            if not runloop:
                return
            self._CFRunLoopAddSource(runloop, source, self._default_mode)
            with self._lock:
                retained = self._CFRetain(runloop)
                if not retained:
                    return
                self._runloop = retained
            self._ok = True
            self._started.set()
            while True:
                with self._lock:
                    if self._stop_requested:
                        break
                self._CFRunLoopRunInMode(self._default_mode, _RUNLOOP_SLICE_SECONDS, False)
        finally:
            self._started.set()
            with self._lock:
                published = self._runloop
                self._runloop = None
            try:
                if runloop and source:
                    self._CFRunLoopRemoveSource(runloop, source, self._default_mode)
            finally:
                if published:
                    self._CFRelease(published)
                if source:
                    self._CFRelease(source)
                if store:
                    self._CFRelease(store)
                if cf_keys:
                    self._CFRelease(cf_keys)
                for ref in key_refs:
                    self._CFRelease(ref)
                if cf_name:
                    self._CFRelease(cf_name)

    def start(self, timeout: float = 5.0) -> bool:
        self._thread = threading.Thread(target=self._run, name="talyx-macos-network-changes", daemon=True)
        self._thread.start()
        self._started.wait(timeout)
        return self._ok

    def close(self) -> None:
        retained: int | None = None
        with self._lock:
            self._stop_requested = True
            if self._runloop:
                retained = self._CFRetain(self._runloop)
        if retained:
            try:
                self._CFRunLoopStop(retained)
            finally:
                self._CFRelease(retained)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


def _create_macos_watcher(on_change: Callable[[], None]):
    return _MacOSDynamicStoreWatcher(on_change)


class NetworkChanges:
    def __init__(self):
        self.epoch = 0
        self.observation = "unavailable"
        self._handles = []
        self._callbacks = []
        self._mac_watcher = None
        self._closed = False
        if sys.platform == "win32":
            self._init_windows()
        elif sys.platform == "darwin":
            self._init_macos()

    def _init_windows(self) -> None:
        try:
            self._library = ctypes.WinDLL("iphlpapi.dll")
            callback_type = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
            for name in ("NotifyRouteChange2", "NotifyIpInterfaceChange", "NotifyUnicastIpAddressChange"):
                callback = callback_type(self._interface_changed if name == "NotifyIpInterfaceChange" else self._changed)
                register = getattr(self._library, name)
                register.argtypes = [ctypes.c_ushort, callback_type, ctypes.c_void_p, ctypes.c_ubyte, ctypes.POINTER(ctypes.c_void_p)]
                register.restype = ctypes.c_ulong
                handle = ctypes.c_void_p()
                if register(0, callback, None, 0, ctypes.byref(handle)) != 0:
                    raise OSError("Windows IP change registration failed")
                self._callbacks.append(callback)
                self._handles.append(handle)
            self.observation = "windows_ip_notifications"
        except (AttributeError, OSError):
            self.close()
            self.observation = "unavailable"

    def _init_macos(self) -> None:
        try:
            watcher = _create_macos_watcher(self._macos_changed)
            if not watcher.start():
                watcher.close()
                self.observation = "unavailable"
                return
            self._mac_watcher = watcher
            self.observation = "macos_scdynamicstore"
        except (AttributeError, OSError):
            self.close()
            self.observation = "unavailable"

    def _changed(self, _context, _row, notification):
        # MibInitialNotification does not establish a network change. Never read
        # or retain the OS-owned row pointer, and never cancel from this callback.
        if not self._closed and notification != 3:
            self.epoch += 1

    def _macos_changed(self) -> None:
        if not self._closed:
            self.epoch += 1

    def bump(self) -> int:
        """Advance the route epoch explicitly (for example on OS sleep/wake resume)."""
        self.epoch += 1
        return self.epoch

    def _interface_changed(self, context, row, notification):
        # Windows reports interface parameter refreshes (MibParameterNotification)
        # about once a minute; they move no route. Added or removed interfaces do.
        if notification != 0:
            self._changed(context, row, notification)

    def close(self):
        self._closed = True
        if self._handles:
            cancel = self._library.CancelMibChangeNotify2
            cancel.argtypes = [ctypes.c_void_p]
            cancel.restype = ctypes.c_ulong
            failures = [handle for handle in self._handles if cancel(handle) != 0]
            self._handles = failures
            if not failures:
                self._callbacks.clear()
        if self._mac_watcher is not None:
            watcher = self._mac_watcher
            self._mac_watcher = None
            watcher.close()


_guard = threading.Lock()
_changes = None


def network_changes():
    global _changes
    with _guard:
        if _changes is None:
            _changes = NetworkChanges()
            atexit.register(_changes.close)
        return _changes


def bump_route_epoch() -> int:
    """Advance the process route epoch (used on OS power resume to invalidate stale network routes)."""
    return network_changes().bump()


def system_route_epoch():
    changes = network_changes()
    return changes.epoch if changes.observation != "unavailable" else None


def route_observation():
    changes = network_changes()
    return {"routeEpoch": system_route_epoch(), "routeObservation": changes.observation}
