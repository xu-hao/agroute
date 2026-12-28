# Local token ledger

The objective is to minimize the number of missing or double-counted tokens in
each ten-minute slice of local work. A slice begins at a multiple of ten minutes
UTC. The ledger keeps separate counts by agent, login, model, speed and service
tier so a price correction can change a later calculation. It spends disk space
on a small record per response to make replay safe. It trades freshness for
bounded background work and does no counting during routing.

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
When only cumulative counts exist it subtracts the prior counts for that file,
starting from zero. The file clock advances even on an unchanged total. Even an
unchanged snapshot leaves a fingerprint without creating a slice. This costs
one extra disk key per distinct repeat and keeps memory bounded by the batch. A replay leaves the baseline
unchanged. For example, after 100 and 150 input tokens, a copy of the first
response leaves 150 as the baseline. The next total of 180 adds 30, even
across a restart. Rewinding to 100 would add 80 and inflate the total to 230.
Suppose a repeat at 12:04 also reports 100 with last-response counts.
Replaying it after 150 still adds nothing. Even if a reset has since lowered
the baseline to 50, the old 100 leaves it at 50 and the next 80 adds 30.
A new response with decreased counters needs last-response counts to start
a new baseline. Without them the line is unread.

An older response can arrive for the first time after a newer one. A fork
might report 150 at 12:11 with 50 fresh tokens, then 100 at 12:03 with
80 fresh and 20 cached, then 180 at 12:21. Both explicit counts survive
and the baseline stays at 150. The last slice receives 180 − 150 = 30.
The same rule applies if the older response supplies only its own usage.
A known copy can fill missing labels. For an unknown older total without
last usage, subtracting a later baseline has no meaning. Both 80 − 150 and
200 − 150 are invalid in that order. The scanner marks the line unread,
keeps the baseline and still imports valid quota readings.

When timestamps tie, file order breaks the tie between distinct counters.
A reset from 100 to 50 at the same instant still takes effect if another
file saw 50 first. A local replay of 100 leaves 50 in place. At a checkpoint
the cursor keeps one fingerprint for its latest timestamp. Extra fingerprints
for that timestamp go into an indexed table under a fresh group identifier
so even 70 tied records can cross a 64-record batch boundary. This costs
disk space for ties that reach a checkpoint. A counter repeated at the
same instant in the same file cannot be distinguished from a replay.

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

The baseline is the preceding total used for subtraction. Each snapshot
records whether its count was inferred. Among estimates the smallest sum of
fresh input, cached input and output wins. For increasing counters this uses
the largest known baseline, even if a fork lacks earlier increments. For a
12:21 total of 180, the 12:11 baseline gives 30 new input instead of the 80
inferred from 12:03. A direct last-response count takes precedence over
either estimate. For example, a copy reporting 15 fresh and 2 output for
12:11 replaces the estimate of 50 fresh. A proven unchanged snapshot still
contributes nothing. If only a last response is present, the scanner carries
its increment forward. After 100 input and a last-only increment of 20,
the next total of 150 adds 30. This assumes the increment belongs to the
same cumulative series and that predecessor timestamps follow response order.
A fork beginning at that 20 would infer 110 fresh input from the later
total. The longer history replaces 110 with 30. A later reset to 50 with
explicit usage starts a new series even if a fork saw that reset first.
Subsequent totals of 80 and 120 add 30 and 40 respectively. Incompatible
counter histories can break this rule. Ties between estimates use the
lexicographically smaller count tuple, and conflicting explicit counts keep
the first observation.

A session tier such as `priority` still applies when a turn specifies only
the model. A turn can override the session default. If a fork with missing
labels arrives first, a labeled copy moves its contribution to the matching
slice. In either order the 12:03 response contributes 80 fresh input tokens
once. When labels conflict, the first nonempty value for each field wins.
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
