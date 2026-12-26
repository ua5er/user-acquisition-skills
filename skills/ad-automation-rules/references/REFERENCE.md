# Ad automation rules: reference: input, functions, decision order

## Input (JSON)
```json
{
  "now": "2026-03-18T09:00:00+00:00",
  "today": "2026-03-18",
  "zero_fill": true,
  "params": {"TCPA": 40, "TROAS": 1.0, "KPI": "purchases", "CURRENCY": "USD"},
  "entities": [
    {"id": "acc", "level": "account", "days": [{"date": "2026-03-17", "spend": 900, "purchases": 25, "revenue": 1100}]},
    {"id": "s1", "level": "adset", "parent": "acc", "status": "ACTIVE", "daily_budget": 100,
     "last_budget_change_at": "2026-03-10T09:00:00+00:00",
     "days": [{"date": "2026-03-17", "spend": 96, "impressions": 9000, "clicks": 210, "purchases": 3, "revenue": 130}]}
  ]
}
```
- Levels: account, campaign, adset, ad, creative, segment, test, system. `parent` is the id of the entity above.
- `today` is the current date in the ad account's time zone. Rows for today or later are ignored by windows.
- Money is in one currency, in whole units (dollars, not cents). Convert before the call.
- `zero_fill: true`: the source leaves out days without delivery (Meta Insights does). A missing child day becomes zero only if the account has a row for that day.
- Numbers may be strings. A wrong field stops the run with the object and field named.
- Facts are extra fields on the entity (`manual_lock`, `frequency_7d`, ...). Account-wide ones (hour, weekday, day_of_month, days_left, season_freeze, balance_left, release_today, review_mode, month_budget_left) can be given once on the account. `python3 scripts/adrules.py schema` lists them all.
- Per-entity targets: `"params": {"TCPA": 55}` inside an entity. Per-rule thresholds: `"params": {"KILL-004": {"KILL_K": 1.5}}` at the top.

## Global parameters
| Name | Default | Meaning |
|---|---|---|
| TCPA | required | target cost per result |
| TROAS | required for ROAS rules | target revenue / spend, on the same basis as `revenue` |
| BE_CPA | = TCPA | break-even cost per result. An object with its own TCPA and no own BE_CPA uses its own TCPA |
| KPI | purchases | daily column counted as a result |
| CONF | 0.9 | one-sided confidence of sure_good (raises) |
| CONF_STOP | 0.95 | one-sided confidence of sure_bad (stops). With zero results a stop needs spend above 3.0 x target |
| LAG | 0 | newest closed days skipped by money decisions (budget, stop, bid, BLOCK, SOFTEN) when conversions arrive late. Rules of job DATA and every other action (ALERT, TASK, REPORT...) still look at yesterday. LAG adds to window offsets, MATURE included; age() and lived() do not move |
| CURRENCY | USD | currency of all targets and limits |
| MATURE | 3 | newest closed days to skip when revenue is still arriving |
| MIN_BUDGET, MAX_BUDGET | none | limits of a daily budget |
| MAX_UP_PCT, MAX_DOWN_PCT | 20, 50 | biggest step per run |
| COOLDOWN_UP_H, COOLDOWN_DOWN_H | 72, 72 | hours after the last budget change before the next raise / cut |
| MAX_PAUSE_SHARE | 0.3 | share of yesterday's spend one run may stop without a human, all levels together |

## Windows and functions
`m(n)` = sum of metric m over the last n closed days (newest = yesterday). `m(n, o)` = the same window moved o days back.
If the entity is younger than the window, the window is cut to its life. A missing day makes the answer unknown.

