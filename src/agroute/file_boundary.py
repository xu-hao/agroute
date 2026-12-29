"""Cross-platform user-data roots, path comparison, and Win32 file/security boundaries.

Provides stdlib-only POSIX and Win32 (`ctypes`) primitives shared by `files.py`,
`state.py`, `trust.py`, `source_reads.py`, `token_ledger.py`, and downstream
native readers and worker control.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path, PureWindowsPath
import stat
import sys
import threading
from typing import NamedTuple

from .validation import AgRouteError

# ---------------------------------------------------------------------------
# Win32 constants (all public Microsoft Win32 SDK values)
# ---------------------------------------------------------------------------

FILE_TYPE_UNKNOWN = 0x0000
FILE_TYPE_DISK = 0x0001
FILE_TYPE_CHAR = 0x0002
FILE_TYPE_PIPE = 0x0003

FILE_ATTRIBUTE_READONLY = 0x00000001
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400

IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
IO_REPARSE_TAG_SYMLINK = 0xA000000C
_LINK_REPARSE_TAGS = frozenset({IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK})

FILE_LIST_DIRECTORY = 0x00000001
FILE_READ_DATA = 0x00000001
FILE_ADD_FILE = 0x00000002
FILE_WRITE_DATA = 0x00000002
FILE_APPEND_DATA = 0x00000004
FILE_WRITE_EA = 0x00000010
FILE_TRAVERSE = 0x00000020
FILE_WRITE_ATTRIBUTES = 0x00000100
DELETE = 0x00010000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
GENERIC_ALL = 0x10000000
GENERIC_WRITE = 0x40000000
GENERIC_READ = 0x80000000

WIN32_WRITE_ACCESS_MASK = (
    FILE_WRITE_DATA
    | FILE_APPEND_DATA
    | FILE_WRITE_EA
    | FILE_WRITE_ATTRIBUTES
    | DELETE
    | WRITE_DAC
    | WRITE_OWNER
    | GENERIC_WRITE
    | GENERIC_ALL
)

FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
_FILE_SHARE_ALL = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE

OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
TOKEN_OWNER_CLASS = 4

SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x00000001
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

ACL_SIZE_INFORMATION_CLASS = 2
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
SDDL_REVISION_1 = 1

ERROR_SUCCESS = 0
ERROR_INVALID_FUNCTION = 1
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_WRITE_PROTECT = 19
ERROR_SHARING_VIOLATION = 32
ERROR_NOT_SUPPORTED = 50
ERROR_INSUFFICIENT_BUFFER = 122

WIN32_SID_SYSTEM = "S-1-5-18"
WIN32_SID_ADMINISTRATORS = "S-1-5-32-544"
WIN32_SID_EVERYONE = "S-1-1-0"
WIN32_SID_AUTHENTICATED_USERS = "S-1-5-11"
WIN32_SID_USERS = "S-1-5-32-545"

# ---------------------------------------------------------------------------
# Injectable platform & Win32 ctypes seam
# ---------------------------------------------------------------------------

_PLATFORM_OVERRIDE: str | None = None


def active_platform(platform: str | None = None) -> str:
    if platform is not None:
        return platform
    if _PLATFORM_OVERRIDE is not None:
        return _PLATFORM_OVERRIDE
    return sys.platform


def is_windows(platform: str | None = None) -> bool:
    return active_platform(platform) == "win32"


class Win32FileSecurityInfo(NamedTuple):
    """Parsed owner SID and DACL ACEs from a Win32 file security descriptor."""

    owner_sid: str
    dacl_present: bool
    dacl_is_null: bool
    aces: tuple[tuple[int, int, str], ...]  # (ace_type, access_mask, trustee_sid)


class Win32HandleInfo(NamedTuple):
    """Opened-handle file type, attributes, and volume/index identity."""

    file_type: int
    file_attributes: int
    volume_serial: int
    file_index: int


class Win32FileApi(NamedTuple):
    """Injectable Win32 file-security, handle-validation, and access-probe entry points."""

    get_current_user_sids: Callable[[], tuple[str, str]]
    get_handle_security: Callable[[int], Win32FileSecurityInfo]
    set_path_owner_only_dacl: Callable[[str, str], None]
    get_handle_info: Callable[[int], Win32HandleInfo]
    check_path_access: Callable[[str, int, bool], bool]


_WIN32_FILE_API: Win32FileApi | None = None
_DEFAULT_WIN32_FILE_API: Win32FileApi | None = None


class _FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", _FileTime),
        ("ftLastAccessTime", _FileTime),
        ("ftLastWriteTime", _FileTime),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", ctypes.c_uint32),
    ]


class _TokenUser(ctypes.Structure):
    _fields_ = [("User", _SidAndAttributes)]


class _TokenOwner(ctypes.Structure):
    _fields_ = [("Owner", ctypes.c_void_p)]


class _AclSizeInformation(ctypes.Structure):
    _fields_ = [
        ("AceCount", ctypes.c_uint32),
        ("AclBytesInUse", ctypes.c_uint32),
        ("AclBytesFree", ctypes.c_uint32),
    ]


class _AceHeader(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_uint8),
        ("AceFlags", ctypes.c_uint8),
        ("AceSize", ctypes.c_uint16),
    ]


class _AccessAcePrefix(ctypes.Structure):
    _fields_ = [
        ("Header", _AceHeader),
        ("Mask", ctypes.c_uint32),
    ]


def _invalid_handle_values() -> tuple[object, ...]:
    mask = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
    return (None, 0, -1, mask)


def _win32_os_error(winerror: int, message: str) -> OSError:
    if winerror == ERROR_ACCESS_DENIED:
        return PermissionError(errno.EACCES, f"{message} (WinError {winerror})")
    if winerror in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
        return FileNotFoundError(errno.ENOENT, f"{message} (WinError {winerror})")
    return OSError(errno.EIO, f"{message} (WinError {winerror})")


def _default_win32_file_api() -> Win32FileApi:
    global _DEFAULT_WIN32_FILE_API
    if _DEFAULT_WIN32_FILE_API is not None:
        return _DEFAULT_WIN32_FILE_API

    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    kernel32.GetFileType.argtypes = [ctypes.c_void_p]
    kernel32.GetFileType.restype = ctypes.c_uint32

    kernel32.GetFileInformationByHandle.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    kernel32.GetFileInformationByHandle.restype = ctypes.c_int

    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.OpenProcessToken.restype = ctypes.c_int

    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.GetTokenInformation.restype = ctypes.c_int

    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = ctypes.c_int

    advapi32.GetSecurityInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = ctypes.c_uint32

    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    advapi32.GetAclInformation.restype = ctypes.c_int

    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = ctypes.c_int

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int

    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = ctypes.c_int

    advapi32.SetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = ctypes.c_uint32

    invalid_handles = _invalid_handle_values()

    def _sid_to_str(psid: int | None) -> str:
        if not psid:
            return ""
        str_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(str_ptr)):
            raise _win32_os_error(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
        try:
            return ctypes.wstring_at(str_ptr.value)
        finally:
            if str_ptr.value:
                kernel32.LocalFree(str_ptr.value)

    def _query_token_sid(token_handle: ctypes.c_void_p, info_class: int) -> str:
        needed = ctypes.c_uint32(0)
        advapi32.GetTokenInformation(token_handle, info_class, None, 0, ctypes.byref(needed))
        err = ctypes.get_last_error()
        if err != ERROR_INSUFFICIENT_BUFFER or needed.value == 0:
            raise _win32_os_error(err, "GetTokenInformation size query failed")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token_handle, info_class, buf, needed.value, ctypes.byref(needed)):
            raise _win32_os_error(ctypes.get_last_error(), "GetTokenInformation failed")
        if info_class == TOKEN_USER_CLASS:
            psid = _TokenUser.from_buffer(buf).User.Sid
        else:
            psid = _TokenOwner.from_buffer(buf).Owner
        return _sid_to_str(psid)

    def get_current_user_sids() -> tuple[str, str]:
        token = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            raise _win32_os_error(ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            return (
                _query_token_sid(token, TOKEN_USER_CLASS),
                _query_token_sid(token, TOKEN_OWNER_CLASS),
            )
        finally:
            kernel32.CloseHandle(token)

    def _fd_to_handle(fd: int) -> int:
        os_handle = msvcrt.get_osfhandle(fd)
        if os_handle in invalid_handles:
            raise OSError(errno.EBADF, "invalid Win32 file handle")
        return os_handle

    def get_handle_security(fd: int) -> Win32FileSecurityInfo:
        os_handle = _fd_to_handle(fd)
        owner_ptr = ctypes.c_void_p()
        dacl_ptr = ctypes.c_void_p()
        sd_ptr = ctypes.c_void_p()
        status = advapi32.GetSecurityInfo(
            os_handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_ptr),
            None,
            ctypes.byref(dacl_ptr),
            None,
            ctypes.byref(sd_ptr),
        )
        if status != ERROR_SUCCESS:
            raise _win32_os_error(int(status), "GetSecurityInfo failed")
        try:
            owner_sid = _sid_to_str(owner_ptr.value)
            present = ctypes.c_int(0)
            sd_dacl = ctypes.c_void_p()
            defaulted = ctypes.c_int(0)
            if not advapi32.GetSecurityDescriptorDacl(
                sd_ptr, ctypes.byref(present), ctypes.byref(sd_dacl), ctypes.byref(defaulted)
            ):
                raise _win32_os_error(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
            dacl_present = bool(present.value)
            effective_dacl = sd_dacl.value or dacl_ptr.value
            if not dacl_present or not effective_dacl:
                return Win32FileSecurityInfo(owner_sid, dacl_present, not bool(effective_dacl), ())
            acl_info = _AclSizeInformation()
            if not advapi32.GetAclInformation(
                effective_dacl,
                ctypes.byref(acl_info),
                ctypes.sizeof(acl_info),
                ACL_SIZE_INFORMATION_CLASS,
            ):
                raise _win32_os_error(ctypes.get_last_error(), "GetAclInformation failed")
            aces: list[tuple[int, int, str]] = []
            for idx in range(acl_info.AceCount):
                ace_ptr = ctypes.c_void_p()
                if not advapi32.GetAce(effective_dacl, idx, ctypes.byref(ace_ptr)):
                    raise _win32_os_error(ctypes.get_last_error(), "GetAce failed")
                prefix = _AccessAcePrefix.from_address(ace_ptr.value)
                ace_type = int(prefix.Header.AceType)
                if ace_type in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE):
                    sid_addr = ace_ptr.value + ctypes.sizeof(_AccessAcePrefix)
                    aces.append((ace_type, int(prefix.Mask), _sid_to_str(sid_addr)))
            return Win32FileSecurityInfo(owner_sid, True, False, tuple(aces))
        finally:
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr.value)

    def set_path_owner_only_dacl(path_str: str, user_sid: str) -> None:
        sddl = f"D:P(A;;FA;;;{user_sid})(A;;FA;;;SY)(A;;FA;;;BA)"
        sd_ptr = ctypes.c_void_p()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise _win32_os_error(ctypes.get_last_error(), "ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
        try:
            present = ctypes.c_int(0)
            dacl_ptr = ctypes.c_void_p()
            defaulted = ctypes.c_int(0)
            if not advapi32.GetSecurityDescriptorDacl(
                sd_ptr, ctypes.byref(present), ctypes.byref(dacl_ptr), ctypes.byref(defaulted)
            ):
                raise _win32_os_error(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
            status = advapi32.SetNamedSecurityInfoW(
                path_str,
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                dacl_ptr.value,
                None,
            )
            if status not in (ERROR_SUCCESS, ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED):
                raise _win32_os_error(int(status), "SetNamedSecurityInfoW failed")
        finally:
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr.value)

    def get_handle_info(fd: int) -> Win32HandleInfo:
        os_handle = _fd_to_handle(fd)
        file_type = int(kernel32.GetFileType(os_handle))
        if file_type == FILE_TYPE_UNKNOWN:
            err = ctypes.get_last_error()
            if err != ERROR_SUCCESS:
                raise _win32_os_error(err, "GetFileType failed")
        if file_type != FILE_TYPE_DISK:
            return Win32HandleInfo(file_type, 0, 0, 0)
        info = _ByHandleFileInformation()
        if not kernel32.GetFileInformationByHandle(os_handle, ctypes.byref(info)):
            raise _win32_os_error(ctypes.get_last_error(), "GetFileInformationByHandle failed")
        return Win32HandleInfo(
            file_type=file_type,
            file_attributes=int(info.dwFileAttributes),
            volume_serial=int(info.dwVolumeSerialNumber),
            file_index=(int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
        )

    def check_path_access(path_str: str, desired_access: int, is_dir: bool) -> bool:
        flags = FILE_FLAG_BACKUP_SEMANTICS if is_dir else 0
        handle = kernel32.CreateFileW(
            path_str,
            desired_access,
            _FILE_SHARE_ALL,
            None,
            OPEN_EXISTING,
            flags,
            None,
        )
        if handle not in invalid_handles:
            kernel32.CloseHandle(handle)
            return True
        err = ctypes.get_last_error()
        if err in (ERROR_ACCESS_DENIED, ERROR_WRITE_PROTECT, ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
            return False
        if err == ERROR_SHARING_VIOLATION:
            return False
        return False

    _DEFAULT_WIN32_FILE_API = Win32FileApi(
        get_current_user_sids=get_current_user_sids,
        get_handle_security=get_handle_security,
        set_path_owner_only_dacl=set_path_owner_only_dacl,
        get_handle_info=get_handle_info,
        check_path_access=check_path_access,
    )
    return _DEFAULT_WIN32_FILE_API


def active_win32_file_api(win32_api: Win32FileApi | None = None) -> Win32FileApi | None:
    if win32_api is not None:
        return win32_api
    if _WIN32_FILE_API is not None:
        return _WIN32_FILE_API
    if is_windows():
        return _default_win32_file_api()
    return None


# ---------------------------------------------------------------------------
# Path normalization & comparison (Windows extended prefixes, case, slashes)
# ---------------------------------------------------------------------------


def strip_win32_extended_prefix(path_str: str) -> str:
    """Strip `\\\\?\\` / `\\\\?\\UNC\\` prefixes from standard Windows paths while keeping volume GUIDs."""
    upper = path_str[:8].upper()
    if upper == "\\\\?\\UNC\\":
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\") and len(path_str) >= 6 and path_str[5] == ":":
        return path_str[4:]
    return path_str


def canonical_path_key(path: str | os.PathLike[str], *, platform: str | None = None) -> str:
    """Return a canonical comparison/dict key for `path`."""
    raw = os.fspath(path)
    if not is_windows(platform):
        return raw
    cleaned = strip_win32_extended_prefix(raw)
    return str(PureWindowsPath(cleaned)).lower()


def paths_equal(
    a: str | os.PathLike[str] | None,
    b: str | os.PathLike[str] | None,
    *,
    platform: str | None = None,
) -> bool:
    """Compare two paths with platform-appropriate semantics (case/slash/prefix aware on Windows)."""
    if a is None or b is None:
        return a is b
    if is_windows(platform):
        return canonical_path_key(a, platform="win32") == canonical_path_key(b, platform="win32")
    return Path(a) == Path(b)


def path_is_relative_to(
    path: str | os.PathLike[str],
    base: str | os.PathLike[str],
    *,
    platform: str | None = None,
) -> bool:
    """Return whether `path` is equal to or inside `base`."""
    if is_windows(platform):
        p = PureWindowsPath(strip_win32_extended_prefix(os.fspath(path)).lower())
        b = PureWindowsPath(strip_win32_extended_prefix(os.fspath(base)).lower())
        return p.is_relative_to(b)
    return Path(path).is_relative_to(Path(base))


def relative_posix_or_str(
    path: str | os.PathLike[str],
    base: str | os.PathLike[str],
    *,
    platform: str | None = None,
) -> str:
    """`path` relative to `base` using POSIX separators when inside, else `str(path)`."""
    if is_windows(platform):
        p_raw = strip_win32_extended_prefix(os.fspath(path))
        b_raw = strip_win32_extended_prefix(os.fspath(base))
        if path_is_relative_to(p_raw, b_raw, platform="win32"):
            p_parts = PureWindowsPath(p_raw).parts
            b_parts = PureWindowsPath(b_raw).parts
            rel = p_parts[len(b_parts):]
            return "/".join(rel) if rel else "."
        return p_raw
    p, b = Path(path), Path(base)
    return p.relative_to(b).as_posix() if p.is_relative_to(b) else str(p)


# ---------------------------------------------------------------------------
# User-data roots (roaming config/approvals vs local state/spool)
# ---------------------------------------------------------------------------


def _expand_root_value(raw: str, setting: str) -> Path:
    literal = Path(raw)
    if raw.startswith("~"):
        try:
            return literal.expanduser()
        except RuntimeError as exc:
            if not (Path(".") / literal).exists():
                raise AgRouteError(
                    f"{setting}: {raw!r} not found: no file or directory has that name, "
                    "and it names no known home directory"
                ) from exc
    return literal


def _resolve_home_fallback(setting: str, home: str | os.PathLike[str] | None) -> Path:
    if home is not None:
        return Path(home)
    try:
        return Path.home()
    except RuntimeError as exc:
        raise AgRouteError(
            f"{setting}: environment variable is unset and the user home directory cannot be determined"
        ) from exc


def roaming_config_home(
    *,
    env: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
    platform: str | None = None,
) -> Path:
    """Per-user root for roaming configuration and approvals (`%APPDATA%` on Windows, `XDG_CONFIG_HOME` on POSIX)."""
    environ = os.environ if env is None else env
    if is_windows(platform):
        appdata = environ.get("APPDATA")
        if appdata:
            return _expand_root_value(appdata, "APPDATA")
        return _resolve_home_fallback("APPDATA", home) / "AppData" / "Roaming"
    xdg = environ.get("XDG_CONFIG_HOME")
    if xdg:
        return _expand_root_value(xdg, "XDG_CONFIG_HOME")
    return _resolve_home_fallback("XDG_CONFIG_HOME", home) / ".config"


def local_data_home(
    *,
    env: Mapping[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
    platform: str | None = None,
) -> Path:
    """Per-user root for machine-local state and spool (`%LOCALAPPDATA%` on Windows, `XDG_DATA_HOME` on POSIX)."""
    environ = os.environ if env is None else env
    if is_windows(platform):
        local_appdata = environ.get("LOCALAPPDATA")
        if local_appdata:
            return _expand_root_value(local_appdata, "LOCALAPPDATA")
        return _resolve_home_fallback("LOCALAPPDATA", home) / "AppData" / "Local"
    xdg = environ.get("XDG_DATA_HOME")
    if xdg:
        return _expand_root_value(xdg, "XDG_DATA_HOME")
    return _resolve_home_fallback("XDG_DATA_HOME", home) / ".local" / "share"


# ---------------------------------------------------------------------------
# Reparse-point, safe regular-file open, positional reads, and traversal
# ---------------------------------------------------------------------------


def is_reparse_point(st: os.stat_result) -> bool:
    """Return whether `st` (from `lstat`) represents a symbolic link or Windows junction/reparse point."""
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    if reparse_tag:
        return reparse_tag in _LINK_REPARSE_TAGS
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _same_file_identity(st: os.stat_result, fst: os.stat_result, hinfo: Win32HandleInfo | None) -> bool:
    if st.st_ino and fst.st_ino:
        return st.st_dev == fst.st_dev and st.st_ino == fst.st_ino
    if hinfo is not None and hinfo.file_index and st.st_ino:
        return hinfo.file_index == st.st_ino
    return True


def open_regular_file(
    path: str | os.PathLike[str],
    *,
    follow_symlinks: bool = False,
    expected_stat: os.stat_result | None = None,
    win32_api: Win32FileApi | None = None,
) -> int:
    """Open a regular file read-only without blocking on FIFOs/devices or following links when disallowed."""
    api = active_win32_file_api(win32_api)
    st = os.stat(path) if follow_symlinks else os.lstat(path)
    if not follow_symlinks and is_reparse_point(st):
        raise OSError(errno.ELOOP, "symbolic link or reparse point", os.fspath(path))
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))

    if api is None:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
            | (0 if follow_symlinks else getattr(os, "O_NOFOLLOW", 0))
        )
        fd = os.open(path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
            if expected_stat is not None and not os.path.samestat(expected_stat, fst):
                raise OSError(errno.ELOOP, "file identity changed", os.fspath(path))
        except BaseException:
            os.close(fd)
            raise
        return fd

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
        hinfo = api.get_handle_info(fd)
        if hinfo.file_type != FILE_TYPE_DISK:
            raise OSError(errno.EINVAL, "not a regular disk file", os.fspath(path))
        if hinfo.file_attributes & FILE_ATTRIBUTE_DIRECTORY:
            raise OSError(errno.EISDIR, "is a directory", os.fspath(path))
        if not follow_symlinks and (hinfo.file_attributes & FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError(errno.ELOOP, "symbolic link or reparse point", os.fspath(path))
        if not follow_symlinks and not _same_file_identity(st, fst, hinfo):
            raise OSError(errno.ELOOP, "file identity changed on open", os.fspath(path))
        if expected_stat is not None and not _same_file_identity(expected_stat, fst, hinfo):
            raise OSError(errno.ELOOP, "file identity changed", os.fspath(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_regular_file(
    path: str | os.PathLike[str],
    *,
    limit: int | None = None,
    follow_symlinks: bool = True,
    win32_api: Win32FileApi | None = None,
) -> bytes:
    """Read a regular file (bounded by `limit` bytes when given), refusing non-regular files and links when requested."""
    fd = open_regular_file(path, follow_symlinks=follow_symlinks, win32_api=win32_api)
    with os.fdopen(fd, "rb") as handle:
        return handle.read() if limit is None else handle.read(limit)


_PREAD_LOCKS_GUARD = threading.Lock()
_PREAD_LOCKS: dict[int, threading.Lock] = {}


def release_pread_lock(fd: int) -> None:
    """Drop any fallback positional-read lock tracked for `fd` when closing it."""
    with _PREAD_LOCKS_GUARD:
        _PREAD_LOCKS.pop(fd, None)


def pread_fd(fd: int, size: int, offset: int, *, force_seek_fallback: bool = False) -> bytes:
    """Read up to `size` bytes from `fd` at `offset` without assuming `os.pread` exists."""
    if size <= 0:
        return b""
    if not force_seek_fallback and not is_windows() and hasattr(os, "pread"):
        return os.pread(fd, size, offset)
    with _PREAD_LOCKS_GUARD:
        lock = _PREAD_LOCKS.setdefault(fd, threading.Lock())
    with lock:
        os.lseek(fd, offset, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)


@contextmanager
def iter_dir_nofollow(parent: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None):
    """Iterate `os.DirEntry` items of `parent` without following symlinks or Windows junctions."""
    api = active_win32_file_api(win32_api)
    if api is None and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(fd) as entries:
                yield entries
        finally:
            os.close(fd)
        return
    st = os.lstat(parent)
    if is_reparse_point(st):
        raise OSError(errno.ELOOP, "symbolic link or reparse point", os.fspath(parent))
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, "not a directory", os.fspath(parent))
    with os.scandir(parent) as entries:
        yield entries


# ---------------------------------------------------------------------------
# Security descriptor & permission checks (POSIX mode/UID + Win32 SD/DACL)
# ---------------------------------------------------------------------------


def verify_private_file_fd(
    fd: int,
    path: str | os.PathLike[str],
    *,
    win32_api: Win32FileApi | None = None,
) -> None:
    """Verify an opened private file is regular, owned by the current user, and not writable by others."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise AgRouteError("it is not a regular file")
    api = active_win32_file_api(win32_api)
    if api is None:
        if info.st_uid != os.geteuid():
            raise AgRouteError("it belongs to another user")
        if info.st_mode & 0o022:
            raise AgRouteError("its group or other users can write it (run chmod 600 on it)")
        return
    sec = api.get_handle_security(fd)
    user_sid, owner_sid = api.get_current_user_sids()
    allowed_owners = {sid for sid in (user_sid, owner_sid) if sid}
    if not sec.owner_sid or sec.owner_sid not in allowed_owners:
        raise AgRouteError("it belongs to another user")
    if not sec.dacl_present or sec.dacl_is_null:
        raise AgRouteError("other users can write it (restrict its Windows permissions to your account)")
    allowed_writers = allowed_owners | {WIN32_SID_SYSTEM, WIN32_SID_ADMINISTRATORS}
    denied_by_sid: dict[str, int] = {}
    for ace_type, mask, sid in sec.aces:
        if ace_type == ACCESS_DENIED_ACE_TYPE:
            denied_by_sid[sid] = denied_by_sid.get(sid, 0) | mask
        elif ace_type == ACCESS_ALLOWED_ACE_TYPE:
            effective = mask & ~denied_by_sid.get(sid, 0)
            if (effective & WIN32_WRITE_ACCESS_MASK) and sid not in allowed_writers:
                raise AgRouteError("other users can write it (restrict its Windows permissions to your account)")


