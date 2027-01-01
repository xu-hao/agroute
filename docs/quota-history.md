# Subscription quota history

The history keeps enough measurements to see a change in quota evidence while
keeping storage and command latency low. The rule is to use the fewest rows that
preserve each consecutive change the store can distinguish. Storing each sample
would preserve every exact measurement time. Coalescing equal consecutive
samples keeps the first and last times and gives up the intermediate times.

A series combines the agent, login, pool, and window. For example, shared
Codex usage for the default login has separate series for the session and
weekly windows. The percentage measures how much of the window was used.
The reported plan comes from the input, while the effective plan reflects
agroute's settings and its accepted plan evidence. For example, a Codex `pro`
report can accompany Plus settings, so the row carries `pro` and `plus-20`.

## Worked cases

The table follows the session series unless it names the weekly window.
Times in the first column are minutes since the first measurement. The initial
report gives 10% used, a 300-minute session window, a reset 290 minutes after
the first measurement, and the Plus plan.

| Minute | Evidence | Stored change |
| --- | --- | --- |
| 0 | The first report arrives in an empty store | Start a row with first and last measurement both at minute 0 |
| 1 | The same quota with the reset 60 seconds later | Extend the row to minute 1 and keep its original reset time |
| 2 | The same quota with the reset 61 seconds earlier than the original | Start a row with the earlier reset |
| 3 | The session window reports 270 minutes, and the full report sets the weekly slot to null | Start a session row with the new length and a weekly row for the disappearance |
| 4 | A full report names Pro and includes the weekly window again | Start session and weekly rows with the new plan |
| 5 | Session usage drops from 10% to 9% | Start a session row with the new percentage |

A shift of 60 seconds in either direction matches a repeated reading. A
shift of 61 seconds starts a new row. Repeated Codex readings can vary by
up to 60 seconds, so history uses that inclusive limit. Each comparison
uses the reset time stored in the row. A series of small shifts can
eventually differ enough from that time to start a row. Calibration uses its
own 600-second tolerance when matching credit intervals.

Claude can express the same usage as 29% or a utilization fraction of
0.29. Multiplying the fraction by 100 in binary floating point gives
28.999999999999996, the next representable number below 29. History treats
equal or adjacent floating-point values as the same percentage. Ten reports
alternating these formats at minutes 0 through 9 extend one row to minute 9.
A reading of 29.000000000001% at minute 10 starts another row. The same
comparison prevents rounding noise from ending a rejection. A genuine
change of just one floating-point step is indistinguishable from this noise.
Each comparison uses the original stored percentage, so small changes cannot
accumulate unnoticed across repeated comparisons.

Antigravity reports a remaining fraction of 0.812345 in both a grouped
check and a status line. The live values round to 18.77% and 18.7655% used,
respectively. History uses the decimal representation of the parsed number
to compute `100 − 100 × 0.812345 = 18.7655` before converting the result to
a floating-point percentage. Alternating these reports at minutes 0 through
5 extends one row. A remaining fraction of 0.81234499999999 at minute 6
starts another row at 18.765500000001% used, even though neither live
value changes. Digits lost when parsing the input cannot be recovered.

Antigravity also gives a pool two names. Its table says `Gemini Models`
or `Claude and GPT models`, while its status line uses the bucket prefixes
`gemini` or `3p`. With a session and weekly window for each pool, the first
report creates 2 × 2 = 4 rows. Alternating the formats at minutes 0 through
5 extends those four rows to minute 5. Each keeps the spelling that opened
it. A changed counter starts a row with the new report's spelling.
`Gemini 4 Argon` and `gemini-argon-wtu` also identify one pool.
`Gemini 4 Argon Preview` remains separate even if routing groups them together.

## Combining partial reports

A partial report leaves sibling windows alone. A named window with just an
allowed or rejected status is present. Different provider words for the same
plan or window count as a match. A missing field leaves the last stated value
unchanged. This assumes that the series still describes the same limit and
that measurement times from different sources are comparable.

For example, Codex reports 10% session usage and 20% weekly usage at
minute 0. At minutes 1, 3 and 5 only the 10% primary slot arrives. At
minutes 2, 4 and 6 both counters repeat. All seven reports fit in two
rows. The missing secondary slot gives no evidence of a change. Setting
that slot to null alongside the primary reading would record a disappearance.

The duration determines which window disappears. Suppose the same two
Codex windows are present at minute 0. At minutes 1 and 2 an account check
reports a 10,080-minute primary at 2% and a null secondary. History extends
the weekly reading to minute 2 and marks the session absent once at minute 1.
A conflicting percentage or duration cannot establish this disappearance.
If a newer session reading reached the live store while history was locked,
the live session clock still protects it from a delayed removal.

