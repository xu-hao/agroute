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

### 3. Memory of Asynchronous Pipe Calls (`run_overlapped`)

The server opens its pipe with `FILE_FLAG_OVERLAPPED`, so that waiting for a client can be stopped. Such a call is *asynchronous*: it can return `ERROR_IO_PENDING` (`997`) while the operation still runs. Windows then owns two pieces of memory of the Python process until the operation has ended:

- the `OVERLAPPED` structure (`32` bytes on x64), into which Windows writes the final status and the byte count;
- the data buffer of a read, into which Windows writes the data.

Python frees such memory as soon as no variable refers to it, and gives it to the next object of that size. A late write then changes an unrelated object, and the process dies later at a random place. A cancel does not prevent this: `CancelIoEx` only *asks* for the end. A pending `ConnectNamedPipe` has the status `STATUS_PENDING` (`0x103`); when another thread closes the pipe, Windows writes `STATUS_PIPE_BROKEN` (`0xC000014B`) into the structure shortly after that.

These rules keep the memory alive long enough:

| Object | Owner | Free or closed after |
|---|---|---|
| `OVERLAPPED`, its event, the data buffer | the call of `run_overlapped` | `GetOverlappedResult(..., bWait=TRUE)` returned, also after a time limit or a cancel |
| connected pipe handle | the thread of that connection | its last operation ended |
| listening pipe handle, stop event, security descriptor | `ExecSupervisor` | the accept thread and all connection threads ended |

- **One event for each operation.** Only Windows sets it. `shutdown` sets a separate stop event, and `WaitForMultipleObjects` waits for both.
- **Time limits.** Each read or write of a connection has `10 s`. Waiting for the next client has no limit; the stop event ends it.
- **Order in `shutdown`.** Set the stop event, wait up to `2 s` until no thread uses the handles, then close them. If a thread is still busy, for example with a slow `send`, the handles stay open, and the last thread closes them. If the process ends before that, Windows closes them.
- **End of a reply.** `DisconnectNamedPipe` drops bytes that the client has not read. The server therefore reads and ignores input until the client closes its end, which a read reports as `ERROR_BROKEN_PIPE` (`109`). One limit of `10 s` covers writing the answer and this wait, however often the client sends more. `FlushFileBuffers` would also wait, but without a limit.
- **End of a reply during `shutdown`.** The server does not wait for the client then. It closes its handle without a disconnect. Windows keeps an answer that was already written readable for the client, also after the server process has ended.
- **The name is never free while the server runs.** At most `8` instances exist. The next instance is made before a connection's thread starts. If that fails, the server tries again every `200 ms`, and the first connection that finishes gives its instance back instead of closing it. So one instance of this server always exists, and no other process can create the first one. After `shutdown` the name is free. If another account then takes it, the client's owner check fails, no request is sent, and `control_request` returns `None`, as for an ended worker.
- **When this does not apply.** The client opens the pipe without `FILE_FLAG_OVERLAPPED`. Its calls return only when they are complete, so `read_file` and `write_file` pass no `OVERLAPPED`. Never use those two on the server's handles.

### 4. Process Launch and Detached Resume
- Foreground and supervised workers launch via `process_launch.launch_process(..., kill_on_close=True)` so a Win32 Job Object tears down the process tree on abnormal supervisor exit.
- Resumed background `agr exec` spawns via `launch_process(..., kill_on_close=False, creationflags=0x00000008)` (`DETACHED_PROCESS`).

## Worked Scenarios

1. **Two live supervisors**: The second `ExecSupervisor.bind_socket()` pings the first over `\\.\pipe\agroute-...` (or hits `ERROR_ACCESS_DENIED = 5` on `FILE_FLAG_FIRST_PIPE_INSTANCE`) and raises `AgRouteError("exec: this route already has a live agr exec")`.
2. **Unverified endpoint**: A client connects to a pipe owned by another SID; `verify_pipe_owner` returns `False`, `CloseHandle` runs, and `0` bytes are written.
3. **Send during and after a turn**: During a turn, `control_request` delivers `{"op": "send", "message": ...}` over the Named Pipe; after the turn closes, `deliver()` requires a persisted session ID before spawning a detached `--resume` `agr exec` and waiting for `ping` readiness. The first failed session-record write immediately emits one warning with that error, preserving the v0.20.0 Linux/macOS timing and format even if a later attempt succeeds. Further attempts never repeat that warning during this exec. The failed write stays pending: later worker events retry it after successive waits of `1`, `5`, and `30` seconds, measured from the preceding failure, with at most four event-driven attempts including the first write. Changing the session ID does not reset this budget; a successful save does. End of output permits one final attempt regardless of those deadlines. There is no retry timer when no event arrives. The worker's exit code is unchanged; resume can remain unavailable if every save fails. The session recovery, retry-spacing, immediate-warning and persistent-store tests in `tests/test_win32_e2e_and_packaging.py` and `tests/test_win32_exec_channel.py` verify these bounds and the one-event EOF case.

4. **Stop while no client is connected**: `ConnectNamedPipe` is pending. `shutdown` sets the stop event, the accept thread calls `CancelIoEx`, and `GetOverlappedResult` returns `ERROR_OPERATION_ABORTED` (`995`). Only now are the structure freed and the handles closed. An earlier version closed the pipe first and did not wait: in six runs of `3000` start/stop cycles on `windows-latest`, each run freed `18` to `82` structures while the operation was pending, and Windows wrote into every one of them.
5. **Stop while a client is connected but silent**: its read is cancelled in the same way, and the connection ends without a reply.

6. **Client leaves before the server waits**: `ConnectNamedPipe` fails with `ERROR_NO_DATA` (`232`). The server calls `DisconnectNamedPipe` and waits for the next client on the same pipe instance, so the worker stays reachable. If the error lasts, it tries again every `200 ms`; the stop event ends that wait at once.

7. **Eight clients at once**: a ninth client gets `ERROR_PIPE_BUSY` (`231`) and waits for a free instance up to its own time limit. A silent client gives its instance back after `20 s` at the latest: `10 s` without a request, then `10 s` in which it neither reads the error nor closes.
8. **Request larger than `1 MiB`**: the server stops at `1,048,576` bytes or slightly more, answers `bad control request`, and ignores the rest while the client reads the answer.

## When Inactive and Honest Limits

- On Linux and macOS (`sys.platform != "win32"`), `active_win32_pipe_api()` returns `None` and the existing `select.select` + `AF_UNIX` paths run unchanged.
- A request that is still being worked on `2 s` after `shutdown` began gets no answer if the process ends. On Linux the connection threads also end with the process.
- The control client has no time limit for its reads and writes on Windows: `control_request(timeout=...)` limits only the wait for a free pipe instance.
- `Win32PipeApi` is injectable for Linux unit tests; real kernel Named Pipe behavior, ACL enforcement, and Job Object teardown are verified on `windows-latest` in CI.
