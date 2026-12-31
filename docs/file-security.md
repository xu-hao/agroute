# Windows user-data roots and file security boundary

The objective is to resolve per-user configuration, approvals, and local spool
roots idiomatically on native Windows while preserving the POSIX security
invariants of `trust.py`, `files.py`, `state.py`, `source_reads.py`, and
`token_ledger.py` using only the Python standard library (`ctypes` against
`kernel32.dll` and `advapi32.dll`).

## Roaming configuration versus local data

Windows distinguishes roaming user configuration from machine-local application
data. `agroute.file_boundary` maps each root as follows:

| Purpose | POSIX | Windows (`sys.platform == "win32"`) | Windows fallback when env var is unset or empty |
| --- | --- | --- | --- |
| User configuration (`config.toml`) | `${XDG_CONFIG_HOME:-~/.config}/agroute/config.toml` | `%APPDATA%\agroute\config.toml` | `<home>\AppData\Roaming\agroute\config.toml` |
| Project & store approvals (`approvals.json`) | `${XDG_CONFIG_HOME:-~/.config}/agroute/approvals.json` | `%APPDATA%\agroute\approvals.json` | `<home>\AppData\Roaming\agroute\approvals.json` |
| Shared spool & machine-local caches | `${XDG_DATA_HOME:-~/.local/share}/agroute` | `%LOCALAPPDATA%\agroute` | `<home>\AppData\Local\agroute` |

Explicit overrides (`AGROUTE_USER_CONFIG`, `AGROUTE_SPOOL_DIR`, `AGROUTE_STATE_DIR`,
`--state-dir`, and `AGROUTE_DISABLE_SPOOL`) keep the exact same precedence on all
platforms. Project default state remains local to the repository (`<git-common-dir>\agroute`
shared across linked worktrees, or `<project>\.agroute` outside Git). When both
the Windows environment variable and `Path.home()` are unavailable, root
resolution raises `AgRouteError` naming the missing variable instead of silently
falling back to the current working directory.

## Path comparisons on Windows

