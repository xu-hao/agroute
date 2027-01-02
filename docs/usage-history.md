# Work per subscription window

How much local work would a full subscription window allow at the observed
rate? `agr usage history` estimates that quantity in list-price USD. Its
comparison rule minimizes false alerts plus missed changes in a local replay,
breaking ties in favor of faster detection and then wider coverage.
A false alert costs 4.5 missed injected changes. Requiring more evidence avoids some noisy alerts,
but can leave a short period without a comparison.

The estimate assumes that

1. two readings describe the same counter and one reset period,
2. the measured responses account for the work between them,
3. comparable model and speed mixtures convert quota to work similarly, and
4. earlier periods are informative about the current one.

## From two readings to a range

Suppose a model has a list price of USD 5 per million input tokens. Ten
million such tokens give USD 50 of **credit**, a common unit of work. If
the counter went from 10% to 20%, the work used 10 percentage points.
Multiplying by ten gives a **full-window estimate** of USD 500. Dividing
by 20 points would incorrectly include the 10 points already used before
counting began.

Two readings rounded to the nearest whole percentage point each have up
to half a point of error. The smallest plausible difference is 19.5 minus
10.5, or 9 points. The largest is 20.5 minus 9.5, or 11 points. More
points for the same work means less work per full window. For priced work
$C$ and an observed difference $d$ in points, the estimate $F$ and its
rounding range are

$$
F = 100 C / d, \qquad [100 C / (d+1),\;100 C / (d-1)].
$$

Here the range is USD 454.55 to 555.56. At one point the upper endpoint
would divide by zero, so the report withholds the estimate. The arithmetic
is exact under the constant-rate assumption. The range covers only rounding.
It is conservative at 0% and 100% and for more precise readings.

All periods use the same list cards in force at evaluation. Each of the six
[token categories](token-ledger.md) contributes its token count times its
own per-million rate divided by one million. One million tokens in each
category at rates 5, 25, 0.50, 6.25, 6.25 and 10 give USD 53. For a
100-point rise this is also the full-window estimate. The reader uses the
built-in and saved list prices, excluding guesses, provider mismatches and
routing overrides. A later price correction can revise the whole history.

## Which work belongs in a period?

Read [quota history](quota-history.md) in measurement order, including both
ends of compressed runs. Keep agent, login, pool and window separate.
Use the same pool aliases as quota history. For example, 90% remaining in
Antigravity’s `Gemini Models` table and 80% in `gemini-5h` a minute later
with the same reset give one 10-point period named `Gemini Models`.
Without token counts the result stays `not measured`. If the reset moves
from minute 290 to minute 310 at minute 1, the second reading starts a new
period and reports an early reset under `gemini`.

Follow reported and effective plans, preserving unstated fields and treating known
aliases alike. Only the start of a compressed run supplies plan evidence.
For example, if a 10% Plus reading at minute 0 repeats at minute 10 with
no plan stated, a Pro report at minute 5 still applies at minute 10.
Compression cannot tell us whether the later reading restated Plus.
Plan changes split the account's active periods. A changed
window length, a reported absence or a clear closes the affected series.
Only an explicit removal counts as an absence. Partial reports are silent.

Reset times can jitter by up to 60 seconds. A larger move before the previously
stated reset time expires (`at < old`) is evidence for an early reset once
positive usage has been recorded in the period, though a correction to the
announced time can look identical. Before any positive reading is recorded in
the period, a sliding `reset_at` while usage stays at 0% — or a later
`reset_at` (`reset > old`) when usage first turns positive — updates the
period's reset time in place without splitting the period or emitting an early
reset, whereas an earlier `reset_at` (`reset < old`) paired with positive usage
still splits as an early reset. When the stated reset stays within the
60-second tolerance before expiry, a drop of at least 50 percentage points, or
from at least 25% used back to 5% or less, also counts as an early reset (`E`)
and starts a new period and baseline epoch; a smaller drop with the same stated
reset marks the period unreliable (retracted) without splitting it. Without a
reset time a drop starts
a new period. The reader also splits at the stated expiry or after one
window length from the first observation. A missing duration defaults to
300 minutes or 10,080 minutes according to the slot.

An interruption can split one reset into several segments. Keep their
measurements and the event visible, since work during the gap may belong
to a different plan or pool. Within each series, link neighboring reported
reset times up to 60 seconds apart. Only the eligible segment spanning the
most used points participates in comparisons. Ties favor the earliest
segment. This avoids counting one reset twice in later medians.

