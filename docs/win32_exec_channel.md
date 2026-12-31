# Win32 `agr exec` Workers and Control Channel

## Objective and Tradeoffs

On POSIX, `agr exec` supervises a routed worker over stdin/stdout pipes, checks stdin prompt readiness with `select.select`, and serves a private `AF_UNIX` stream socket (`0o700` directory, `0o600` socket) for `agr send` and `agr interrupt`. On native Windows:

- `select.select` only supports sockets; calling it on a pipe or file descriptor raises `OSError`.
- `AF_UNIX` sockets are not uniformly available across all Windows Python builds and lack POSIX `0o700`/`0o600` mode enforcement.
- Detached background workers (such as `agr send` resuming a finished route) ignore `start_new_session=True` on Windows.

To preserve identical CLI contracts (`agr exec`, `agr send`, `agr interrupt`, `--resume`) without third-party dependencies, `agroute` uses stdlib `ctypes` against `kernel32.dll` and `advapi32.dll` with explicit 64-bit-safe `argtypes`/`restype` and bounded handle cleanup.

## Design and Precise Terms

### 1. Stdin Prompt Readiness (`read_stdin_prompt`)
- **Pipe (`FILE_TYPE_PIPE = 0x0003`)**: Polls `PeekNamedPipe` in `10 ms` intervals up to `wait_s` (default `3.0 s`, i.e., up to `300` polls). Returns `None` on `ERROR_BROKEN_PIPE` (`109`) or timeout.
- **Disk file (`FILE_TYPE_DISK = 0x0001`)**: Immediately ready; reads `65536`-byte chunks.
- **Other handle types**: Returns `None` without blocking.

### 2. Private Local Control Endpoint (`\\.\pipe\agroute-<hash>-<route_id>`)
- **Endpoint naming**: `digest = sha256(os.fsencode(Path(state_root).resolve()))[:16]`, forming `\\.\pipe\agroute-<digest>-<route_id>`.
- **Server binding**: `CreateNamedPipeW` with `PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE` (`0x40080003`), `PIPE_REJECT_REMOTE_CLIENTS` (`0x00000008`), and an SDDL security descriptor `O:<sid>D:P(A;;GA;;;<sid>)` granting `GENERIC_ALL` exclusively to the current user SID.
- **Client verification**: Before writing any request bytes, `control_request` opens the pipe with `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION` and calls `GetSecurityInfo(..., OWNER_SECURITY_INFORMATION, ...)` + `EqualSid` against `current_user_sid()`. If the endpoint is unreachable (`ERROR_FILE_NOT_FOUND = 2`) or unverified (`EqualSid` is `False`), the handle is closed immediately and no request is sent.

### 3. Process Launch and Detached Resume
- Foreground and supervised workers launch via `process_launch.launch_process(..., kill_on_close=True)` so a Win32 Job Object tears down the process tree on abnormal supervisor exit.
- Resumed background `agr exec` spawns via `launch_process(..., kill_on_close=False, creationflags=0x00000008)` (`DETACHED_PROCESS`).

## Worked Scenarios

1. **Two live supervisors**: The second `ExecSupervisor.bind_socket()` pings the first over `\\.\pipe\agroute-...` (or hits `ERROR_ACCESS_DENIED = 5` on `FILE_FLAG_FIRST_PIPE_INSTANCE`) and raises `AgRouteError("exec: this route already has a live agr exec")`.
2. **Unverified endpoint**: A client connects to a pipe owned by another SID; `verify_pipe_owner` returns `False`, `CloseHandle` runs, and `0` bytes are written.
3. **Send during and after a turn**: During a turn, `control_request` delivers `{"op": "send", "message": ...}` over the Named Pipe; after the turn closes, `deliver()` requires a persisted session ID before spawning a detached `--resume` `agr exec` and waiting for `ping` readiness. The first failed session-record write immediately emits one warning with that error, preserving the v0.20.0 Linux/macOS timing and format even if a later attempt succeeds. Further attempts never repeat that warning during this exec. The failed write stays pending: later worker events retry it after successive waits of `1`, `5`, and `30` seconds, measured from the preceding failure, with at most four event-driven attempts including the first write. Changing the session ID does not reset this budget; a successful save does. End of output permits one final attempt regardless of those deadlines. There is no retry timer when no event arrives. The worker's exit code is unchanged; resume can remain unavailable if every save fails. The session recovery, retry-spacing, immediate-warning and persistent-store tests in `tests/test_win32_e2e_and_packaging.py` and `tests/test_win32_exec_channel.py` verify these bounds and the one-event EOF case.

## When Inactive and Honest Limits

- On Linux and macOS (`sys.platform != "win32"`), `active_win32_pipe_api()` returns `None` and the existing `select.select` + `AF_UNIX` paths run unchanged.
- `Win32PipeApi` is injectable for Linux unit tests; real kernel Named Pipe behavior, ACL enforcement, and Job Object teardown are verified on `windows-latest` in CI.