A Codex RPC can list every pool while giving only some of the windows in
each pool. Repeat the seven reports above for both the shared pool and
Spark. The two pools each keep two rows, for a total of four. At minute 7
the shared pool repeats only its primary counter and Spark explicitly sets
the secondary slot to null alongside the primary counter. Only Spark adds
a disappearance row. At minute 8 the map lists only the shared pool with
its primary counter. Spark's remaining window disappears. The shared weekly
counter still has its last measurement at minute 6.

Suppose one project reports 20% used on tier `beta` over 300 minutes.
A second project reports 20% for the same login and tier without the duration.
The writer finds the session window in the shared history and extends its row.
A subsequent 21% reading starts a second session row. With no history or two
active windows the duration is ambiguous, so a bare tier defaults to weekly.

A Codex refusal at minute 0 and an allowance at minute 4 give two account
rows. A repeated 20% counter at minutes 1, 3, 5 and 7 occupies a third row.
Only the account events can change the account status. A shared counter also
says nothing about another pool. If a complete Codex `rateLimitsByLimitId`
map shows Spark at minute 0, omits it at minute 5 and restores it at minute 7,
Spark has three rows. An empty map or a malformed entry cannot prove an
omission.

Routing converts the names `Model.A`, `Model-A` and `Model+A` to the same
key, `model-a`. History uses each original pool label. With a session and
weekly reading per pool and one shared session reading, there are
3 × 2 + 1 = 7 rows, even if all three pools have identical percentages.
A 64-character pool name stays intact in history. A routing key that
would exceed 64 characters with the `-5h` or `-weekly` suffix is skipped.

Claude and Antigravity also keep the original labels before routing
combines aliases. For example, a Claude report gives the three names above
and a 64-character scope as four session limits at 10%, 11%, 12% and 13%.
Repeating the report in reverse order leaves four rows and moves all four
last measurement times forward. Likewise, the Antigravity groups `Alpha.A`
and `Alpha-A` can both supply the routing key `alpha-5h` while keeping
separate session measurements.

A 100% reading tells us how much was used. A rejection tells us
whether the provider refused access. Either can arrive first. If the writer
compared only the most recent row, the missing field would look like a change
on every round. Instead it tracks these facts separately.

| Minute | Report | Last percentage measurement | Result |
| --- | --- | --- | --- |
| 0 | 100% | 0 | Start the percentage row |
| 1 | Rejected | 0 | Add a rejection with no percentage |
| 2 | 100% | 2 | Extend the percentage row and keep the rejection active |
| 3 | Rejected | 2 | Extend the rejection row |
| 4 | 100% | 4 | Extend the percentage row |
| 5 | Rejected | 4 | Extend the rejection row again |

Those six readings use two rows. Reverse the order so that rejections
arrive at minutes 0, 2 and 4 and the counter arrives at minutes 1, 3 and 5.
The rejection row ends at minute 4 and the percentage row at minute 5.
A search starting at minute 1 finds both rows.

If the events alternate between rejected and allowed at minutes 1, 3, 5,
and 7, with 100% checks in between,
the eight readings use five rows. Each explicit switch adds a row. A lower
percentage, a reset change outside the 60-second tolerance, or a window
disappearing or reappearing also ends a rejection. A subsequent rejection
then adds a row.

Only the newest row of each series needs the comparison state. It holds
the time of the latest accepted evidence, whether a rejection is active,
and a link between the percentage and status-only rows when both exist.
The link points from the newer row to the older one, so a repeat can
reach its own row by ID without searching earlier observations. The reader
returns only the original evidence and its measurement times. For example,
a 100% check at minute 0 and an allowance at minute 3 leave the percentage
time at 0. A rejection from minute 2 arriving at minute 4 is already stale.

A manual set or clear records its own source, even when a provider reported
the same values. Reports from other logins use separate series. Evidence dated
after the command's clock, evidence older than the newest kept for the same
series, or an older plan report refused by the live state cannot become a
measurement. When a compressed run spans a clock rollback, only its first
measurement is known to have happened before the new clock time.

(openhands-rolling-limit)=
## A rolling dollar limit for OpenHands

The question at launch is whether another job fits while every outstanding
job still has its reservation. The question at graph time is how much of the
same limit was available at each instant. Both answers come from the route
journal. Fireworks can serve other clients, so this series describes only
jobs recorded in this AGR state directory.

Let B be the configured dollar limit, W the window duration in seconds and
R the amount set aside for one job. At time t, add the charges for jobs
that finished **after** t − W and **at or before** t. Call that sum S.
Add the outstanding reservations H separately. A reservation represents work
whose final cost is unknown, so age alone cannot release it.