For example, a counter rises from 10% to 40% for USD 150, disappears,
then returns with the same reset and rises from 40% to 70% for USD 75.
The estimates are USD 500 and USD 250. Comparing them would suggest a
50% drop within one reset. Both span 30 points, so the next reset has
one baseline of USD 500. Without a stated reset time the reader cannot
link segments this way.

Choose the first and last measurements that do not divide a matching token
slice. Include work strictly after the start through the end, inclusive.
A response at the opening measurement is already accounted for. If two
responses in a slice straddle that boundary, their summed tokens cannot be
split. For readings at minutes 0, 10 and 20 with 10%, 30% and 80% used,
a slice covering minutes 0 and 1 rules out the first reading. USD 250 at
minute 11 then corresponds to 50 points, again USD 500 per window.

For a named pool the agent's pool resolver matches models to observed tiers.
Matching ignores case and preserves punctuation, so `GPT-6.1-Sol` and
`GPT-6-1-Sol` remain distinct.
A tier supplies evidence only within one observed span on the same agent,
login, reported and effective plan, and window. Its first and last readings
must bracket the token slice. For example, a Codex Sol response worth
USD 12.10 at minute 18 counts toward Sol with Sol readings at minutes 5
and 20. If the first Sol reading comes at minute 305, that same response
stays in the shared pool. Sparse tier readings can leave work in shared
even if a separate tier existed.
A Claude response can count toward a model pool and the shared pool, and
toward both weekly and session windows. Each question has its own denominator.
Never add those estimates together. The ledger has no direct per-response
pool identifier. Aliases or a provider-specific split can defeat the mapping.

## Comparing periods

Require a complete token sweep through the endpoint. A missing or unpriced
model, an opaque speed or an unsupported service tier can hide arbitrarily
expensive work. The report withholds a comparison whenever any tokens in
the selected interval are unpriced. It shows the unpriced share by tokens
because there is no price with which to compute a credit share. Fast and
priority work use standard list prices to express an equivalent quantity
of work, while retaining the speed and service tier for comparisons.

For each model, speed and service tier take its percentage of priced credit.
**Total variation distance** is half the sum of absolute differences in
these shares. Changing from all normal speed to all fast moves 100 points
out of one category and 100 into another. Dividing by two counts the 100
points moved only once.

The baseline is the median of earlier eligible estimates for the same
agent, login, reported and effective plan, pool, slot and duration with
a similar mix. Both periods must span at least 2 used points, and a
distance of at most 5 points qualifies. The materiality floor is 20%. A median is the middle sorted value, averaging the middle
two for an even count. Take the medians of the lower and upper endpoints
separately. An overlap, including touching endpoints, gives `same`. So
does a difference below the materiality floor. If no mix qualifies, apply
these checks to all earlier eligible periods of the same identity, but
report a distinct result as `other models` and withhold the change amount.
With no earlier baseline, the first estimate has `not enough data` for
comparison. It can serve as the next period's baseline.

For the same model and 50 used points in each period, these results use
the entire measured span. A brief slowdown inside one span has no verdict
of its own.

| Credit in USD | Full estimate | Earlier median | Change | Result |
| ---: | ---: | ---: | ---: | --- |
| 250 | 500 | — | — | not enough data |
| 250 | 500 | 500 | 0% | same |
| 125 | 250 | 500 | −50% | lower |
| 250 | 500 | 500 | 0% | same |
| 375 | 750 | 500 | +50% | higher |

The third row's change is 100 times (250 − 500) divided by 500.
A single low period does not move the next median. Repeated changes can
eventually move it. Changing only speed after the table and measuring
USD 125 over 50 points gives `other models` instead of a lower verdict.

A weekly-only login supplies no session estimate or implied disappearance.
For example, take two weekly spans of 50 points. USD 250 entirely at
normal speed gives a baseline of USD 500. USD 190 at normal speed plus
USD 10 at fast speed gives USD 400. Fast work contributes 5% of credit,
exactly the allowed mix distance. The ranges are disjoint and the change
is exactly −20%, so the second period is `lower`.
The floor includes both directions. For a \$1.00 baseline, \$0.80 is
`lower` and \$1.20 is `higher` when the ranges are disjoint. At \$0.80001 the
decrease is 19.999%, which still displays as 20.0% but stays `same`.