def harden_private_file(path: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None) -> None:
    """Apply an owner-only DACL to a newly created private file on Windows (POSIX already uses mode 0600)."""
    api = active_win32_file_api(win32_api)
    if api is None:
        return
    user_sid, _ = api.get_current_user_sids()
    if user_sid:
        api.set_path_owner_only_dacl(os.fspath(path), user_sid)


def can_read_file(path: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None) -> bool:
    """Return whether the current user can open `path` for reading."""
    api = active_win32_file_api(win32_api)
    if api is None:
        return os.access(path, os.R_OK)
    return api.check_path_access(os.fspath(path), GENERIC_READ, False)


def can_write_file(path: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None) -> bool:
    """Return whether the current user can open `path` for writing."""
    api = active_win32_file_api(win32_api)
    if api is None:
        return os.access(path, os.W_OK)
    try:
        st = os.stat(path)
    except OSError:
        return False
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_READONLY:
        return False
    return api.check_path_access(os.fspath(path), FILE_WRITE_DATA, False)


def can_read_dir(path: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None) -> bool:
    """Return whether the current user can list/read directory `path`."""
    api = active_win32_file_api(win32_api)
    if api is None:
        return os.access(path, os.R_OK)
    return api.check_path_access(os.fspath(path), FILE_LIST_DIRECTORY, True)


def can_traverse_dir(path: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None) -> bool:
    """Return whether the current user can enter/traverse directory `path`."""
    api = active_win32_file_api(win32_api)
    if api is None:
        return os.access(path, os.X_OK)
    return api.check_path_access(os.fspath(path), FILE_TRAVERSE, True)


def can_write_dir(path: str | os.PathLike[str], *, win32_api: Win32FileApi | None = None) -> bool:
    """Return whether the current user can create files in `path` (or its nearest existing ancestor)."""
    cur = Path(path)
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    api = active_win32_file_api(win32_api)
    if api is None:
        return os.access(cur, os.W_OK)
    if not cur.is_dir():
        return False
    return api.check_path_access(os.fspath(cur), FILE_ADD_FILE, True)
