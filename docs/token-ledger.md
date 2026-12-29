# Local token ledger

The objective is to minimize the number of missing or double-counted tokens in
each ten-minute slice of local work. A slice begins at a multiple of ten minutes
UTC. The ledger keeps separate counts by agent, login, model, speed and service
tier so a price correction can change a later calculation. It spends disk space
on a small record per response to make replay safe. It trades freshness for
bounded background work and does no counting during routing. Explicit percentage
updates can wait for a sweep of the selected agent to verify {ref}`credit coverage <credit-coverage>`.

The method assumes that

1. each transcript grows by appending complete JSON lines,
2. replay preserves Claude message identifiers and Codex event times and counters,
3. provider counters describe the same categories across a response,
4. the selected login's surviving local files cover the work of interest, and
5. both transcript writers and the scanner share the local UTC clock.

## From one message to a slice

Claude can write several lines for one response. A response with output counts
1 and then 7 has produced 7 output tokens. Summing the lines gives 8. A copy
in a fork would add another 8. The ledger groups by the login and a digest
(a fixed-size fingerprint) of the message ID, falling back to the request ID
when necessary. For each category it keeps the largest count seen. When a
larger observation arrives, the same transaction removes the old contribution,
adds the replacement and updates the response record. The earliest response
time determines the slice even when the copy arrived first.

Suppose a Claude fragment at 12:09 reports zero tokens, fast speed and the
standard service tier. Alone it leaves coverage unmeasured. At 12:11 the same
message reports 30 input and 7 output tokens without either label. In either
arrival order the 12:00 slice gets 30 input and 7 output at fast speed on the
standard tier. Discarding the zero fragment would put the work in the 12:10
slice and lose both labels.

A separate pending table keeps the digest, earliest time and available labels
across scans. This costs one extra lookup for each new Claude message and one
row per unfinished message, indefinitely if counts never arrive. It keeps
pending times out of coverage queries. The scanner removes the pending row
when it records the first positive count in the same transaction.

The cache write total includes writes with a reported lifetime. For 17 writes,
5 short and 10 long, the unspecified remainder is 17 − 5 − 10 = 2. Charging all
17 again would count the 15 specified tokens twice. When a later line supplies
the split, the ledger recomputes that remainder. In this example each distinct
response also uses 30 input tokens and 50 cached reads.

| Evidence at UTC | Slice start | Input | Output | Read | Unspecified write | 5m write | 1h write |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Message at 12:08, including its repeats | 12:00 | 30 | 7 | 50 | 2 | 5 | 10 |
| Another message at 12:09, combined with the first | 12:00 | 60 | 14 | 100 | 4 | 10 | 20 |
| Another message at exactly 12:10 | 12:10 | 30 | 7 | 50 | 2 | 5 | 10 |

The first slice spans observations from 12:08 through 12:09. A measurement
ending at 12:08 cannot take that whole slice. The public reader exposes both
times so callers can decline ambiguous intervals.

## Repeated Codex counters

Codex includes cached reads in input and reasoning in output. A report with
100 input, 20 cached and 10 output including 4 reasoning gives 80 fresh input,
20 reads and 10 output. A cumulative counter sums many responses. If it has
not changed since the last report in this file, the ledger adds nothing, even
if the quota changed. Otherwise it uses the last response when available.
The scanner orders distinct observations in each file by event time. It
keeps one indexed row per observation and file generation, including unchanged
snapshots. A file generation begins on first scan or after a detected shrink.
It has a random identifier. No session name or transcript text is needed.
Copies at the same time with the same counters reuse the first file position.
An exact replay therefore cannot rewind a later baseline or advance it twice.

### Splitting a cumulative delta

A baseline is the preceding cumulative reading, or zero before the first one.
A delta is the amount added since then. For two cumulative readings with 100
and 180 input and no change in reads or output, the second adds 180 − 100 = 80
fresh input. What if the file now supplies a missing response between them?

| UTC | Cumulative input | Fresh input before insertion | Fresh input after insertion |
| --- | --- | --- | --- |
| 12:03 | 100 including 20 cached | 80 | 80 |
| 12:11 | 150 | absent | 50 |
| 12:21 | 180 | 80 | 30 |
| 12:31 | 210 | 30 | 30 |