The calculation treats the decimal values of saved rates and readings
as fractions. It keeps the ratios exact through the median and all
three comparisons. Replay also uses fractions for the supplied credit
and simulated cuts. Precision already lost in the inputs cannot be recovered.

| Boundary | Earlier period | Later period | Decision |
| --- | --- | --- | --- |
| Touching ranges | USD 0.005 over 4 points | USD 0.003 over 4 points | `same` because 0.5 / 5 and 0.3 / 3 both give USD 0.10 |
| Change | USD 0.175 over 50 points | USD 0.14 over 50 points | `lower` because the estimate falls from USD 0.35 to USD 0.28, exactly 20% |
| Mix at equal token prices | 1,000 standard tokens over 50 points | 323 standard and 17 priority tokens over 50 points | `lower` because 17 / 340 gives exactly 5% priority work |

At USD 5 per million input tokens, removing one token from the later
period of the first example opens a gap and gives `lower`. Adding one
in the second gives `same`. Adding one priority token in the third
puts the mix outside the allowed distance and gives `other models`.

## Replay design

Use a control, meaning an interval assumed steady for evaluation. Keep
one pair per reset and series. Within each period split at counter drops
or unpriced work and discard boundaries that would divide a slice. Pick
the widest usable stretch by points, split at the interior reading closest
to its midpoint in points, and compare the first portion to successive
prefixes of the second. A prefix runs from the split through a later
percentage change. Only one measurement per consecutive equal percentage
is needed for this replay. Both halves must have positive priced work and
more than one point. The control can be noisy or genuinely changing.

Count an unmodified control as a false alert if any observed prefix gives
`lower` or `higher`. For injected changes multiply the second portion's
credit and both bounds by 0.8, 0.7 and 0.5 separately, keeping the
measured percentages and model composition fixed. A miss is a trial with
no `lower` result. Count abstentions as misses. Detection latency is the
number of used points after the split at the first lower result. Report
the median among detections alongside their count.

For a weight $w$, minimize $3wA+M$, where $A$ counts alerted controls
and $M$ counts misses over all three injected changes. One unit of loss
is one missed injected change. Choosing $w=1.5$ is an engineering
preference. One false alert costs 4.5 misses, or one and a half times
missing all three changes on a control. This weights false alerts heavily
while retaining some short-period comparisons.

Search minimum points of 2, 4, 8, 16 and 32, mix distances of 0, 5, 10,
20, 40 and 80 points and minimum changes of 0%, 5%, 10%, 15% and 20%.
The search doubles sample sizes and positive distances to cover a broad
range. The highest change floor equals the smallest injected change.
For equal loss prefer smaller mean delay among detections, then larger
coverage, then stricter mix, change and point requirements. Coverage
counts controls with at least one prefix that meets the point and mix
requirements. Group neighboring reset timestamps within 60 seconds before
reserving the last third of eligible groups (rounded up) for evaluation.

## What the replay supports

One local, de-identified sample gave 105 candidate records, all Codex,
96 weekly and 9 session. These were partial and sometimes repeated views.
Only 8 records had every slice priced. There were 40 reset groups and
15 usable pairs, 11 weekly and 4 session. The first 10 pairs determined
the thresholds. The following table compares training winners at different
weights. Loss in the last column evaluates all three under the chosen
weight of 1.5.

| Weight | Min points | Max mix distance | Min change | Covered | Alerts | Misses | Loss |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 2 | 40 | 20% | 8/10 | 4/10 | 9/30 | 27 |
| **1.5** | **2** | **5** | **20%** | **5/10** | **2/10** | **17/30** | **26** |
| 2 | 32 | 0 | 20% | 1/10 | 0/10 | 27/30 | 27 |

For example, the selected loss is 4.5 times 2 plus 17, or 26. The
equal-weight run exposed a high training alarm count. Doubling the weight
left just one training pair comparable. The intermediate choice balanced
these training outcomes. A separate search requiring agreement on two
successive eligible prefixes at weight 1.5 also covered only one training
pair and none of the last five. One control in each split lacked a second
usable prefix in the first place.

The selected rule flagged **2 of 10** unmodified training controls and
**0 of 5** held-out controls. Among controls with comparable prefixes
these counts are **2 of 5** and **0 of 3**. The held-out set was also
inspected during the exploratory equal-weight run. Training scores alone
ranked candidates, but these five examples are too few for an independent
validation claim. The equal-weight winner and a simple overlap-only rule
both flagged 2 of 5 held-out controls. The double-weight winner abstained
on all five.

