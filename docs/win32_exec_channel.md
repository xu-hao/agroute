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
- **Client verification**: Before writing any request bytes, `control_request` opens the pipe with `FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION` and calls `GetSecurityInfo(..., OWNER_SECURITY_INFORMATION, ...)` + `EqualSid` against `current_user_sid()`. If the endpoint is unreachable (`ERROR_FILE_NOT_FOUND = 2`) or unverified (`EqualSid` is `False`), the handle is closed immediately and no request is sent.

### 3. Memory of Asynchronous Pipe Calls (`run_overlapped`)

The server opens its pipe with `FILE_FLAG_OVERLAPPED`, so that waiting for a client can be stopped. Such a call is *asynchronous*: it can return `ERROR_IO_PENDING` (`997`) while the operation still runs. Windows then owns two pieces of memory of the Python process until the operation has ended:

- the `OVERLAPPED` structure (`32` bytes on x64), into which Windows writes the final status and the byte count;
- the data buffer of a read, into which Windows writes the data.

Python frees such memory as soon as no variable refers to it, and gives it to the next object of that size. A late write then changes an unrelated object, and the process dies later at a random place. A cancel does not prevent this: `CancelIoEx` only *asks* for the end. A pending `ConnectNamedPipe` has the status `STATUS_PENDING` (`0x103`); when another thread closes the pipe, Windows writes `STATUS_PIPE_BROKEN` (`0xC000014B`) into the structure shortly after that.

These rules keep the memory alive long enough:

| Object | Owner | Free or closed after |
|---|---|---|
| `OVERLAPPED`, its event, the data buffer | the call of `run_overlapped` (server and control client alike) | `GetOverlappedResult(..., bWait=TRUE)` returned, also after a time limit or a cancel |
| connected pipe handle of a server connection | the thread of that connection | its last operation ended |
| pipe handle of the control client | `control_request` | the exchange has ended, so every call has returned |
| listening pipe handle, stop event, security descriptor | `ExecSupervisor` | the accept thread and all connection threads ended |

- **One event for each operation.** Only Windows sets it. `shutdown` sets a separate stop event, and `WaitForMultipleObjects` waits for both.
- **Time limits.** A connection has `10 s` to read its whole request, however slowly it arrives, and then `10 s` for its answer (see *End of a reply*). Waiting for the next client has no limit; the stop event ends it. The control client has one limit for the whole exchange, which is set by its `timeout`.
- **Order in `shutdown`.** Set the stop event, wait up to `2 s` until no thread uses the handles, then close them. If a thread is still busy, for example with a slow `send`, the handles stay open, and the last thread closes them. If the process ends before that, Windows closes them.
- **End of a reply.** `DisconnectNamedPipe` drops bytes that the client has not read. The server therefore reads and ignores input until the client closes its end, which a read reports as `ERROR_BROKEN_PIPE` (`109`). One limit of `10 s` covers writing the answer and this wait, however often the client sends more. `FlushFileBuffers` would also wait, but without a limit.
- **End of a reply during `shutdown`.** The server does not wait for the client then. It closes its handle without a disconnect. Windows keeps an answer that was already written readable for the client, also after the server process has ended.
- **The name is never free while the server runs.** At most `8` instances exist. The next instance is made before a connection's thread starts. If that fails, the server tries again every `200 ms`, and the first connection that finishes gives its instance back instead of closing it. So one instance of this server always exists, and no other process can create the first one. After `shutdown` the name is free only when the last connection has ended; a connection that is still busy keeps the name taken until it ends. If another account then takes it, the client's owner check fails, no request is sent, and `control_request` returns `None`, as for an ended worker.
- **When this does not apply.** The synchronous `read_file` and `write_file` of `Win32PipeApi` pass no `OVERLAPPED`. They are used only by test clients, whose handles are synchronous. Never use them on the server's or the control client's handles.