The new 50 already belonged to the old 80. The scanner replaces that 80
with 180 − 150 = 30 in the same transaction. Adding the new response alone
would charge 240 fresh tokens instead of 190. The series still has 20 cached
and 10 output tokens, all at 12:03. This works whether the middle response
gives both counts, just its total, or just the 50-token increment. With only
an increment, subtract it as well as the baseline from the next total.
The regression runs all 24 arrival orders for each of these three cases,
including a restart between appends and copies in both files.

For each category the scanner subtracts the preceding cumulative count
and every intervening last-only increment from the next cumulative count.
A late total can change the preceding total’s conflict status and the next
total’s baseline. One further total can depend on the insertion when it
skips a conflicting reading. The scanner checks these indexed neighbors
without reading old transcript bytes.

For example, totals of 100, 200 and 150 at 12:03, 12:21 and 12:31 leave
the 200 unread. The final reading initially contributes 150 − 100 = 50.
A late 120 at 12:11 changes that to 150 − 120 = 30. A last-only increment
of 20 instead gives 150 − 100 − 20 = 30. Either way the fresh counts are
80, 20 and 30 after excluding 20 cached tokens at 12:03. Replaying the
events leaves one unread reading. The estimator skips at most one total,
so no later interval can depend on the insertion.

Each estimate examines at most 1,025 last-only rows
in the gap. At 1,024 one-token increments, a total rising from 100 to 1,154
still adds 30. At 1,025 increments and a total of 1,155 it retains the
increments and marks the unresolved line unread. A late total of 400 after
300 increments splits either gap into two within the bound. The scanner
can then assign the 30 and clear that uncertainty. It never clears damage
reported independently on the same line.

A valid explicit reset can increase an estimate. Suppose 100 at 12:03
and 130 at 12:21 first suggest 30. An intervening total of 50 reporting
20 new tokens starts another series. Now 12:21 receives 130 − 50 = 80.
Even a provisional repeat of 100 becomes a delta of 50 after that reset.
A decrease without explicit evidence is ambiguous. If an implicit 200
precedes an implicit 150, the scanner flags the conflicting 200 as unread
and keeps 150 as a baseline. A consistent older 80 instead splits the
150 into 60 fresh plus 20 cached, then 70 fresh. The scanner cannot
recover a missing reset from a sequence of inconsistent totals.

When timestamps tie, first file position breaks the tie. A reset from 100
to 50 at the same instant still takes effect if another file saw 50 first.
A local replay of 100 leaves 50 in place. Even 70 tied readings crossing
a 64-record batch boundary use the same ordering rule. A counter repeated
at the same instant in the same file cannot be distinguished from a replay.

| Time | Cumulative input | Last response | Added fresh input, reads, output | Quota used |
| --- | --- | --- | --- | --- |
| 12:03 | 100 | absent | 80, 20, 10 | 4% |
| 12:04 | 100 | absent | none | 5% |
| 12:11 | 127 | 27 input including 5 cached, 3 output | 22, 5, 3 | 6% |
| 12:12 | 127 | absent | none | 7% |
| 12:20 | 130 | absent | 3, 0, 0 | 8% |

Across files, the same timestamp and cumulative counts identify a copy. Without
a cumulative counter the key uses the last counts. Each quota reading has its
own time, including the 5% and 7% rows. In the test a live 80% reading at
12:50 already exists. The earlier observations become history without moving
the live series or changing calibration.

A Codex line can supply both labels and quota evidence. For example, a
`turn_context` or `session_meta` at 12:02 reports 3% session use and a
weekly observation of 9% at 12:01. A token event at 12:03 reports 4%
session use. Live discovery can see only the latest report in this file.
The background scan fills in the earlier readings, leaving 3% then 4%
in session history and 9% in weekly history. Only the token event adds
counts. An undated context can still supply labels.

The session and weekly windows can have different clocks in one event.
For a percentage, both readers use the window's `measured_at`, then its
`observed_at` if the measurement time is absent, then the event timestamp.
A 12:03 event with a 4% session measurement at 12:02 and a 9% weekly
measurement without its own clock contributes one reading at 12:02 and
one at 12:03 in either import order. At 12:06 a window dated 12:07 is
excluded while the weekly reading still counts. A malformed clock makes
the quota report unreadable, but valid token counts on the line survive.

A bare tier omits its duration. The first reader uses the current login's
history to choose a window. Before resolving a copy, both readers look
for the same login, pool, measurement time and percentage at either end
of a stored row, across both windows. For example, `extra` at 7% at 12:02
defaults to weekly with no history. A live `extra-5h` reading at 9% at
12:06 establishes a session window. Replaying the 12:02 event from an
archive still gives one weekly measurement. In the other direction, a
session reading at 5% at 12:01 makes the 12:02 reading a session reading,
even after a weekly window appears. Explicit durations bypass this lookup.
A clear retains dated evidence. Equal percentages at the same instant in
different windows are ambiguous without a duration. Compression can lose
an intermediate time, so a newly discovered intermediate reading can add
a dated row.