Available dollars are max(0, B − S − H). Admit a new job when its reservation
fits, including an exact fit. Checking and reserving together prevents two
planners from both taking the last slot. Sample the clock after acquiring the
publication lock. If a candidate was evaluated at 10:00:00 and another plan
claimed the last $5 at 10:00:01, publishing at 10:00:02 must include that
claim. The worker checks again under the launch lock, so replacing a plan
before its process starts invalidates the old command. Increasing R reduces the risk of
overcommitting and leaves fewer jobs able to run concurrently. A job can
still cost more than R. If S + H exceeds B, show zero available and retain
the full charges until they expire.

### Read a week of activity

Suppose B is $20, W is 604800 seconds (seven days), and R is $5.
All times below are UTC. The dashed line stays at $20. The solid line
uses the last column.

| Event | Spend in window | Reserved | Available |
| --- | ---: | ---: | ---: |
| Tuesday 14:00, first job planned | $0 | $5 | $15 |
| Tuesday 14:10, first job finishes | $3 | $0 | $17 |
| Thursday 09:00, second job planned | $3 | $5 | $12 |
| Thursday 09:30, second job finishes | $9 | $0 | $11 |
| Following Tuesday 14:10, first charge expires | $6 | $0 | $14 |
| Following Thursday 09:30, second charge expires | $0 | $0 | $20 |

The second job cost $6. Settling it replaces its $5 reservation with a
$6 charge, so the graph drops by one dollar. Each job contributes one
charge at completion. The first job's tools may have made several requests
before 14:10. Using the completion time keeps the whole estimate in the
window until the last of those requests has aged out. Graph zoom changes
the visible time span independently of W.

### Recompute the charge

OpenHands reports prompt tokens including cache hits. Subtract cache hits
before pricing ordinary input. With illustrative prices of $2 per million
ordinary input tokens, $0.50 per million cached tokens and $8 per million
output tokens, a job reporting 1,000,000 prompt tokens, 400,000 cache hits
and 200,000 output tokens costs an estimated
(600,000 × 2 + 400,000 × 0.50 + 200,000 × 8) / 1,000,000 = $3.
The prices attached to the plan keep later price edits from repricing that
job. A missing usage record leaves a launched job's reservation outstanding.
Cancelling a plan before launch releases its reservation immediately.

This is a local estimate. Missing provider usage, discounts and traffic
outside AGR can all make the provider's bill differ. The estimate cannot
enforce a maximum charge inside an active model request.

## Limits

The [token ledger](token-ledger.md) also imports past Codex measurements as
dated transcript rows, without requiring them to arrive in order. This
historical import does not retire windows or advance the live series.
Both readers use the same pool mapping, including the shared pool for a
primary counter with a custom limit ID. When a live scan accepts the same
measurement later, it takes over the historical copy in one transaction.
A subsequent clear can then retire the live window.

For example, live observations of 4%, 4% and 5% at 12:03, 12:04 and 12:05
leave two rows. The first spans 12:03 through 12:04. The importer checks
both endpoints even after the 5% reading replaces it as the latest row.
Replaying those three events leaves two rows. Only the endpoints have
known times, so a newly discovered intermediate observation can still add
a dated row. The ledger test `test_replay_retired_compressed_quota`
verifies this example.

Live history reflects what agroute accepts from quota checks, ingests, and its
bounded scan of live transcripts. A reported change may have happened between
observations. These records supply no estimate of capacity or reason for a
change. The first value and the last-seen time in a compressed row cannot tell
when intermediate observations arrived. Valid provider labels retain their
spelling and case even if agroute has no preset for them. For example, a pool
reported as `GPT-5.3-Spark` or `fable`, a window reported as `Burst_Preview`,
and a plan reported as `Google AI Ultra` remain readable. Reported labels must
be 1 to 64 characters and use only letters, digits, spaces, dots, `_`, `+`, or
`-`. A path or email address is discarded, and a refused pool name does not make
sibling windows incomplete.

The writer uses one short SQLite transaction for a batch. Concurrent writers
can add distinct readings without replacing one another's rows. If SQLite
cannot get a lock within its 10 ms busy timeout, that write may be lost.
A damaged or unwritable database can leave a longer gap. A row with damaged
values is ignored, allowing a later reading to start a new row. The timeout
bounds SQLite lock waits. Filesystem latency depends on the host.

One session series used 16 KiB after its first reading and 124 KiB after
1,000 distinct readings. A further 1,000 equal readings kept the file at
124 KiB. To reproduce, start with a fresh isolated store, call
`Router.usage_set("codex", session_used_pct=i / 10, now=...)` for each
integer `i` from 0 through 999 at one-second intervals, then advance the
clock in one-second intervals for another 1,000 calls with `99.9`. Measure
the file returned by `quota_history_path` after each block. Row lengths,
number of series, and SQLite page size affect the result.

Run `python -m pytest tests/test_quota_history.py tests/test_agy_unstarted_and_bucket_isolation.py` to verify the worked
cases and the public boundaries. The [reference](reference.md#quota-history-store)
describes location, row fields, and the read filters.
