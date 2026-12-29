# Cross-platform file locks

The objective is to serialize concurrent `agr` writers and usage probes on
Linux, macOS, and native Windows using only the Python standard library while
keeping waiting processes able to read the bounded result record stored in a
usage-probe lock file.

The design trades uniform whole-file semantics for a fixed high-offset sentinel
byte on Windows. On POSIX, `flock(2)` locks are **advisory** (the kernel checks
them only when another process calls `flock`, never during `read` or `write`),
so waiters can read bytes `0` through `65,535` of a probe lock file while
another process holds an exclusive lock. On Windows, `LockFileEx` locks are
**mandatory** byte-range locks: any `ReadFile` or `WriteFile` from another
handle that overlaps an exclusively locked byte fails with
`ERROR_LOCK_VIOLATION` (Win32 error `33`). Locking a single sentinel byte above
the record range keeps payload reads and lock-holder truncations unblocked
without inflating the file's logical size.

The protocol assumes that

1. every `agr` caller on Windows acquires and releases locks through the same
   sentinel range (`src/agroute/proc_locks.py`),
2. lock-file payloads never exceed the `65,536`-byte record bound,
3. every lock handle is opened with at least read or write access
   (`GENERIC_READ` or `GENERIC_WRITE`, never append-only), and
4. lock handles are created non-inheritable (Python's default under PEP 446) so
   child processes do not silently retain a parent's lock.

## Why a sentinel byte at 1 GiB

A **byte-range lock** on Windows guards a half-open interval
`[offset, offset + length)` specified in 64-bit unsigned arithmetic across two
32-bit `DWORD` pairs: `(Offset, OffsetHigh)` in an `OVERLAPPED` structure and
`(nNumberOfBytesToLockLow, nNumberOfBytesToLockHigh)` as function parameters.
Microsoft's `LockFileEx` contract permits locking beyond the current end of
file without extending the file's size on disk.

Every `agr` lock on Windows uses the same 1-byte sentinel range:

| Quantity | Hexadecimal | Decimal | Meaning |
| --- | --- | --- | --- |
| `WIN32_LOCK_OFFSET` | `0x40000000` | `1,073,741,824` | First locked byte (`1 GiB`, $2^{30}$) |
| `WIN32_LOCK_LENGTH` | `0x00000001` | `1` | One locked byte: `[1,073,741,824, 1,073,741,825)` |
| Usage record bound | `0x00010000` | `65,536` | Payload region `[0, 65,536)` (`64 KiB`) |
| Gap below sentinel | `0x3FFF0000` | `1,073,676,288` | Unblocked room between record ceiling and lock byte |
| Signed 32-bit limit | `0x7FFFFFFF` | `2,147,483,647` | Maximum signed 32-bit offset ($2^{31} - 1$) |

Locking byte `0` (as `msvcrt.locking` or a naive `[0, 1)` range does) breaks
usage-probe sharing on Windows: as soon as Process A holds an exclusive lock on
byte `0`, Process B's `os.read(fd, 65536)` overlaps byte `0`, fails with
`ERROR_LOCK_VIOLATION` (`33`), and returns `{}` instead of the holder's result
record. Placing the sentinel right at `65,536` avoids reads of valid records,
but a corrupted `100,000`-byte file (such as deeply nested JSON rejected by the
parser) would span `[0, 100,000)`, placing byte `65,536` inside the file so a
holder's `os.ftruncate(fd, 0)` crosses the locked offset.

At `1,073,741,824` bytes:

- `[0, 65,536)` and `[1,073,741,824, 1,073,741,825)` are completely disjoint,
  with `1,073,676,288` bytes of margin. Even a `100,000`-byte damaged file sits
  `1,073,641,824` bytes below the lock.
- The range ends at `1,073,741,825`, which is `1,073,741,822` bytes below the
  signed 32-bit ceiling `2,147,483,647`, keeping `OffsetHigh = 0` and avoiding
  32-bit sign transitions on NTFS, ReFS, FAT32, and SMB bridges.
- A 0-byte state lock file (`usage.lock`, `project.lock`, `pre_plan.lock`)
  stays `0` bytes long while locked; a probe lock file carrying a `120`-byte
  JSON record stays `120` bytes long.

The acquisition API still validates and splits arbitrary 64-bit unsigned
ranges. For example, `offset = 0x100000002` (`4,294,967,298`) and
`length = 0x200000003` (`8,589,934,595`) split into `Offset = 2`,
`OffsetHigh = 1`, `nNumberOfBytesToLockLow = 3`, and
`nNumberOfBytesToLockHigh = 2`. Ranges with negative offsets, zero or negative
lengths, or `offset + length > 2^64` raise `ValueError` before any Win32 call.

## Win32 ABI, flags, and error classification

The Win32 backend loads `kernel32.dll` lazily through
`ctypes.WinDLL("kernel32", use_last_error=True)` so `ctypes.get_last_error()`
captures the thread-local error code atomically before Python runs anything
else. File descriptors map to Win32 `HANDLE` values via
`msvcrt.get_osfhandle(fd)`. The `_Overlapped` structure uses pointer-width
`c_size_t` for `Internal` and `InternalHigh`, fixed 32-bit `c_uint32` for
`Offset` and `OffsetHigh`, and `c_void_p` for `hEvent` (always `NULL`), giving
exact ABI sizes of `20` bytes on x86 (`4 + 4 + 4 + 4 + 4`) and `32` bytes on
x64 (`8 + 8 + 4 + 4 + 8`).

Every acquisition sets `LOCKFILE_FAIL_IMMEDIATELY` (`0x00000001`) and
`dwReserved = 0` so contention returns immediately and remains interruptible by
timeouts and `Ctrl-C`:

- **Shared non-blocking lock** (`shared=True`): `dwFlags = 0x1` (`1`). Multiple
  independent handles and processes may hold shared locks concurrently while
  blocking any exclusive lock.
- **Exclusive non-blocking lock** (`shared=False`): `dwFlags = 0x1 | 0x2 = 0x3`
  (`3`, combining `LOCKFILE_FAIL_IMMEDIATELY` and `LOCKFILE_EXCLUSIVE_LOCK`).
  Blocks both shared and exclusive requests from every other handle or process.

Python's default Windows error mapper turns `ERROR_LOCK_VIOLATION` (`33`) into
`PermissionError` (`errno.EACCES`), which would make ordinary contention look
like an access failure. Conversely, retrying an access or hardware error as
contention would stall a command for the full `120`-second or `600`-second lock
timeout. The translation table therefore separates contention from every other
failure:

| Win32 error code | Name | Python exception | `errno` | Caller action |
| --- | --- | --- | --- | --- |
| `33` (`0x21`) | `ERROR_LOCK_VIOLATION` | `BlockingIOError` | `EAGAIN` | Ordinary contention: retry with backoff or poll record |
| `5`, `32`, `19` | `ERROR_ACCESS_DENIED`, `ERROR_SHARING_VIOLATION`, `ERROR_WRITE_PROTECT` | `PermissionError` | `EACCES` | Fail immediately in `files.locked`; drop lock in `usage.py` |
| `6` | `ERROR_INVALID_HANDLE` | `OSError` | `EBADF` | Fail immediately; never retry |
| `1`, `87` | `ERROR_INVALID_FUNCTION`, `ERROR_INVALID_PARAMETER` | `OSError` | `EINVAL` | Fail immediately; never retry |
| `8`, `14` | `ERROR_NOT_ENOUGH_MEMORY`, `ERROR_OUTOFMEMORY` | `OSError` | `ENOMEM` | Fail immediately; never retry |
| `36`, `1450` | `ERROR_SHARING_BUFFER_EXCEEDED`, `ERROR_NO_SYSTEM_RESOURCES` | `OSError` | `ENOLCK` | Fail immediately; never retry |
| `1117`, `23`, `31`, `59`, `64`, other | `ERROR_IO_DEVICE` and other I/O errors | `OSError` | `EIO` | Fail immediately in `files.locked`; drop lock in `usage.py` |
| `158` (`0x9E`) on `UnlockFileEx` | `ERROR_NOT_LOCKED` | none (no-op) | — | Matches POSIX `flock(LOCK_UN)` idempotency |

An invalid OS handle returned by `get_osfhandle` (`0`, `-1`, or all-ones
`2^32 - 1` / `2^64 - 1`) raises `OSError(EBADF)` without invoking `LockFileEx`
or `UnlockFileEx`. On POSIX, `lock_file` and `unlock_file` dispatch directly to
`fcntl.flock(fd, LOCK_SH | LOCK_NB)`, `fcntl.flock(fd, LOCK_EX | LOCK_NB)`, and
`fcntl.flock(fd, LOCK_UN)`, preserving Linux and macOS behavior unchanged.

## Worked scenarios

### 1. Contended usage probe with concurrent record observation

Suppose Process A and Process B both refresh `claude` for the same project and
login, opening `usage_probe_claude_<key>.lock`:

1. Process A opens the regular file (`O_RDWR | O_BINARY` on Windows), reads
   initial record ID `None` from bytes `[0, 65,536)`, and calls `lock_file`
   with `shared=False`. `LockFileEx` locks `[1,073,741,824, 1,073,741,825)`
   exclusively.
2. Process A writes a non-final record `{"id": "a1...", "failure": null, "final": false}`
   at bytes `[0, 48)` while keeping the lock held.
3. Process B opens the same file, reads bytes `[0, 65,536)`, and gets
   `"a1..."` without error because `[0, 65,536)` does not overlap byte
   `1,073,741,824`.
4. Process B calls `lock_file(handle, shared=False)`. `LockFileEx` fails with
   `ERROR_LOCK_VIOLATION` (`33`), translated to `BlockingIOError`. Process B
   marks `busy = True`, holds no locks, and polls every `50 ms` (`0.05 s`).
   After `2.0 s` (`PROBE_WAIT_NOTICE_SECONDS`), an interactive command prints
   one notice to stderr; hooks (`AGROUTE_IN_PRE_PLAN=1`) and `agr tui` stay
   silent.
5. After two failed attempts, Process A overwrites bytes `[0, N)` (truncating
   to `0` then writing a payload strictly bounded to `<= 65,536` bytes) with
   `final: true`, the error text, and `{"failed_at": "...", "failures": 2}`
   while still holding the sentinel lock.
6. On its next `50 ms` poll, Process B reads the updated record from
   `[0, 65,536)`, sees the new ID with `final: true`, reuses the failure
   immediately without waiting for Process A to unlock, and records the
   automatic backoff wait (`60 × 2^(2 - 1) = 120` seconds). If Process A
   instead crashes or is terminated (`TerminateProcess` / `SIGKILL`), the OS
   closes Process A's handle, releasing byte `1,073,741,824` so Process B
   acquires the lock on its next poll.

### 2. State-lock retry, exception release, and timeout

`files.locked(handle, path, seconds=...)` polls `lock_file(handle, shared=False)`
with exponential backoff starting at `2 ms` (`0.002 s`), doubling through
`4 ms`, `8 ms`, `16 ms`, and `32 ms` up to a `50 ms` (`0.05 s`) cap until the
deadline (`120 s` by default, `600 s` for `pre_plan.lock`, or whatever
`waiting_at_most` leaves — `4 s` total inside hooks).

- If the holder releases or exits before the deadline, the next attempt
  acquires the lock and enters the `with` body.
- If the `with` body raises an exception, the `finally` block clears the
  in-process identity entry and calls `unlock_file(handle)` (`UnlockFileEx` on
  Windows, `flock(LOCK_UN)` on POSIX), so the lock never leaks on failure.
- If contention lasts past the deadline, `files.locked` raises `AgRouteError`
  naming the lock path (`another process holds <path>; try again when it has
  ended`).
- If `LockFileEx` instead returns `ERROR_ACCESS_DENIED` (`5`) or
  `ERROR_IO_DEVICE` (`1117`), the exception is `PermissionError` or
  `OSError(EIO)` — not `BlockingIOError` — so `files.locked` fails on the very
  first attempt without sleeping.

### 3. Read-only project metadata and same-file aliases

When a repository's shared Git directory (`<git-common-dir>`) becomes read-only
after `agroute-project.json` and `agroute-project.lock` already exist, a user
can still write to an explicit writable `--state-dir`. Both POSIX `flock(2)`
and Win32 `LockFileEx` allow an exclusive lock on a handle opened read-only
(`"rb"`, which requests `GENERIC_READ` on Windows). `state.identity_locked`
opens the existing `agroute-project.lock` with `"rb"` whenever the metadata
directory is reported unwritable or when opening `"a+b"` raises
`PermissionError` on an established project identity (which matters on Windows,
where `os.access(dir, os.W_OK)` ignores directory ACLs and read-only file
attributes on existing lock files). If `agroute-project.lock` does not yet
exist in the read-only metadata directory, it falls back to
`<state_root>/project.lock`.

If two lock files in the same command resolve to the same underlying file (for
example, `usage.lock` hardlinked to `project.lock`), acquiring the second lock
on a second handle in the same thread would deadlock against itself on both
POSIX `flock` and Win32 `LockFileEx`. `files.locked` records each locked file's
identity per thread using `(st_dev, st_ino)` whenever `st_ino != 0` (true on
POSIX and on Windows NTFS/ReFS, where `os.fstat` reads `dwVolumeSerialNumber`
and the 64-bit NTFS file index) and falls back to the case-normalized realpath
when `st_ino == 0`. A same-thread alias therefore fails immediately with
`AgRouteError` instead of waiting `120` seconds.

## When the mechanism must stay inactive

The lock acquisition layer must not block, follow links, or interfere in the
following cases:

- **Linux read-only lock observation.** Native Codex and Antigravity trackers
  inspect external provider locks read-only through `/proc/locks` and
  `/proc/<pid>/fdinfo/<fd>` (`read_proc_locks` and `lock_held` in
  `proc_locks.py`). That observer stays strictly separate from `lock_file` and
  `unlock_file`; it never acquires a provider lock or calls `LockFileEx`.
- **Symlinks, dangling symlinks, directories, and FIFOs on probe locks.**
  `_open_usage_probe_lock` refuses to follow links or open non-regular files.
  On POSIX it uses `O_NOFOLLOW | O_NONBLOCK` plus `fstat` `S_ISREG`. On Windows
  (where `O_NOFOLLOW` is absent), `_open_usage_probe_lock_no_nofollow` inspects
  `os.lstat` first, uses `O_CREAT | O_EXCL` to create missing files atomically,
  and verifies `fstat` `S_ISREG` and `(st_dev, st_ino)` equality after opening
  existing files (retrying up to `4` times on create/unlink races).
  `read_usage_probe_record` performs the same `lstat` + `fstat` verification.
  A rejected path yields `None` / `{}` without touching or creating any link
  target.
- **Read-only probe lock files or disabled shared spool.** When
  `AGROUTE_DISABLE_SPOOL` is set, when `AGROUTE_STATE_DIR` is used without
  `AGROUTE_SPOOL_DIR`, or when the probe lock file is read-only (`0444`),
  `_acquire_usage_probe_locks` creates no lock and lets each command probe
  unlocked.
- **Access and I/O failures during probe lock acquisition.** In
  `usage._acquire_usage_probe_locks`, any non-`BlockingIOError` `OSError`
  (such as `ERROR_ACCESS_DENIED` or `ERROR_IO_DEVICE`) removes that agent from
  the locked set and closes its handle immediately instead of waiting out the
  probe timeout.
- **Shared-cache readers outside the lock.** `read_usage_probe_record` reads
  the probe lock file without creating it and without acquiring a lock, so
  read-only commands (`agr usage show`, `agr list`) never write or contend.

## Limits

- **Mandatory vs. advisory mismatch for external tools.** On Windows, another
  tool that reads bytes `[0, 65,536)` succeeds while `agr` holds the sentinel
  lock at `1 GiB`, but a tool that locks byte `0` with `msvcrt.locking` or
  another offset does not contend with `agr`'s sentinel byte, and a tool that
  attempts an uncoordinated read at byte `1,073,741,824` would see
  `ERROR_LOCK_VIOLATION`.
- **Same-handle re-locking.** POSIX `flock(2)` treats a second `LOCK_EX` on the
  same open file description as an in-place no-op or mode conversion. Win32
  `LockFileEx` fails with `ERROR_LOCK_VIOLATION` if the same handle requests an
  exclusive lock over a range it already locked, and requires matching
  `UnlockFileEx` calls for repeated shared locks on the same handle. Callers
  must pair each `lock_file` with `unlock_file` on the same handle and must not
  re-lock an already-locked handle.
- **Handle inheritance and abrupt termination.** If external code explicitly
  makes a lock handle inheritable or duplicates it into another process with
  `DuplicateHandle`, Windows holds the lock until every duplicated handle
  closes. After `TerminateProcess`, the Windows kernel releases byte-range
  locks asynchronously during process teardown; callers relying on retry loops
  (`files.locked`, `_acquire_usage_probe_locks`) absorb that brief window.
- **Non-NTFS filesystems and zero inodes.** On filesystems where `os.fstat`
  reports `st_ino == 0` (such as FAT32 or certain SMB mounts), hardlink aliases
  with distinct paths cannot be detected by inode; only symlink/path aliases
  that resolve to the same realpath are caught before contention. Some network
  filesystems also emulate byte-range locks weakly or reject them with
  `ERROR_INVALID_FUNCTION` / `ERROR_IO_DEVICE`.
- **Windows-only seams not covered here.** Read-only `/proc/locks` observation
  for external Codex and Antigravity writers remains Linux-only; native Windows
  process liveness, user-data roots/ACLs, CLI spawning, and native-agent state
  tracking are separate seams tracked under the Windows support roadmap.

Run `python -m pytest tests/test_proc_locks.py` through the
[contributor checks](contributing.md) to verify the native backend and the
injected Win32 `ctypes` seam. The
[storage reference](reference.md#worktree-state-contract) summarizes the
caller-visible lock contracts.