A malformed Codex `info` or quota container adds one unread line. The
scanner retains independent counters and well-formed sibling windows.
A null quota slot is allowed and supplies no measurement.

The same rule applies to token counters. An absent or null optional field
supplies no evidence. An array, false, zero or empty string in place of a
counter object marks the line unread once. With 17 Claude writes and a
damaged lifetime split, all 17 remain unspecified. If the 1h count of 10
survives, 7 remain unspecified. For Codex, a valid last response or a valid
cumulative snapshot still supplies a baseline when the other is damaged.
Starting at 100 input including 20 cached, the next total of 130 with the
same cache count adds 30 fresh tokens. A damaged service label marks even
an unchanged snapshot unread without counting the response again.

A fork may start at 12:04 with the unchanged total of 100 and a last response
of 80 fresh input and 10 output. With no earlier baseline, the scanner counts
that response provisionally. When the original file shows the same total at
12:03 and 12:04, the scanner retracts the 12:04 contribution and removes its
slice if empty in the same transaction. Only the 12:03 response remains.
An exact copy at 12:03 cannot cancel itself. The fork still has a baseline
of 100, so its next total of 150 adds 50. If the original never arrives,
the scanner cannot distinguish the repeat from new work.

A changed total can also arrive through a fork first. Suppose the first
visible report at 12:11 contains 150 input including 20 cached and 10 output.
The provisional contribution is 130 fresh, 20 cached and 10 output. A longer
copy reveals 100 input including 20 cached and 10 output at 12:03. The
12:11 contribution becomes 50 fresh, zero cached and zero output. Adding it
to 12:03 restores the original total. Leaving both snapshots at their full
values would charge 210 fresh, 40 cached and 20 output.

Each copy supplies a replaceable estimate. An unchanged reading suppresses
a provisional contribution unless a closer baseline shows an intervening
change. Otherwise a direct last-response count wins. A copy reporting 15
fresh and 2 output at 12:11 replaces an estimate of 50 fresh. For inferred
counts the latest preceding cumulative time wins. When baseline times
tie, the ledger compares **depth**, the number of distinct cumulative
readings at that time through the baseline, in file order. Greater depth
wins even if the shorter copy reported an unchanged count. With equal
time and depth, the smallest sum of fresh input, cached input and output wins, with the
count tuple breaking ties. This favors a copy that includes more intervening
increments. After 100 input and a last-only increment of 20, a total of 150
adds 30. A fork beginning at the 20 would infer 110 fresh input. The longer
history corrects this. No comparison can reconstruct missing predecessors
when no copy contains the relevant interval. Incompatible histories and
conflicting direct counts can still lead to incorrect attribution.

For example, the original has two readings at 12:03, first 100 input,
then a reset to 50 with an explicit increment of 20. A fork has only the
100. Both have a total of 130 at 12:21. The original has depth 2 and
contributes 130 − 50 = 80 fresh input at 12:21. Choosing the smaller
estimate from depth 1 would give only 130 − 100 = 30. If the final total
is 100 instead, the same rule gives 100 − 50 = 50 even though the fork
appears unchanged. Extra bytes and exact replays cannot increase depth.
The scanner stores depth and baseline depth as two integers
per observation, indexing the latter. It reads the preceding total to compute depth
without scanning the entire tied group. Depth is a heuristic when the
histories disagree about which readings occurred at the same time.

A session tier such as `priority` still applies when a turn specifies only
the model. A turn can override the session default. If a fork with missing
labels arrives first, a labeled copy moves its contribution to the matching
slice. In either order the 12:03 response contributes 80 fresh input tokens
once. When labels conflict, the first nonempty value for each field wins.
The scanner keeps one indexed row of labels for each login and response digest.
This costs a lookup per estimate but avoids reading every fork. The labels
survive even when the contribution temporarily disappears.

For example, two files show 100 input tokens at 12:03 and again at 12:21.
Only the first records the model, speed and tier. The repeat adds zero, so
there is no 12:21 slice. After the first file disappears, the second supplies
a late reset to 50 at 12:11. The restored 12:21 contribution of 100 − 50 = 50
fresh tokens recovers all three labels. The reset itself has a different
digest and inherits none of them.