Windows paths can differ in drive-letter case, path separators (`/` vs `\`), or
extended-length prefixes (`\\?\C:\...`, `\\?\UNC\server\share\...`). `file_boundary`
normalizes standard extended prefixes (while preserving device paths such as
`\\?\Volume{...}`), compares paths case-insensitively on Windows, and evaluates
containment (`path_is_relative_to`) on normalized `PureWindowsPath` values. This
prevents drive-case or `\\?\` prefix differences from bypassing the guard that
forbids storing `approvals.json` inside the project it approves, or from
breaking linked-worktree identity matching.

## Windows security descriptors for private files

On POSIX, `approvals.json` is written with mode `0600` and validated on open by
checking `S_ISREG`, `st_uid == os.geteuid()`, and `(st_mode & 0o022) == 0`.
POSIX permission bits are not meaningful for NTFS ACLs, so on Windows
`verify_private_file_fd` inspects the **opened handle** through `GetSecurityInfo`
(`OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION`):

1. **Owner check.** The file owner SID must match either `TokenUser` or
   `TokenOwner` of the current process token (`OpenProcessToken` +
   `GetTokenInformation`). Accepting `TokenOwner` accommodates elevated
   sessions where newly created files are owned by `BUILTIN\Administrators`
   (`S-1-5-32-544`), while rejecting files owned by any other account.
2. **DACL check.** A missing or `NULL` DACL (which grants full access to
   Everyone) is rejected. Otherwise, ACEs are walked in order tracking
   preceding `ACCESS_DENIED_ACE` masks per SID. Any `ACCESS_ALLOWED_ACE` whose
   effective mask grants any write-equivalent right (`FILE_WRITE_DATA`,
   `FILE_APPEND_DATA`, `FILE_WRITE_EA`, `FILE_WRITE_ATTRIBUTES`, `DELETE`,
   `WRITE_DAC`, `WRITE_OWNER`, `GENERIC_WRITE`, or `GENERIC_ALL`) to a trustee
   outside `{TokenUser, TokenOwner, NT AUTHORITY\SYSTEM, BUILTIN\Administrators}`
   is rejected.
3. **Hardening on write.** `atomic_write(..., private=True)` applies a protected
   owner-only DACL (`D:P(A;;FA;;;<user_sid>)(A;;FA;;;SY)(A;;FA;;;BA)`) via
   `SetNamedSecurityInfoW` before moving the temporary file into place with
   `os.replace`, mirroring POSIX `0600` even when `APPDATA` points into a shared
   temporary directory.

## Opened-file validation, reparse points, and access probes

- **Symlinks and NTFS junctions.** `is_reparse_point` inspects `S_ISLNK` as well
  as `st_reparse_tag` (`IO_REPARSE_TAG_SYMLINK`, `IO_REPARSE_TAG_MOUNT_POINT`)
  and `FILE_ATTRIBUTE_REPARSE_POINT`. `open_regular_file(..., follow_symlinks=False)`
  rejects symlinks and junctions before open, then validates the opened handle
  with `GetFileType` (requiring `FILE_TYPE_DISK`, rejecting pipes and character
  devices), `GetFileInformationByHandle` (rejecting directories and reparse
  attributes), and identity equality (`st_dev`/`st_ino` or file index) to catch
  path swaps between `lstat` and `open`.
- **Real ACL access probes.** Python's `os.access` on Windows ignores NTFS ACLs
  and checks only the legacy DOS read-only bit. `can_read_file`,
  `can_write_file`, `can_read_dir`, `can_traverse_dir`, and `can_write_dir`
  probe the kernel directly via `CreateFileW` with full sharing
  (`FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE`) and the exact
  required access right (`GENERIC_READ`, `FILE_WRITE_DATA`, `FILE_LIST_DIRECTORY`,
  `FILE_TRAVERSE`, or `FILE_ADD_FILE`, with `FILE_FLAG_BACKUP_SEMANTICS` for
  directories) without creating temporary files or conflicting with open SQLite
  handles.
- **Positional reads and directory traversal.** `pread_fd` uses `os.pread` on
  POSIX and a per-descriptor lock with `os.lseek` + `os.read` on Windows so
  SQLite main-file and sidecar (`-wal`, `-shm`, `-journal`) stamps and copies
  work without `os.pread` or `O_NONBLOCK`. On Windows, `_db_fd` closes direct
  read descriptors immediately rather than caching them across `connect_db`,
  because closing a Win32 handle does not release another handle's byte-range
  locks and closing promptly avoids blocking SQLite from unlinking `-wal`/`-shm`
  on connection close. `iter_dir_nofollow` replaces `O_DIRECTORY | O_NOFOLLOW`
  + `os.scandir(fd)` on Windows with `lstat` + reparse-point refusal +
  `os.scandir(path)`, reusable by `token_ledger.py` and downstream native
  readers.

## Honest limits

- `SetNamedSecurityInfoW` is skipped on filesystems that do not support NTFS
  ACLs (such as FAT32, which returns `ERROR_INVALID_FUNCTION` or
  `ERROR_NOT_SUPPORTED`).
- On Windows, state-file replacement and removal retry both `ERROR_ACCESS_DENIED`
  (`5`) and `ERROR_SHARING_VIOLATION` (`32`): a reader opened without
  `FILE_SHARE_DELETE` can cause either refusal. The eight waits total `985 ms`
  (`5 + 10 + 20 + 50 + 100 + 200 + 300 + 300`). During an outermost `locked`
  hold, every replacement and removal shares `985 ms` of retry-sleep allowance;
  nested locks inherit the same remaining balance. Each retry subtracts its own
  sleep. Ordinary work and time spent acquiring a nested lock do not consume it,
  so a slow identity capture or hook does not disable subsequent reader retries.
  Outside a lock, each mutation has its own allowance. An explicit
  `waiting_at_most` deadline can further limit a retry. Once the sleep allowance
  is spent, an operation still gets one immediate attempt. This bounds requested
  retry sleeps, not filesystem-call or scheduling latency or other work inside
  the lock.
  A lasting refusal raises the original error. Temporary-file cleanup gets one
  immediate attempt, with no further wait, and cannot hide a primary write error
  if cleanup also fails; an abandoned temporary file can remain.
  Other errors and POSIX mutations are not retried. Real reader-handle tests in
  `tests/test_win32_roots_and_trust.py` verify both a `200 ms` reader and a
  reader that stays open through exhaustion; injected failures verify the wait
  shared budget and preservation of the original error, including failed cleanup.
  A concurrent waiter with a `4 s` lock budget verifies that six mutations do not
  each consume a separate retry budget. Other regressions verify a brief refusal
  after `1.2 s` of ordinary work or nested-lock waiting, and `agr exec` publication
  after `1.5 s` spent capturing the worker identity.
- On filesystems where `st_ino` and `nFileIndex` are both zero (such as FAT32),
  post-open identity verification still enforces `FILE_TYPE_DISK`, non-directory,
  and non-reparse attributes, but cannot distinguish two distinct files swapped
  at the same path within the same open window.