| Function | Meaning |
|---|---|
| cpa, roas, cpm, ctr, cpc, cvr, cpi, ipm, hook, hold, aov | ratios of window sums. cpa = spend / results; roas = revenue / spend; cpm per 1000. Spend with 0 results = infinity; 0/0 = unknown |
| util(n) | spend / daily budgets of the window |
| r("a","b",n,o) | sum of a / sum of b |
| roasd(d,n) | day-d cohort revenue / spend for the n newest install days that are at least d days old |
| chg(x, base) | x / base - 1 |
| sure_bad(n,k) | spend / U > k x TCPA, U = exact Poisson upper bound for the number of results at CONF_STOP. True only when even the lucky case is too expensive |
| sure_good(n,k) | spend / L <= k x TCPA, L = exact Poisson lower bound at CONF. True only when even the unlucky case is within target |
| cpa_ex_worst(n) | cost per result without the worst day (days without spend are left out; a day with spend and no results is the worst; ties: the bigger spend) |
| streak("m", ">", x) | newest closed days in a row that satisfy the test; a day without spend ends it; a missing day ends it too, unless it is the newest one (then unknown) |
| med, mx, mn, cv, trend | median, max, min, spread / mean, daily slope / mean of daily values |
| age(), lived() | closed days with spend; closed calendar days since creation |
| gaps(n) | missing days in the last n |
| hrs(ts), until(date) | hours since ts; days until date |
| share(n), siblings(), peer_med("m",n), up("level","m",n) | share of parent spend; other active children of the same parent; median of the other active children (needs 2); metric of an ancestor |

Unknown inputs: `False and unknown` = False, `True or unknown` = True, anything else stays unknown. An unknown rule never fires; it is reported under `no_data`.

## Actions
PAUSE, PAUSE! (hard stop), RESUME, UP n, DOWN n (percent; `DOWN @fact` takes the share from that fact, 0.3 = 30%), BID+ n, BID- n, ROLLBACK (undo the last raise), REFRESH n (add n creatives), LAUNCH, DUP, SHIFT,
SOFTEN (turn a stop into a 20% cut), BLOCK raise / cut / kill / launch / edit / all (several with a comma), ALERT, TASK, REPORT, CONFIG, MARK, CALC, RETRY, SHADOW.

## Decision order
0. A pack always brings every BLOCK and SOFTEN rule with it, whatever was asked for.
1. Rules run on ACTIVE entities for PAUSE, budget and bid actions, on PAUSED ones for RESUME. If any parent is not ACTIVE, no money action.
2. SOFTEN turns PAUSE into DOWN 20, unless the object has sure_bad(7, 2.5); then it is a DOWN for gates and cooldown. PAUSE! is not softened. Without an own daily_budget above MIN_BUDGET the PAUSE stays and is marked `needs_human`.
3. Gates. A BLOCK also covers everything below the entity, except two cases raised by a campaign or lower: kill and cut (a good campaign does not protect a weak ad set in it), and raise from job SCALE (a weak campaign does not hold a strong ad set). A kill gate of job SEAS does not hold an object with sure_bad(7, 2.5). RESUME ignores gates of jobs SCALE and PACE. A BLOCK from level system covers everything.
   PAUSE is held by kill and all; PAUSE! only by all; UP, BID+, RESUME by raise, edit, all; DOWN, BID- by cut, edit, all; ROLLBACK by edit, all; SHIFT by raise, edit, all; LAUNCH, DUP, REFRESH by launch, all.
   Money actions are also held when the currency (own `currency` / `account_currency`, else the nearest ancestor's) differs from CURRENCY and the entity has no own TCPA. PAUSE and RESUME are exempt if the rule uses no price or ROAS target.
4. Cooldown holds raises and cuts, never stops or rollbacks. A raise with no known date of the last budget change is marked `needs_human`. ROLLBACK is held if the last cut is not older than the last raise.
5. One money action per entity: PAUSE! > ROLLBACK > PAUSE > DOWN > BID- > RESUME > UP > BID+. Of several cuts the biggest wins, of several raises the smallest.
6. Step and budget limits. At the budget floor the proposal says that a stop has to be decided by hand.
7. Children of an entity that is being stopped get no action of their own. An entity whose children are being stopped in this run gets no UP or DOWN, also when those stops wait for a human. `DOWN @fact` (and the cut for a CBO leader being stopped) is exempt from this and from `cut` gates, not from edit, all or cooldown: it follows a child that is already off.
   UP and DOWN need an own `daily_budget`; without one they are held.
8. `needs_human` marks stops above MAX_PAUSE_SHARE (hard ones first, then the largest; a flagged stop does not use up the share; newest closed day with a row counts as yesterday; no spend at all in the data also needs a human) and stops that would leave a campaign or ad set empty.
9. `unchecked_protections` lists starter protections that could not answer for this object and the inputs they lack.

Every result is a proposal. `api_hint` shows the object id and the new value (budgets in minor units: cents, or whole units for zero-decimal currencies).
Percent thresholds and day counts are starting points from practice, not platform rules. Calibrate them on your own history before trusting them.