A malformed label such as `priority/fast` leaves that field unknown and
adds one unread line. Valid token counts survive, but coverage is incomplete.
Only an absent label can inherit a default.

## Interruption and recovery

The scanner records a byte offset per file. It reads up to 64 records per
transaction and starts no new record after reading 1 MiB in that batch. A
single record over 1 MiB is skipped in chunks and adds one unread line, even
across interruptions. In the recovery test 130 valid responses precede bad
UTF-8, malformed JSON, an oversized line and an invalid count. Another valid
response brings output to 131 × 7 = 917. The unread count is 4. A partial
final line is retried when the writer appends a newline, bringing output to
132 × 7 = 924. Recovery preserves the unread count. An empty inventory and
unsupported sources remain unmeasured.

The scanner skips links, including linked transcript roots, without opening
their targets. A link might hide a directory even if its name has no JSONL
suffix. Each skipped link or nonregular JSONL file counts as an unreadable
entry for that sweep. With one readable response of 80 fresh input tokens
and one linked archive the snapshot still shows 80, with incomplete coverage.

Parsing happens outside the SQLite write transaction. The scanner checks the
old cursor again under the lock, then commits counts, quota imports, progress
and cursor together. Another screen advancing the same file causes a retry
on a later sweep. If another scanner reaches the end of a file before
inventory, the finishing sweep reads the durable unread sum again under the
same write lock that publishes coverage. One malformed line therefore keeps
coverage incomplete even when this sweep had no bytes left to read. A failed
commit leaves the previous cursor usable. Deleted files leave their counts and unread history in place.

If another connection committed during inventory, the scanner verifies
an apparent shrink with a new file size after reading the cursor. Otherwise
a concurrent refill could look like a truncation of the newer checkpoint.
When a file shrinks below its saved position, the scanner checks the
cursor under the same write lock and immediately saves position zero
with a new generation and no inherited labels. Counts and unread history
survive. Even if only 23 bytes of an unfinished line remain, a refill to
the old size starts from zero. For example, after 100 input including 20
cached, a replacement file starting with 130 including 20 cached adds
110 fresh input. Carrying the old baseline forward would add only 30.

Both providers require a positive UTC slice start. A record at or before
the Unix epoch, or in the first ten minutes after it, adds one unread line
and cannot change the counter baseline or model. Context records without a
timestamp still supply labels. A sweep starting at 12:03 can see a Codex file
that already contains a 12:04 reading. The scanner commits through 12:03, leaves coverage incomplete
and retries the newer event in a later sweep. At 12:04 it can import both
the new count and its quota reading. If that line also has a bad counter,
the retry imports the quota and counts the damage once. A timestamp later
than the actual read time cannot represent a local append under the shared
clock assumption. For example, a record dated in year 9999 adds one unread
line even with valid counts. The scanner continues with the next line.
A writer clock ahead of the reader or a backward clock adjustment can
therefore discard valid evidence and leave coverage incomplete.

## Limits

- File discovery walks the directory tree and remembers pending files. Memory
  scales with their number and the largest accepted record. A shrink below
  the offset restarts a file. An in-place rewrite at the same size or a reused
  inode at the same path can escape detection. Filesystem operations can stall.
- Changed IDs, re-timestamped copies, identical counters at identical times
  in independent sessions, or missing context can defeat attribution. Missing
  model information stays unknown. A cumulative-only transcript starting
  partway through a session can put earlier work in its first visible slice.
- A nonmonotone Claude correction can overstate a count. Cache writes without
  lifetime details stay in the generic category. The ledger does not reconstruct
  missing categories from a price or a limit reading.
- Complete means that a sweep finished reading the available files. No local
  sweep proves absence of deleted, remote or unrecorded work. Counts can lag
  while the screen is closed. A missing slice alone cannot establish zero use.
  Unread lines without a time prevent a clean coverage claim for that login.
- Google's [CLI status line](https://antigravity.google/docs/cli/statusline/)
  describes current conversation counters. Its [headless output](https://antigravity.google/docs/cli/headless/)
  reports session totals. Neither specifies a historical stream with per-response
  timestamps, model attribution and replay identity for arbitrary local work.
  The existing planned-worker receipt uses a supplied model. Antigravity
  therefore remains **not measured** in this ledger.

Run `python -m pytest tests/test_token_ledger.py` through the
[contributor checks](contributing.md) to verify the examples. The
[storage reference](reference.md#local-token-accounting) lists the API fields.