### 4. Process Launch and Detached Resume
- Foreground and supervised workers launch via `process_launch.launch_process(..., kill_on_close=True)` so a Win32 Job Object tears down the process tree on abnormal supervisor exit.
- Resumed background `agr exec` spawns via `launch_process(..., kill_on_close=False, creationflags=0x00000008)` (`DETACHED_PROCESS`).

### 5. Control Client Results

`control_request(socket_path, request, timeout=...)` returns the same kinds of result on both platforms. The Windows column describes the Named Pipe path:

| Case | Linux (`AF_UNIX` socket) | Windows (Named Pipe) |
|---|---|---|
| no live `agr exec` at the endpoint | `None` | `None` (`ERROR_FILE_NOT_FOUND`, or the owner check fails) |
| time over while waiting for a free instance | `None`: the connect timeout is read as no live exec | `AgRouteError`: `agr exec did not answer: timed out`, because `ERROR_PIPE_BUSY` proves a live exec holds the name |
| time over while sending or waiting for the answer | `AgRouteError`: `agr exec did not answer: timed out` | the same message; one deadline covers the exchange after the open |
| the deadline passes while the answer is already in the pipe | the answer is read | the answer is read: a read with no time left still takes data that is already there |
| error while sending or receiving (for example a reset) | `AgRouteError`: `agr exec did not answer: <OS error>` | `AgRouteError`: `agr exec did not answer: win32 error <n>` |
| the pipe closes before any byte of the answer | `AgRouteError`: `agr exec returned an unreadable control response` | `AgRouteError`: `agr exec did not answer: the pipe closed before any reply` (differs, see *Honest Limits*) |
| an answer that is not valid JSON, or is cut off inside its JSON | `AgRouteError`: `unreadable control response` | the same |
| a complete JSON object at the end of the stream, without its newline | the object | the same object |
| an answer that is JSON but not an object | `None` | `None` |

## Worked Scenarios

1. **Two live supervisors**: The second `ExecSupervisor.bind_socket()` pings the first over `\\.\pipe\agroute-...` (or hits `ERROR_ACCESS_DENIED = 5` on `FILE_FLAG_FIRST_PIPE_INSTANCE`) and raises `AgRouteError("exec: this route already has a live agr exec")`.
2. **Unverified endpoint**: A client connects to a pipe owned by another SID; `verify_pipe_owner` returns `False`, `CloseHandle` runs, and `0` bytes are written.
3. **Send during and after a turn**: During a turn, `control_request` delivers `{"op": "send", "message": ...}` over the Named Pipe; after the turn closes, `deliver()` requires a persisted session ID before spawning a detached `--resume` `agr exec` and waiting for `ping` readiness. The first failed session-record write immediately emits one warning with that error, preserving the v0.20.0 Linux/macOS timing and format even if a later attempt succeeds. Further attempts never repeat that warning during this exec. The failed write stays pending: later worker events retry it after successive waits of `1`, `5`, and `30` seconds, measured from the preceding failure, with at most four event-driven attempts including the first write. Changing the session ID does not reset this budget; a successful save does. End of output permits one final attempt regardless of those deadlines. There is no retry timer when no event arrives. The worker's exit code is unchanged; resume can remain unavailable if every save fails. The session recovery, retry-spacing, immediate-warning and persistent-store tests in `tests/test_win32_e2e_and_packaging.py` and `tests/test_win32_exec_channel.py` verify these bounds and the one-event EOF case.

4. **Stop while no client is connected**: `ConnectNamedPipe` is pending. `shutdown` sets the stop event, the accept thread calls `CancelIoEx`, and `GetOverlappedResult` returns `ERROR_OPERATION_ABORTED` (`995`). Only now are the structure freed and the handles closed. An earlier version closed the pipe first and did not wait: in six runs of `3000` start/stop cycles on `windows-latest`, each run freed `18` to `82` structures while the operation was pending, and Windows wrote into every one of them.
5. **Stop while a client is connected but silent**: its read is cancelled in the same way, and the connection ends without a reply.

