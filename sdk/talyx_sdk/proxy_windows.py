"""Read a WinHTTP PAC result in its returned order. WinHTTP runs WPAD and scripts out of process."""
import ctypes as ct
from concurrent.futures import Future
from ctypes import wintypes as wt

from .network import ProxyRoute, UnsupportedProxyScript, _proxy_url

_HANDLE = wt.HANDLE
_DWORD = wt.DWORD
_PTR = ct.c_size_t
_CALLBACK = ct.WINFUNCTYPE(None, _HANDLE, _PTR, _DWORD, wt.LPVOID, _DWORD)
_REQUEST_ERROR = 0x00200000
_PROXY_COMPLETE = 0x01000000
_IO_PENDING = 997


class _Options(ct.Structure):
    _fields_ = [("flags", _DWORD), ("detect", _DWORD), ("script", wt.LPCWSTR),
                ("reserved", wt.LPVOID), ("reserved_flags", _DWORD), ("auto_logon", wt.BOOL)]


class _Entry(ct.Structure):
    _fields_ = [("is_proxy", wt.BOOL), ("bypass", wt.BOOL), ("scheme", ct.c_int),
                ("host", wt.LPWSTR), ("port", wt.WORD)]


class _Result(ct.Structure):
    _fields_ = [("count", _DWORD), ("entries", ct.POINTER(_Entry))]


class _AsyncResult(ct.Structure):
    _fields_ = [("result", _PTR), ("error", _DWORD)]


_api = ct.WinDLL("winhttp", use_last_error=True)


def _bind(name, result, *args):
    function = getattr(_api, name)
    function.argtypes, function.restype = args, result
    return function


_open = _bind("WinHttpOpen", _HANDLE, wt.LPCWSTR, _DWORD, wt.LPCWSTR, wt.LPCWSTR, _DWORD)
_resolver = _bind("WinHttpCreateProxyResolver", _DWORD, _HANDLE, ct.POINTER(_HANDLE))
_callback = _bind("WinHttpSetStatusCallback", ct.c_void_p, _HANDLE, _CALLBACK, _DWORD, _PTR)
_lookup = _bind("WinHttpGetProxyForUrlEx", _DWORD, _HANDLE, wt.LPCWSTR, ct.POINTER(_Options), _PTR)
_result = _bind("WinHttpGetProxyResult", _DWORD, _HANDLE, ct.POINTER(_Result))
_free = _bind("WinHttpFreeProxyResult", None, ct.POINTER(_Result))
_close = _bind("WinHttpCloseHandle", wt.BOOL, _HANDLE)


@_CALLBACK
def _complete(handle, context, status, info, size):
    pending = ct.cast(context, ct.POINTER(ct.py_object))[0]
    error = ct.cast(info, ct.POINTER(_AsyncResult)).contents.error if status == _REQUEST_ERROR else 0
    pending.set_result(error)


def resolve(script: str | None, url: str) -> ProxyRoute | None:
    pending = Future()
    context = ct.py_object(pending)
    session = _open("TALYX", 1, None, None, 0x10000000)  # no proxy for discovery; async resolver
    if not session:
        raise ct.WinError(ct.get_last_error())
    resolver = _HANDLE()
    try:
        code = _resolver(session, ct.byref(resolver))
        if code:
            raise ct.WinError(code)
        previous = _callback(resolver, _complete, _PROXY_COMPLETE | _REQUEST_ERROR, 0)
        if previous == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        options = _Options(2, 0, script) if script else _Options(1, 3)  # explicit PAC, or DHCP + DNS WPAD
        code = _lookup(resolver, url, ct.byref(options), ct.addressof(context))
        if code == _IO_PENDING:
            code = pending.result()
        # Timeout, DNS, unreachable, download, service, WPAD; or a script Windows could not read or evaluate.
        if code in {12002, 12007, 12029, 12167, 12178, 12180, 12166, 12177}:
            return None
        if code == 12176:  # invalid script type (e.g. a non-.pac URL with an HTML Content-Type)
            raise UnsupportedProxyScript("WinHTTP rejected the PAC content type")
        if code:
            raise ct.WinError(code)
        result = _Result()
        code = _result(resolver, ct.byref(result))
        if code:
            raise ct.WinError(code)
        try:
            return _route_from_entries(result)
        finally:
            _free(ct.byref(result))
    finally:
        if resolver:
            _close(resolver)
        _close(session)


def _route_from_entries(result: _Result) -> ProxyRoute | None:
    for index in range(result.count):
        entry = result.entries[index]
        if not entry.is_proxy:
            return ProxyRoute(pac=True)
        scheme = {1: "http", 4: "socks5"}.get(entry.scheme)  # an HTTPS (TLS) proxy entry is skipped
        if not scheme or not entry.host or not entry.port:
            continue
        host = entry.host
        address = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return ProxyRoute(_proxy_url(f"{scheme}://{address}:{entry.port}"), pac=True)
    return None