| Injected reduction | Training detections | Held-out detections | Held-out misses | Held-out median points to detection |
| ---: | ---: | ---: | ---: | ---: |
| 20% | 3/10 | 1/5 | 4/5 | 15 |
| 30% | 5/10 | 2/5 | 3/5 | 19 |
| 50% | 5/10 | 3/5 | 2/5 | 15 |

Different subsets were detected, so the medians need not decrease with
effect size. There was no identified nonstandard speed variation or
other provider in the paired evidence. Those paths have fixture coverage
only. Applying the full-span coverage and monotonicity checks to the
records separately yielded two eligible estimates in different groups,
so there were **no eligible comparisons across resets**. This replay
cannot validate the error rate for real changes across periods.

### Repeating the calculation

The aggregate fixture `tests/usage_history_scores.json` preserves the
`evidence` object from the replay. Each of the two searches contains
150 rows. In order, each row gives minimum points, maximum mix distance,
minimum change, covered controls, alerts, total delay across detections
in points, then detection counts for 20%, 30% and 50%. Subtract their
sum from 30 to recover misses. Divide total delay by their sum for the
mean delay, treating no detections as infinite delay for ranking.

Each winner has held-out alert and coverage counts and a histogram of
delay in points paired with frequency for each reduction. For example,
the two 30% detections took 15 and 23 points. Their median is 19,
and the remaining three trials were misses. The fixture lets readers
rerank the grid and recompute both tables. It cannot verify the original
control selection or recreate the measurements.

For an equivalent private sample, run
`PYTHONPATH=src python scripts/replay_usage_history.py FILE` locally.
Supply JSON with `units` set to `seconds` and a `periods` list. Each entry
has a `provider`, `window`, anonymous `group` fixing login, plan and pool,
and `reset_rel_seconds` from a common origin. Use signed seconds relative
to each reset for the ordered `readings` pairs (time, percent) and
`rows` arrays (first time, last time, mix ID, priced boolean, list credit,
token count). A mix ID fixes model, speed and service tier. Use a single
evaluation price list. The script prints aggregates only. Private records
are excluded from the repository.

## Reading the result in the terminal

Press `c` in `agr tui`. The graph separates how much work you did
from how much quota each unit of work consumed. It reads one login,
pool and window at a time. Credit History shares the same editorial light
chrome as Routes and Quotas: inverted dark subject bar, `#ffffff` canvas,
`── SELECTED READING` detail pane, `.status` strip, and view-scoped native
`Footer` (including `a agent` and `l limit`). Use `←/→` to inspect
observations, `Home`/`End` for the first and latest reading, and `Enter`
to switch to the log and back. In the log, press `d` for the full period
evidence. The CLI report and quota arrows still use whole periods.

### Inspecting dense history

The graph aims to minimize the time in milliseconds between a keypress
and visible feedback while keeping every reading selectable. It spends
memory and time building an index when the series changes. The design
assumes a fixed history until refresh, ordered UTC timestamps and a
terminal that can show one symbol per cell.

The graph opens on the latest day. `+` zooms in and `-` zooms out
through 6h, 1d, 3d, 7d, 21d and all history. Zoom centers the same
reading where possible and stops at the history limits. The window
never extends beyond recorded history, so zooming out on a short series
can leave the same dates visible. Arrows scroll only when the selection
crosses an edge. The window then moves at least a quarter of its span,
where history permits, so a nearby cluster of readings needs only one
new projection. Page Up and Page Down shift a window, selecting the
reading closest to the previous position in the new window. An empty
window skips to the next reading in that direction. At a history limit
the page key does nothing.

Below the X-axis, a width-adaptive per-day overview rail and `$/day`
minimap span the full chart width, with peak daily spend (such as
`$220/d`) and the visible span right-aligned in the left gutter. Every
day keeps at least four columns for its bar (`▁▂▃▄▅▆▇█`), midnight tick
(`╵`), and non-colliding day label; when all history days fit at four or
more columns per day, the rail shows `All` with no overflow arrows. When
history exceeds that raw capacity, the overview snaps down to a multiple
of seven days (`1w`, `2w`, `3w`, `4w`, …) whenever at least seven days
fit, or falls back to the raw day count (`5d`, `6d`) on ultra-narrow
terminals, with `◀` and `▶` edge arrows indicating off-screen days.
Moving the cursor (`←/→`), panning (`PgUp`/`PgDn`), or jumping
(`Home`/`End`) past either edge slides the overview automatically, and
`[` / `]` page the overview strip earlier or later by one week-snapped
window (skipping empty multi-week gaps to the nearest observation so the
visible overview always retains the active cursor `◆` and window `━`).
A **projection** assigns a reading to a subpixel column (`2×4` Braille)
by rounding its fraction of elapsed time times the distance between the
first and last columns. If all timestamps coincide, one position
represents all readings and the count still changes.

