"""Win32 Named Pipe and pipe-readiness helpers for `agr exec` control channels.

Uses stdlib `ctypes` only with explicit 64-bit-safe `argtypes`/`restype`,
bounded handle cleanup, and an injectable `Win32PipeApi` seam so the full
protocol and owner-verification logic can be exercised on Linux as well as
native Windows.

The server's pipe handles are asynchronous. Every operation on them goes through
`run_overlapped`, which keeps the memory of an operation until Windows has finished with it.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
from typing import Any, Callable, NamedTuple

INVALID_HANDLE_VALUE = -1 if sys.maxsize <= 2**32 else (1 << 64) - 1

FILE_TYPE_DISK = 0x0001
FILE_TYPE_CHAR = 0x0002
FILE_TYPE_PIPE = 0x0003

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080

PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000

PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008

ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_NOT_ENOUGH_MEMORY = 8
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_CONNECTED = 535
ERROR_OPERATION_ABORTED = 995
ERROR_IO_PENDING = 997

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF

TOKEN_QUERY = 0x0008
TOKEN_USER = 1
SE_KERNEL_OBJECT = 6
OWNER_SECURITY_INFORMATION = 0x00000001
SDDL_REVISION_1 = 1

SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wintypes.DWORD),
    ]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [
        ("User", _SID_AND_ATTRIBUTES),
    ]


class Win32PipeApi(NamedTuple):
    get_osfhandle: Callable[[int], int]
    get_file_type: Callable[[int], int]
    peek_named_pipe: Callable[[int], tuple[bool, int, int]]
    create_named_pipe: Callable[[str, int, int, int, int, int, int, Any], tuple[int, int]]
    connect_named_pipe: Callable[[int, Any], tuple[bool, int]]
    disconnect_named_pipe: Callable[[int], bool]
    wait_named_pipe: Callable[[str, int], tuple[bool, int]]
    create_file: Callable[[str, int, int, int, int], tuple[int, int]]
    read_file: Callable[[int, int], tuple[bytes, int]]
    write_file: Callable[[int, bytes], tuple[int, int]]
    start_read: Callable[[int, Any, Any], tuple[bool, int]]
    start_write: Callable[[int, bytes, Any], tuple[bool, int]]
    close_handle: Callable[[int], bool]
    create_event: Callable[[bool, bool], int]
    set_event: Callable[[int], bool]
    wait_for_any: Callable[[list[int], int], int]
    cancel_io_ex: Callable[[int, Any], bool]
    get_overlapped_result: Callable[[int, Any, bool], tuple[bool, int, int]]
    current_user_sid: Callable[[], bytes]
    private_security_attributes: Callable[[bytes], tuple[Any, Callable[[], None]]]
    verify_pipe_owner: Callable[[int, bytes], bool]


def is_valid_handle(handle: object) -> bool:
    return isinstance(handle, int) and handle not in (0, -1, INVALID_HANDLE_VALUE)


def _default_win32_pipe_api() -> Win32PipeApi:
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD

    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL

    kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE

    kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.ConnectNamedPipe.restype = wintypes.BOOL

    kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    kernel32.DisconnectNamedPipe.restype = wintypes.BOOL

    kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE

    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.SetEvent.restype = wintypes.BOOL

    kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.CancelIoEx.restype = wintypes.BOOL

    kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    kernel32.GetOverlappedResult.restype = wintypes.BOOL

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL

    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi32.GetLengthSid.restype = wintypes.DWORD

    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL

    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD

    def _get_osfhandle(fd: int) -> int:
        return int(msvcrt.get_osfhandle(fd))

    def _get_file_type(handle: int) -> int:
        return int(kernel32.GetFileType(handle))

    def _peek_named_pipe(handle: int) -> tuple[bool, int, int]:
        avail = wintypes.DWORD(0)
        ok = bool(kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None))
        err = 0 if ok else int(ctypes.get_last_error())
        return ok, int(avail.value), err

    def _create_named_pipe(
        name: str,
        open_mode: int,
        pipe_mode: int,
        max_instances: int,
        out_buf: int,
        in_buf: int,
        default_timeout: int,
        security_attributes: Any,
    ) -> tuple[int, int]:
        sa_ptr = ctypes.byref(security_attributes) if security_attributes is not None else None
        handle = kernel32.CreateNamedPipeW(
            name, open_mode, pipe_mode, max_instances, out_buf, in_buf, default_timeout, sa_ptr
        )
        err = 0 if is_valid_handle(handle) else int(ctypes.get_last_error())
        return int(handle) if handle is not None else INVALID_HANDLE_VALUE, err

    def _connect_named_pipe(handle: int, overlapped: Any) -> tuple[bool, int]:
        ov_ptr = ctypes.byref(overlapped) if overlapped is not None else None
        ok = bool(kernel32.ConnectNamedPipe(handle, ov_ptr))
        err = 0 if ok else int(ctypes.get_last_error())
        return ok, err

    def _disconnect_named_pipe(handle: int) -> bool:
        return bool(kernel32.DisconnectNamedPipe(handle))

    def _wait_named_pipe(name: str, timeout_ms: int) -> tuple[bool, int]:
        ok = bool(kernel32.WaitNamedPipeW(name, timeout_ms))
        err = 0 if ok else int(ctypes.get_last_error())
        return ok, err

    def _create_file(name: str, access: int, share: int, creation: int, flags: int) -> tuple[int, int]:
        handle = kernel32.CreateFileW(name, access, share, None, creation, flags, None)
        err = 0 if is_valid_handle(handle) else int(ctypes.get_last_error())
        return int(handle) if handle is not None else INVALID_HANDLE_VALUE, err

    # `_read_file` and `_write_file` pass no OVERLAPPED: only for synchronous handles (the client's).
    def _read_file(handle: int, size: int) -> tuple[bytes, int]:
        buf = ctypes.create_string_buffer(size)
        read_bytes = wintypes.DWORD(0)
        ok = bool(kernel32.ReadFile(handle, buf, size, ctypes.byref(read_bytes), None))
        err = 0 if ok else int(ctypes.get_last_error())
        return buf.raw[: int(read_bytes.value)], err

    def _write_file(handle: int, data: bytes) -> tuple[int, int]:
        written = wintypes.DWORD(0)
        ok = bool(kernel32.WriteFile(handle, data, len(data), ctypes.byref(written), None))
        err = 0 if ok else int(ctypes.get_last_error())
        return int(written.value), err

    # The byte count stays NULL here: for an asynchronous call only GetOverlappedResult knows it.
    def _start_read(handle: int, buffer: Any, overlapped: Any) -> tuple[bool, int]:
        ok = bool(kernel32.ReadFile(handle, buffer, len(buffer), None, ctypes.byref(overlapped)))
        return ok, 0 if ok else int(ctypes.get_last_error())

    def _start_write(handle: int, data: bytes, overlapped: Any) -> tuple[bool, int]:
        ok = bool(kernel32.WriteFile(handle, data, len(data), None, ctypes.byref(overlapped)))
        return ok, 0 if ok else int(ctypes.get_last_error())

    def _close_handle(handle: int) -> bool:
        return bool(kernel32.CloseHandle(handle))

    def _create_event(manual_reset: bool, initial_state: bool) -> int:
        handle = kernel32.CreateEventW(None, manual_reset, initial_state, None)
        return int(handle) if handle is not None else 0

    def _set_event(handle: int) -> bool:
        return bool(kernel32.SetEvent(handle))

    def _wait_for_any(handles: list[int], timeout_ms: int) -> int:
        array = (wintypes.HANDLE * len(handles))(*handles)
        return int(kernel32.WaitForMultipleObjects(len(handles), array, False, timeout_ms))

    def _cancel_io_ex(handle: int, overlapped: Any) -> bool:
        ov_ptr = ctypes.byref(overlapped) if overlapped is not None else None
        return bool(kernel32.CancelIoEx(handle, ov_ptr))

    def _get_overlapped_result(handle: int, overlapped: Any, wait: bool) -> tuple[bool, int, int]:
        transferred = wintypes.DWORD(0)
        ok = bool(kernel32.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), wait))
        err = 0 if ok else int(ctypes.get_last_error())
        return ok, int(transferred.value), err

    def _current_user_sid() -> bytes:
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(needed))
            buf = ctypes.create_string_buffer(int(needed.value))
            if not advapi32.GetTokenInformation(token, TOKEN_USER, buf, needed, ctypes.byref(needed)):
                raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
            tu = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
            sid_len = int(advapi32.GetLengthSid(tu.User.Sid))
            return ctypes.string_at(tu.User.Sid, sid_len)
        finally:
            kernel32.CloseHandle(token)

    def _private_security_attributes(sid_bytes: bytes) -> tuple[Any, Callable[[], None]]:
        sid_buf = ctypes.create_string_buffer(sid_bytes)
        sid_str = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(sid_buf, ctypes.byref(sid_str)):
            raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
        try:
            sddl = f"O:{sid_str.value}D:P(A;;GA;;;{sid_str.value})"
        finally:
            kernel32.LocalFree(sid_str)
        sd_ptr = ctypes.c_void_p()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise OSError(ctypes.get_last_error(), "ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
        sa.lpSecurityDescriptor = sd_ptr
        sa.bInheritHandle = False

        def _cleanup() -> None:
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr)
                sd_ptr.value = None

        return sa, _cleanup

    def _verify_pipe_owner(handle: int, expected_sid: bytes) -> bool:
        owner_sid = ctypes.c_void_p()
        sd_ptr = ctypes.c_void_p()
        rc = advapi32.GetSecurityInfo(
            handle,
            SE_KERNEL_OBJECT,
            OWNER_SECURITY_INFORMATION,
            ctypes.byref(owner_sid),
            None,
            None,
            None,
            ctypes.byref(sd_ptr),
        )
        if rc != 0:
            return False
        try:
            if not owner_sid.value:
                return False
            expected_buf = ctypes.create_string_buffer(expected_sid)
            return bool(advapi32.EqualSid(owner_sid, expected_buf))
        finally:
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr)

    return Win32PipeApi(
        get_osfhandle=_get_osfhandle,
        get_file_type=_get_file_type,
        peek_named_pipe=_peek_named_pipe,
        create_named_pipe=_create_named_pipe,
        connect_named_pipe=_connect_named_pipe,
        disconnect_named_pipe=_disconnect_named_pipe,
        wait_named_pipe=_wait_named_pipe,
        create_file=_create_file,
        read_file=_read_file,
        write_file=_write_file,
        start_read=_start_read,
        start_write=_start_write,
        close_handle=_close_handle,
        create_event=_create_event,
        set_event=_set_event,
        wait_for_any=_wait_for_any,
        cancel_io_ex=_cancel_io_ex,
        get_overlapped_result=_get_overlapped_result,
        current_user_sid=_current_user_sid,
        private_security_attributes=_private_security_attributes,
        verify_pipe_owner=_verify_pipe_owner,
    )


def active_win32_pipe_api(win32_api: Win32PipeApi | None = None, *, is_win32: bool | None = None) -> Win32PipeApi | None:
    if win32_api is not None:
        return win32_api
    use_win32 = sys.platform == "win32" if is_win32 is None else is_win32
    if not use_win32:
        return None
    return _default_win32_pipe_api()


def run_overlapped(
    api: Win32PipeApi,
    handle: int,
    start: Callable[[Any], tuple[bool, int]],
    *,
    timeout_ms: int = INFINITE,
    stop_event: int = 0,
) -> tuple[int, int]:
    """Run one asynchronous operation on `handle` to its end; return `(bytes transferred, win32 error)`.

    `start(overlapped)` starts it. Windows writes to the OVERLAPPED structure, and for a read to the
    buffer, until the operation has ended. So this function returns only after that end: when the time
    is over or `stop_event` is set, it cancels the operation and still waits for the end. `start` must
    own the data buffer, and the caller closes `handle` and `stop_event` only after the return.
    """
    event = api.create_event(True, False)
    if not is_valid_handle(event):
        return 0, ERROR_NOT_ENOUGH_MEMORY
    try:
        overlapped = _OVERLAPPED()
        overlapped.hEvent = event
        ok, err = start(overlapped)
        if not ok and err != ERROR_IO_PENDING:
            return 0, err
        ended = ok
        try:
            if not ended:
                handles = [event, stop_event] if stop_event else [event]
                ended = api.wait_for_any(handles, timeout_ms) == WAIT_OBJECT_0
        finally:
            if not ended:
                api.cancel_io_ex(handle, overlapped)
            # Also after a cancel: only this wait proves that Windows is done with the memory.
            _, transferred, err = api.get_overlapped_result(handle, overlapped, True)
        return transferred, err
    finally:
        api.close_handle(event)


def read_overlapped(
    api: Win32PipeApi, handle: int, size: int, *, timeout_ms: int, stop_event: int = 0
) -> tuple[bytes, int]:
    buffer = ctypes.create_string_buffer(size)
    count, err = run_overlapped(
        api, handle, lambda ov: api.start_read(handle, buffer, ov), timeout_ms=timeout_ms, stop_event=stop_event
    )
    return buffer.raw[:count], err


def write_overlapped(api: Win32PipeApi, handle: int, data: bytes, *, timeout_ms: int) -> tuple[int, int]:
    return run_overlapped(api, handle, lambda ov: api.start_write(handle, data, ov), timeout_ms=timeout_ms)