6. **Client leaves before the server waits**: `ConnectNamedPipe` fails with `ERROR_NO_DATA` (`232`). The server calls `DisconnectNamedPipe` and waits for the next client on the same pipe instance, so the worker stays reachable. If the error lasts, it tries again every `200 ms`; the stop event ends that wait at once.

7. **Eight clients at once**: a ninth client gets `ERROR_PIPE_BUSY` (`231`) and waits for a free instance up to its own time limit. A client gives its instance back after `20 s` at the latest: `10 s` for its whole request, however slowly it sends, then `10 s` in which it neither reads the answer nor closes. A client that sends one byte every `0.1 s` therefore cannot hold an instance for longer than the first `10 s`.
8. **Request larger than `1 MiB`**: the server stops at `1,048,576` bytes or slightly more, answers `bad control request`, and ignores the rest while the client reads the answer.
9. **Client accepted as `shutdown` starts**: the server has connected the client but does not serve it, and cleanup closes the pipe. The server never read the request, so the message was not delivered; the client only learns that no answer came, and it raises `agr exec did not answer`. It does not get `None`, which would mean that no worker serves the route, while the route may still be live: a caller would then start a second worker.
10. **Connection thread cannot start**: the accept loop releases the connection's pipe user and its pipe instance, so the client gets the same no-answer error and the next client is still served.
11. **Request without its final newline**: the server dispatches a request only when it ends with a newline. A client that writes complete JSON and stalls before the newline gets `bad control request` at the server's `10 s` limit, and the message is not sent to the worker. The client's own deadline may have passed first, and then it sees a timeout; in both cases nothing was delivered.
12. **Resumed exec that stays alive without an answer**: `send` writes the message to the new `agr exec` once and starts no second one. It keeps pinging until its readiness time (`wait_s`) is over. An error from an earlier ping is cleared by a later ping that gives no error. If the last ping raised an error (on Windows, where a busy or silent pipe may still come ready; on Linux the error is raised at once) and the child is still alive, the send exits with `send: the message was written to a newly started agr exec of route ..., which did not answer in time (last ping: <error>); delivery is not confirmed; look at agr show <route> before sending again`. If the last ping gave no error, whether it returned `None` or an answer, the result is `mode: resumed`, on every platform.

## When Inactive and Honest Limits

- On Linux and macOS (`sys.platform != "win32"`), `active_win32_pipe_api()` returns `None` and the existing `select.select` + `AF_UNIX` paths run unchanged.
- A request that is still being worked on `2 s` after `shutdown` began gets no answer if the process ends. On Linux the connection threads also end with the process.
- On Windows, `control_request(timeout=...)` covers the wait for a free pipe instance and then the whole exchange with one deadline. On Linux the same timeout is set on the socket, so it applies to each socket call (the connect, the send, and each receive). A slow reply on Linux can therefore last longer than `timeout`. Linux is unchanged here.
- On Windows, a pipe that closes before any byte of the answer raises `agr exec did not answer`. The Linux path raises `agr exec returned an unreadable control response` for the same empty close, because its code treats an empty read as a bad answer. The Windows path does not share that code, and the Linux path is left unchanged.
- On Linux, a connect timeout is read as no live exec and gives `None`, so a busy Linux socket can look like an ended worker. On Windows a busy name is a live exec, and the same case raises. The Linux path is left unchanged.
- On Linux, a request that ends with its stream and is complete JSON without its newline is still dispatched. The Windows server refuses it (scenario 11). The Linux path is left unchanged.
- The Windows client reads at most `1 MiB` of answer; a longer answer raises `unreadable control response`, while the Linux client has no cap. The answers are small, so this is not reachable today.
- Writing the message to a newly started exec's standard input (`send` on a finished route) has no time limit. That child is agr's own process, which reads its input at start, and this code is the same as in `0.20.0`.
- `Win32PipeApi` is injectable for Linux unit tests; real kernel Named Pipe behavior, ACL enforcement, and Job Object teardown are verified on `windows-latest` in CI.