A **range index** stores representative positions for blocks of 32
readings and then for pairs of blocks, pairs of pairs and so on.
The smallest and largest value in two blocks must occur among their
individual extremes. This lets each column retain the extremes of
percentages, dollar amounts, ceilings and rates, plus endpoints and
event types, without scanning the interior. A separate index takes
the highest daily work bar where dates coincide. For a fixed width,
the number of block levels grows logarithmically with history length.
Arrows inside the same window reuse its projection. A burst of queued
keys moves the exact selection for every key and can share a redraw.

For example, with 1,000 readings in a second after a long gap, a
USD 100 peak and a zero balance in the middle of the cluster can fall
in the same column as the latest USD 25 balance. Keeping only the
last observation would hide both extremes. The graph renders both in
Braille and puts the solid dot (`●`) at USD 25. A reset and a gap can
also coincide. Plan (`P`), early reset (`E`), reset (`R`), and gap (`×`)
have descending priority for the vertical hairline (`┊`) and bracket-free
X-axis event ticks (`P HH:MM`, `E HH:MM`, `R HH:MM`), while rate shifts (`Δ`)
appear in the selected reading detail pane and status bar. Inspect
individual readings for their order and details. Very short terminals
omit the `Burn` and `$/day` rows or spacer cleanly. An empty history
shows a message. Refresh with `r` to pick up new data. The index cannot
reduce the cost of loading a large history or bound terminal latency.
Reproduce both examples with
`python -m pytest -q tests/test_tui.py -k credit_graph`.

### Reading the three plots

1. **Remaining credit** is the observed fraction left times the estimated
   ceiling, before reserves, plotted as a high-resolution Unicode Braille
   curve under a dotted ceiling (`┄`) with a crisp cursor dot (`●`). An
   unpriced reading leaves a gap on that scale; select it to see the
   percentage. If no visible reading has a dollar estimate, the whole plot
   uses percentages. A vertical hairline (`┊`) connects down to
   bracket-free X-axis ticks: `R HH:MM` marks the first reading after an
   announced reset, `E HH:MM` an early reset (either a reset time that
   moved early after usage began or a counter reset before `reset_at`),
   `P HH:MM` a plan change, and `× HH:MM` an interruption (`>36h` gap or
   missing window). The curve breaks cleanly across every boundary without
   diagonal interpolation. Neither a reset nor a gap establishes a change
   in the allowance.
2. **Work per day (`$/day`)** sums priced local responses within observed
   spans by UTC date of the last response in each token slice and draws
   an eight-level (`▁`–`█`) minimap aligned to the per-day overview
   scrubber, with the visible span's peak daily total in the left gutter.
   When local token counts are unavailable (for example `agy`), this row
   is omitted cleanly so the main chart gains extra height. Partial days
   cover only observed spans. A blank slot can mean missing coverage,
   day with a plan change to avoid combining plans.
3. **Burn (`1000 / full_usd`)** sits directly beneath the main chart as a
   window-aligned Braille curve showing quota used per USD 10 of work,
   and is omitted cleanly when local token counts are unavailable. Higher
   means less work for the same allowance. The ceiling equals 1,000
   divided by this rate. These are reciprocal views of one estimate. USD
   per hour divides the same work by elapsed hours, including idle time.

Take readings at 23:59 UTC on three consecutive days in a weekly
window. Used quota rises from 0% to 10% and then 25%. Local work costs
USD 10 at list prices in each 24-hour interval with the same model and
speed. Both intervals average USD 0.42 per hour. The first uses 10 points
per USD 10, implying a USD 100 ceiling and USD 90 left. The next uses
15 points per USD 10, up 50%. Its implied ceiling falls by about 33%
to USD 66.67. With 75% left, that gives USD 50. The log pools the two
intervals, giving 100 times USD 20 divided by 25 points, or USD 80.
Run `python -m pytest -q tests/test_tui.py -k credit_graph` to reproduce
the display at 80 and 120 columns.

