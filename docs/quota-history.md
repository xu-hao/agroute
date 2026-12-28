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
| 3 | The session window reports 270 minutes, and the full report omits the weekly window | Start a session row with the new length and a weekly row for the omission |
| 4 | A full report names Pro and includes the weekly window again | Start session and weekly rows with the new plan |
| 5 | Session usage drops from 10% to 9% | Start a session row with the new percentage |

A shift of 60 seconds in either direction matches a repeated reading. A
shift of 61 seconds starts a new row. Repeated Codex readings can vary by
up to 60 seconds, so history uses that inclusive limit. Each comparison
uses the reset time stored in the row. A series of small shifts can
eventually differ enough from that time to start a row. Calibration uses its
own 600-second tolerance when matching credit intervals.

A partial report leaves sibling windows alone. A reported window with only
an allowed or rejected status is present. What a reading omits (such as a plan,
window length, reset time, or percentage) counts as unchanged against the
series's last stated values, and different provider words for the same plan or
window are no change. A reading without a percentage never moves the
last-measured time of a percentage and never claims an old percentage as new. A
manual set or clear records its own source, even when a provider had reported
the same values. Reports from other logins use separate series. Evidence dated
after the command's clock, evidence older than the newest kept for the same
series, or an older plan report refused by the live state cannot become a
measurement. When a compressed run spans a clock rollback, only its first
measurement is known to have happened before the new clock time.

## Limits

History reflects what agroute accepts from quota checks, ingests, and its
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

One session series used 16 KiB after its first reading and 120 KiB after
1,000 distinct readings. A further 1,000 equal readings kept the file at
120 KiB. To reproduce, start with a fresh isolated store, call
`Router.usage_set("codex", session_used_pct=i / 10, now=...)` for each
integer `i` from 0 through 999 at one-second intervals, then advance the
clock in one-second intervals for another 1,000 calls with `99.9`. Measure
the file returned by `quota_history_path` after each block. Row lengths,
number of series, and SQLite page size affect the result.

Run `python -m pytest tests/test_quota_history.py` to verify the worked
cases and the public boundaries. The [reference](reference.md#quota-history-store)
describes location, row fields, and the read filters.