Now take four hourly readings of 0%, 10%, 20% and 30% used.
Suppose the first and last hours each have USD 10 of recorded work
and the middle hour has no local tokens. The daily bar shows USD 20.
Both measured hours imply a USD 100 ceiling. The 20% reading opens
the last hour, so it shows USD 80 left. That estimate says nothing
about the preceding hour. The graph leaves the middle hour blank
on both dollar traces and the rate plot.

### When to trust a step

Lines guide the eye between readings. A missing percentage or a new
period ends an interval. So does a gap longer than 36 hours between actual
observations. This heuristic allows a daily check to drift by half a day.
For example, two readings 25 hours apart can still yield an estimate. A
check at 18:00 followed by checks at 09:00 and 19:00 the next day gives
two spans of 15 and 10 hours. Dropping the morning check would hide
when the work happened.

A change below two points gives little evidence after rounding. When
that happens, the graph groups consecutive changes until they total at
least ten points or the continuous run ends. It still requires two points
and clean endpoints. This trades speed for a smaller relative rounding
error. For example, ten one-point increases with USD 1 of work each in
a five-hour window give ten points per USD 10 and a USD 100 ceiling.
No individual increase would qualify. The graph applies the estimate
back to the opening and intermediate readings and shows the rate at the
close. Where only a whole-period estimate is available, the cursor labels
it `period` and withholds the interval rate. Avoid reading a step as the exact time a
rate changed. Adjacent intervals use the same coverage, pricing, rounding,
minimum points, mix and materiality checks as the period comparison.
A `Δ` marks the later observation only when that comparison supports a
direction. Changing workload, use elsewhere and delayed counters can
distort short intervals. The replay below the comparison rules tests
period estimates and does not validate a daily false alarm rate.

The credit history table aims to keep the verdict and estimate readable
when space is scarce. Each bar compares the period with the largest
full-limit estimate currently shown. The numeric change compares it
with its own historical baseline, so a bar can grow after filtering
without changing the verdict. A missing estimate has no bar.

The picker uses the same pool identity as the quota writer. For example,
choosing the Antigravity weekly Gemini limit keeps both periods labeled
`gemini` and periods labeled `Gemini Models`, plus any withdrawal of that
limit. Each row retains its recorded spelling. A withdrawal affects only
that pool and window. A later plan change invalidates earlier marks for
all limits of the same login. A change on another login leaves them alone.
Run `python -m pytest -q tests/test_tui.py -k credit_alias` to check this case.

For example, the rendered test uses a full-limit estimate of USD 50
and an earlier median of USD 100. The change is (50 − 100) / 100,
or −50%. The table shows `▼ lower -50.0%`. The quota window shows
`▼ lower` while that result is newest. A newer `not measured` result
removes the mark even if an older increase or decrease remains visible
in history. An account switch, plan change or missing window must also
prevent a stale arrow. The table is a snapshot. Reopen it or press `r`
after new measurements arrive. Run
`python -m pytest -q tests/test_tui.py -k credit_history_render`
to check the example at 80 and 120 columns.

## Interpretation and limits

1. **Counter identity.** A missing reset, stale plan label or manual edit
   can hide a real boundary or create an apparent one. A lower result cannot
   establish who changed what.
2. **Coverage.** Unsupported agents or logins without counts give
   `not measured`. Incomplete or stale scans, ambiguous boundaries and
   unpriced work can give `not enough data`. Even a complete scan cannot
   see deleted files it never read, work on another machine or web use.
   Delayed counters and clock skew can move arbitrarily much work across
   an endpoint. There is no statistical bound on this error.
3. **Workload.** Missing speed labels form their own category. Standard
   list prices cannot reproduce undisclosed provider weights, context
   surcharges or changing speed premiums. A mixture that looks stable
   can mask those changes.
4. **History.** Adjacent readings and overlapping windows are correlated.
   Replaying one period's halves gives a noise estimate under an assumption
   of stability. A simulated reduction tests sensitivity to a known effect.
   Neither establishes a real change or a general error rate. A median of
   old periods can lag a sustained shift and may mix distinct regimes.

See [the command and JSON reference](reference.md#comparing-measured-work-per-subscription-window).
Run `python -m pytest -q tests/test_usage_history.py` to recompute the
worked examples, synthetic replay and aggregate tables.
