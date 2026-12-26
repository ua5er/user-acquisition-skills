#!/usr/bin/env python3
"""ad-automation-rules: 1,000 ad automation rules. One file: evaluator, CLI and MCP server. Python 3.9+, no dependencies.

  python3 adrules.py search "zero results" [--job KILL] [--level adset]
  python3 adrules.py get KILL-001
  python3 adrules.py run data.json [--pack starter|all|KILL,CUT] [--params params.json]
  python3 adrules.py coverage data.json          which rules your data can already feed
  python3 adrules.py mcp                          MCP server over stdio

It only PROPOSES actions. There is no code here that writes to an ad account.
"""
import ast, datetime as dt, json, math, os, re, statistics, sys
from functools import lru_cache

HERE = os.path.dirname(os.path.abspath(__file__))
DAILY = ("spend impressions reach clicks lpv installs signups leads trials atc checkouts purchases revenue "
         "rev_d0 rev_d1 rev_d3 rev_d7 rev_d30 refunds refund_amount cancels video_3s thruplays "
         "spend2 installs2 purchases2 trials2 revenue2 events_sent events_matched").split()
CELLS = {*DAILY, "budget"}
RATIOS = {  # name: (numerator, denominator, multiplier)
    "cpa": ("spend", "results", 1), "roas": ("revenue", "spend", 1), "cpm": ("spend", "impressions", 1000),
    "ctr": ("clicks", "impressions", 1), "cpc": ("spend", "clicks", 1), "cvr": ("results", "clicks", 1),
    "cpi": ("spend", "installs", 1), "ipm": ("installs", "impressions", 1000), "hook": ("video_3s", "impressions", 1),
    "hold": ("thruplays", "video_3s", 1), "aov": ("revenue", "purchases", 1)}
GLOBAL = {  # shared parameters; None = the user has to give it
    "TCPA": None, "TROAS": None, "KPI": "purchases", "CONF": 0.9, "CONF_STOP": 0.95, "LAG": 0, "MATURE": 3, "BE_CPA": None,
    "MIN_BUDGET": None, "MAX_BUDGET": None, "MAX_UP_PCT": 20, "MAX_DOWN_PCT": 50, "COOLDOWN_UP_H": 72,
    "COOLDOWN_DOWN_H": 72, "MAX_PAUSE_SHARE": 0.3, "CURRENCY": "USD"}
ZERO_DECIMAL = set("CLP COP CRC HUF ISK IDR JPY KRW PYG TWD VND".split())  # Meta budgets have no cents here
MONEY = {"PAUSE", "RESUME", "UP", "DOWN", "SET", "BID+", "BID-", "ROLLBACK"}
# facts of the account that every object below may read
ACCOUNT_FACTS = set("hour weekday day_of_month days_left season_freeze balance_left account_currency release_today event_name "
                    "review_mode month_budget_left".split())
LEVEL_UP = {"ad": "adset", "adset": "campaign", "campaign": "account"}


class Missing(Exception):
    """An input is absent: the rule must answer 'no data', never True or False."""


# ---------- statistics ----------
def _pois_cdf(k, mu):
    if mu <= 0:
        return 1.0
    return min(1.0, sum(math.exp(i * math.log(mu) - mu - math.lgamma(i + 1)) for i in range(int(k) + 1)))


@lru_cache(maxsize=65536)
def pois_bound(k, conf, upper):
    """Exact one-sided Poisson bound for the true mean given k events."""
    if k > 400:  # normal approximation is fine for large counts
        z = statistics.NormalDist().inv_cdf(conf)
        return k + (z if upper else -z) * math.sqrt(k)
    if not upper and k <= 0:
        return 0.0
    lo, hi = 0.0, k + 10 + 10 * math.sqrt(k + 1)
    for _ in range(60):
        mid = (lo + hi) / 2
        ok = _pois_cdf(k, mid) > 1 - conf if upper else 1 - _pois_cdf(k - 1, mid) < 1 - conf
        lo, hi = (mid, hi) if ok else (lo, mid)
    return (lo + hi) / 2


# ---------- data access ----------
def _date(x):
    return x if isinstance(x, dt.date) and not isinstance(x, dt.datetime) else dt.date.fromisoformat(str(x)[:10])


def _dt(x):
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return dt.datetime.fromtimestamp(x, dt.timezone.utc)
    d = dt.datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _num(v, where):
    """Meta Insights returns numbers as strings."""
    try:
        if isinstance(v, bool):
            raise ValueError
        v = float(v) if isinstance(v, str) else v + 0
        if math.isfinite(v):
            return v
    except (TypeError, ValueError):
        pass
    raise ValueError(f"{where}: {v!r} is not a number")


class World:
    """All entities of one run. now = moment of the run; the newest closed day is the account's yesterday."""

    def __init__(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
            raise ValueError("the input is an object with a list 'entities'; see REFERENCE.md")
        self.now = _dt(data.get("now") or dt.datetime.now(dt.timezone.utc).isoformat())
        self.today = _date(data.get("today") or self.now.date())
        self.params = {**GLOBAL, **self._params(data.get("params"), "params")}
        self.ents, self.kids = {}, {}
        for n, e in enumerate(data["entities"]):
            if not isinstance(e, dict) or e.get("id") in (None, "") or not e.get("level"):
                raise ValueError(f"entity number {n + 1}: id and level are required")
            e = dict(e)
            e["params"] = self._params(e.get("params"), e["id"])
            if e.get("status") is not None:
                if not isinstance(e["status"], str):
                    raise ValueError(f"{e['id']}: status must be text such as ACTIVE or PAUSED")
                e["status"] = e["status"].upper()
            for k in ("status_live", "parent_status"):
                if isinstance(e.get(k), str):
                    e[k] = e[k].upper()  # 'active' and 'ACTIVE' are the same state
            if e.get("daily_budget") is not None:
                e["daily_budget"] = _num(e["daily_budget"], f"{e['id']} daily_budget")
            for k in ("last_budget_change_at", "last_budget_up_at", "last_budget_down_at"):
                if e.get(k) is not None:
                    try:
                        _dt(e[k])
                    except (ValueError, TypeError, OverflowError, OSError):
                        raise ValueError(f"{e['id']} {k}: {e[k]!r} is not a time (use 2026-03-18T09:00:00+00:00)") from None
            if str(e["id"]) in self.ents:
                raise ValueError(f"duplicate entity id {e['id']}")
            e["_days"] = {}
            for d in e.get("days") or []:
                if not isinstance(d, dict) or not d.get("date"):
                    raise ValueError(f"{e['id']}: every row in days needs a date")
                k = _date(d["date"])
                fix = {m: _num(v, f"{e['id']} {k} {m}") for m, v in d.items()
                       if v is not None and m in CELLS and (type(v) not in (int, float) or v - v != 0)}  # text, NaN, infinity
                d = {**d, **fix}
                if k in e["_days"]:
                    raise ValueError(f"{e['id']}: two rows for {k}; add them up first")
                e["_days"][k] = d
            self.ents[str(e["id"])] = e
            if e.get("parent"):
                self.kids.setdefault(str(e["parent"]), []).append(str(e["id"]))

        if data.get("zero_fill"):
            self._zero_fill()

    @staticmethod
    def _params(p, where):
        if p is not None and not isinstance(p, dict):
            raise ValueError(f"{where}: params must be an object")
        out = {}
        for k, v in (p or {}).items():
            if v is None:
                continue  # an empty value keeps the default
            if re.fullmatch(r"[A-Z]+-\d{3}", k):
                if not isinstance(v, dict):
                    raise ValueError(f"{k}: thresholds of a rule are an object, for example {{'KILL_K': 1.5}}")
            elif k not in ("KPI", "CURRENCY") and k in GLOBAL:
                v = _num(v, f"{where} {k}")
                if k in ("CONF", "CONF_STOP") and not 0.5 <= v < 1 or k in ("LAG", "MATURE") and v < 0 or k in ("TCPA", "TROAS", "BE_CPA") and v <= 0:
                    raise ValueError(f"{where} {k}: {v:g} is out of range")
            out[k] = v
        return out

    def _zero_fill(self):
        """Meta Insights leaves out days without delivery. If the account has a row for that day, the export ran,
        so the child's absent row is a true zero. If the account row is absent too, the gap stays a gap."""
        for e in self.ents.values():
            top = next((a for a in self.ancestors(e) if a["level"] == "account"), None)
            if not top or not e["_days"]:
                continue
            keys = {k for r in e["_days"].values() for k in r} & set(DAILY)
            first = _date(e["created"]) if e.get("created") else min(e["_days"])
            for d in top["_days"]:
                if first <= d < self.today and d not in e["_days"]:
                    e["_days"][d] = {"date": str(d), **{k: 0 for k in keys}}

    def ancestors(self, e):
        seen = set()
        while e.get("parent") and str(e["parent"]) in self.ents and str(e["parent"]) not in seen:
            seen.add(str(e["parent"]))
            e = self.ents[str(e["parent"])]
            yield e


class Ctx:
    """Names and functions a rule may use for one entity."""

    def __init__(self, world, ent, rule_params=None, lag=0):
        self.w, self.e, self.seen, self.lag = world, ent, {}, int(lag)
        self.rp = {**(rule_params or {}), **{k: v for k, v in (ent.get("params") or {}).items()}}

    def param(self, k):
        v = self.rp.get(k)
        if v is None and k == "BE_CPA" and self.rp.get("TCPA") is not None:
            v = self.rp["TCPA"]  # an object with its own target must not fall back to the account's break-even
        if v is None:
            v = self.w.params.get(k)
        if v is None and k == "BE_CPA":
            v = self.param("TCPA")
        if v is None:
            raise Missing(k)
        return v

    def name(self, k):
        if k.isupper() or k in self.rp:
            return self.param(k)
        if k.startswith("_") or k in ("days", "params"):
            raise Missing(k)
        v = self.e.get(k)
        if v is None and k in ACCOUNT_FACTS:
            v = next((a[k] for a in self.w.ancestors(self.e) if a.get(k) is not None), None)
        if v is None:
            raise Missing(k)
        self.seen[k] = v
        return v

    # --- windows over closed days
    def rows(self, n, o=0):
        n, o = int(n), int(o)
        if n <= 0 or o < 0:
            raise Missing("window")
        days = self.e["_days"]
        if not days:
            raise Missing("days")
        end = self.w.today - dt.timedelta(days=1 + o + self.lag)
        born = _date(self.e["created"]) if self.e.get("created") else min(days)
        want = [end - dt.timedelta(days=i) for i in range(n)]
        want = [d for d in want if d >= born]
        if not want:
            raise Missing("history")
        out = []
        for d in want:
            if d not in days:
                raise Missing(f"day {d}")
            out.append(days[d])
        return out[::-1]

    def cell(self, row, m):
        if m == "results":
            m = self.param("KPI")
        v = row.get(m)
        if v is None:
            raise Missing(m)
        if v < 0 and m not in ("revenue", "rev_d0", "rev_d1", "rev_d3", "rev_d7", "rev_d30", "revenue2"):
            raise Missing(f"negative {m}")
        return v

    def div(self, a, b):
        if b == 0:
            if a > 0:
                return math.inf
            raise Missing("0/0")
        return a / b

    def metric(self, m, n=1, o=0):
        if m in RATIOS:
            a, b, k = RATIOS[m]
            v = self.div(self.metric(a, n, o), self.metric(b, n, o)) * k
        else:
            v = sum(self.cell(r, m) for r in self.rows(n, o))
        self.seen[f"{m}({int(n)}{',' + str(int(o)) if o else ''})"] = v
        return v

    def f_util(self, n=1, o=0):
        rows, b = self.rows(n, o), 0
        for r in rows:
            x = r.get("budget", self.e.get("daily_budget"))
            if not x:
                raise Missing("daily_budget")
            b += x
        v = sum(self.cell(r, "spend") for r in rows) / b
        self.seen[f"util({int(n)})"] = v
        return v

    def f_roasd(self, d, n, o=0):
        """ROAS of day-d cohorts, only from install days old enough to have that day closed."""
        o = int(o) + int(d)
        v = self.div(self.metric(f"rev_d{int(d)}", n, o), self.metric("spend", n, o))
        self.seen[f"roas_d{int(d)}({int(n)})"] = v
        return v

    def f_r(self, a, b, n=1, o=0):
        v = self.div(self.metric(a, n, o), self.metric(b, n, o))
        self.seen[f"{a}/{b}({int(n)}{',' + str(int(o)) if o else ''})"] = v
        return v

    def f_chg(self, new, base):
        if base == 0 or math.isinf(base):
            raise Missing("zero base")
        return new / base - 1

    def daily(self, m, n, o=0):
        out = []
        for r in self.rows(n, o):
            try:
                if m in RATIOS:
                    a, b, k = RATIOS[m]
                    out.append(self.div(self.cell(r, a), self.cell(r, b)) * k)
                else:
                    out.append(self.cell(r, m))
            except Missing as e:
                if str(e) != "0/0":
                    raise
        return out

    def f_streak(self, m, op, x, cap=30):
        """How many of the newest closed days in a row satisfy the test. A day without spend ends the streak."""
        c, i = 0, 0
        cmp = {">": lambda a: a > x, ">=": lambda a: a >= x, "<": lambda a: a < x, "<=": lambda a: a <= x}[op]
        while i < cap:
            try:
                v = self.daily(m, 1, i)
            except Missing as e:
                if str(e) == "history" or c:  # what is counted already is certain; a gap only stops the count
                    break
                raise
            if not v or not cmp(v[0]):
                break
            c, i = c + 1, i + 1
        self.seen[f"streak {m}{op}{_fmt(x)}"] = c
        return c

    def f_trend(self, m, n):
        """Slope per day as a share of the mean: 0.05 = grows 5% a day."""
        v = self.daily(m, n)
        if len(v) < 3 or any(math.isinf(x) for x in v) or not sum(v):
            raise Missing(f"trend {m}")
        mx, my = (len(v) - 1) / 2, sum(v) / len(v)
        t = sum((i - mx) * (y - my) for i, y in enumerate(v)) / sum((i - mx) ** 2 for i in range(len(v))) / my
        self.seen[f"trend {m}({int(n)})"] = t
        return t

    def _agg(self, fn, tag, m, n, o):
        v = self.daily(m, n, o)
        if not v:
            raise Missing(m)
        r = fn(v)
        self.seen[f"{tag} {m}({int(n)})"] = r
        return r

    def f_med(self, m, n, o=0): return self._agg(statistics.median, "median", m, n, o)
    def f_mx(self, m, n, o=0): return self._agg(max, "max", m, n, o)
    def f_mn(self, m, n, o=0): return self._agg(min, "min", m, n, o)

    def f_cv(self, m, n, o=0):
        v = self.daily(m, n, o)
        if len(v) < 3 or any(map(math.isinf, v)) or not sum(v):
            raise Missing(f"cv {m}")
        return statistics.pstdev(v) / (sum(v) / len(v))

    def f_sure_bad(self, n, k=1, o=0):
        """Even the optimistic edge of the cost per result is above k x target."""
        s, c = self.metric("spend", n, o), self.metric("results", n, o)
        v = s / pois_bound(c, self.param("CONF_STOP"), True)
        self.seen[f"best-case cpa({int(n)})"] = v
        return v > k * self.param("TCPA")

    def f_sure_good(self, n, k=1, o=0):
        """Even the pessimistic edge of the cost per result is within k x target."""
        s, c = self.metric("spend", n, o), self.metric("results", n, o)
        lo = pois_bound(c, self.param("CONF"), False)
        v = s / lo if lo > 0 else math.inf
        self.seen[f"worst-case cpa({int(n)})"] = v
        return s > 0 and v <= k * self.param("TCPA")

    def f_cpa_ex_worst(self, n):
        rows = [(self.cell(r, "spend"), self.cell(r, "results")) for r in self.rows(n)]
        rows = [x for x in rows if x[0] > 0]
        if len(rows) < 2:
            raise Missing("history")
        worst = max(rows, key=lambda x: (x[0] / x[1] if x[1] else math.inf, x[0]))
        rows.remove(worst)
        v = self.div(sum(a for a, _ in rows), sum(b for _, b in rows))
        self.seen[f"cpa without worst day({int(n)})"] = v
        return v

    def f_age(self):
        if not self.e["_days"]:
            raise Missing("days")
        v = sum(1 for d, r in self.e["_days"].items() if d < self.w.today and (r.get("spend") or 0) > 0)
        self.seen["days with spend"] = v
        return v

    def f_lived(self):
        """Closed calendar days since creation (or since the first row)."""
        if not self.e["_days"]:
            raise Missing("days")
        born = _date(self.e["created"]) if self.e.get("created") else min(self.e["_days"])
        v = self.seen["days lived"] = max(0, (self.w.today - born).days)
        return v

    def f_gaps(self, n):
        days = self.e["_days"]
        if not days:
            raise Missing("days")
        born = _date(self.e["created"]) if self.e.get("created") else min(days)
        v = sum(1 for i in range(1, int(n) + 1)
                if self.w.today - dt.timedelta(days=i) >= born and self.w.today - dt.timedelta(days=i) not in days)
        self.seen[f"missing days({int(n)})"] = v
        return v

    def f_hrs(self, ts):
        return (self.w.now - _dt(ts)).total_seconds() / 3600

    def f_until(self, d):
        return (_date(d) - self.w.today).days

    def _rel(self, level):
        for a in self.w.ancestors(self.e):
            if a["level"] == level:
                return Ctx(self.w, a, lag=self.lag)
        raise Missing(f"parent {level}")

    def f_up(self, level, m, n=1, o=0):
        v = self._rel(level).metric(m, n, o)
        self.seen[f"{level} {m}({int(n)})"] = v
        return v

    def _peers(self):
        p = self.e.get("parent")
        if not p:
            raise Missing("parent")
        return [self.w.ents[i] for i in self.w.kids.get(str(p), [])
                if i != str(self.e["id"]) and self.w.ents[i]["level"] == self.e["level"]
                and self.w.ents[i].get("status", "ACTIVE") == "ACTIVE"]

    def f_siblings(self):
        v = len(self._peers())
        self.seen["active siblings"] = v
        return v

    def f_peer_med(self, m, n=1, o=0):
        v = []
        for p in self._peers():
            try:
                v.append(Ctx(self.w, p, lag=self.lag).metric(m, n, o))
            except Missing:
                pass
        if len(v) < 2:
            raise Missing("peers")
        r = statistics.median(v)
        self.seen[f"peer median {m}({int(n)})"] = r
        return r

    def f_share(self, n=7):
        p = self.e.get("parent")
        if not p or str(p) not in self.w.ents:
            raise Missing("parent")
        v = self.div(self.metric("spend", n), Ctx(self.w, self.w.ents[str(p)], lag=self.lag).metric("spend", n))
        self.seen[f"share of parent spend({int(n)})"] = v
        return v


# ---------- safe expression language, three-valued logic ----------
BIN = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b}
CMP = {ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b, ast.Lt: lambda a, b: a < b,
       ast.LtE: lambda a, b: a <= b, ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b,
       ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
FUNCS = {n[2:] for n in dir(Ctx) if n.startswith("f_")}
PLAIN = {"min": min, "max": max, "abs": abs}


@lru_cache(maxsize=None)
def compile_when(text):
    """'{K:1.5}' declares parameter K with default 1.5. Returns (ast, {param: default})."""
    params = {}

    def sub(m):
        params[m.group(1)] = ast.literal_eval(m.group(2))
        return m.group(1)
    tree = ast.parse(re.sub(r"\{([A-Z][A-Z0-9_]*):([^}]+)\}", sub, text), mode="eval").body
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func.id if isinstance(n.func, ast.Name) else None
            if n.keywords or f not in FUNCS | set(PLAIN) | set(RATIOS) | set(DAILY) | {"results"}:
                raise ValueError(f"function not allowed: {f}")
        elif not isinstance(n, (ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.BinOp, ast.Add, ast.Sub,
                                ast.Mult, ast.Div, ast.Compare, ast.Name, ast.Load, ast.Constant, ast.Tuple, ast.cmpop)):
            raise ValueError(f"syntax not allowed: {type(n).__name__}")
    return tree, params


def ev(n, c, miss):
    """None means unknown. 'False and unknown' is False; 'True or unknown' is True; the rest stays unknown."""
    if isinstance(n, ast.BoolOp):
        stop = isinstance(n.op, ast.Or)
        unknown = False
        for v in n.values:
            r = ev(v, c, miss)
            if r is None:
                unknown = True
            elif bool(r) == stop:
                return stop
        return None if unknown else not stop
    if isinstance(n, ast.UnaryOp):
        r = ev(n.operand, c, miss)
        return None if r is None else (not r if isinstance(n.op, ast.Not) else -r)
    if isinstance(n, ast.Constant):
        return n.value
    try:
        if isinstance(n, ast.Name):
            return c.name(n.id)
        if isinstance(n, ast.Tuple):
            r = [ev(x, c, miss) for x in n.elts]
            return None if None in r else tuple(r)
        if isinstance(n, ast.BinOp):
            a, b = ev(n.left, c, miss), ev(n.right, c, miss)
            if a is None or b is None:
                return None
            r = c.div(a, b) if isinstance(n.op, ast.Div) else BIN[type(n.op)](a, b)
            return None if isinstance(r, float) and math.isnan(r) else r
        if isinstance(n, ast.Compare):
            a = ev(n.left, c, miss)
            for op, x in zip(n.ops, n.comparators):
                b = ev(x, c, miss)
                if a is None or b is None:
                    return None
                if not CMP[type(op)](a, b):
                    return False
                a = b
            return True
        if isinstance(n, ast.Call):
            f, args = n.func.id, [ev(x, c, miss) for x in n.args]
            if None in args:
                return None
            if f in PLAIN:
                return PLAIN[f](*args)
            return getattr(c, "f_" + f)(*args) if f in FUNCS else c.metric(f, *args)
    except Missing as e:
        miss.append(str(e))
    except (TypeError, ValueError) as e:
        miss.append(f"bad value: {e}")
    return None


def check(rule, world, ent):
    """-> (True | False | None, evidence, missing inputs)"""
    tree, params = compile_when(rule["when"])
    act = split_action(rule.get("action", ""))[0]
    # LAG skips the newest days in money decisions and their locks; alerts and data checks still look at yesterday
    lag = world.params["LAG"] if act in MONEY | {"SOFTEN", "BLOCK"} and rule.get("job") != "DATA" else 0
    c, miss = Ctx(world, ent, {**params, **world.params.get(rule["id"], {})}, lag), []
    return ev(tree, c, miss), c.seen, sorted(set(miss))


# ---------- decisions ----------
def _fmt(x):
    if isinstance(x, float):
        return "∞" if math.isinf(x) else f"{x:.4g}"
    return str(x)


def split_action(a):
    head, _, arg = a.partition(" ")
    return head.rstrip("!"), head.endswith("!"), arg.strip()


def load_rules(path=None):
    with open(path or os.path.join(HERE, "rules.json"), encoding="utf-8") as f:
        return json.load(f)["rules"]


def pick(rules, pack="starter"):
    if pack == "all":
        return rules
    want = {x.strip() for x in (pack if isinstance(pack, list) else str(pack).split(","))}
    out = [r for r in rules if r["id"] in want or r["job"] in want or (r.get("starter") and "starter" in want)]
    if not out:
        raise ValueError(f"no rules in pack {pack!r}")
    have = {r["id"] for r in out}  # protections always come along: a pack of stops without locks would be dangerous
    return out + [r for r in rules if r["id"] not in have and r["action"].split()[0] in ("BLOCK", "SOFTEN")]


def to_minor(amount, currency):
    return int(round(amount if currency in ZERO_DECIMAL else amount * 100))


def run(data, rules):
    """Evaluate the rules, resolve conflicts, return proposals. Nothing is applied."""
    w = World(data)
    P, fired, nodata, unchecked = w.params, [], {}, {}
    for e in w.ents.values():
        for r in rules:
            if e["level"] not in r["level"]:
                continue
            act, hard, arg = split_action(r["action"])
            st = e.get("status", "ACTIVE")
            if act in MONEY and any(a.get("status", "ACTIVE") != "ACTIVE" for a in w.ancestors(e)):
                continue
            if (act == "RESUME" and st != "PAUSED") or (act in MONEY - {"RESUME"} and st != "ACTIVE"):
                continue
            ok, seen, miss = check(r, w, e)
            if arg.startswith("@"):  # percent taken from a fact: 'DOWN @cbo_child_paused_share'
                fact = arg[1:].split()[0]
                try:
                    share = float(e[fact])
                except (KeyError, TypeError, ValueError):
                    share = None
                ok = ok if share is not None or ok is False else None
                arg = f"{100 * share:.0f} {arg[1:].partition(' ')[2]}".strip() if share is not None else ""
                miss = miss or ([fact] if share is None else [])
            if ok is None:
                if act in ("BLOCK", "SOFTEN") and r.get("starter"):
                    unchecked.setdefault(str(e["id"]), {})[r["id"]] = miss
                for m in miss:
                    nodata.setdefault(re.sub(r"^day .*", "missing day", m), set()).add(r["id"])
            elif ok:
                fired.append(dict(entity=str(e["id"]), name=e.get("name"), level=e["level"], rule=r["id"], title=r["title"],
                                  act=act, hard=hard, arg=arg, job=r["job"],
                                  structural=r["action"].partition(" ")[2].startswith("@") or "cbo_leader_pausing" in r["when"],  # the cut follows a stopped child
                                  priced=bool(re.search(r"CPA|TROAS|sure_", r["when"])), evidence={k: _fmt(v) for k, v in seen.items()}, undo=r["undo"]))
    # 1. gates: a block on a parent also covers its children
    gates = {}
    for f in fired:
        if f["act"] == "BLOCK":  # a block raised by the automation itself (level system) covers everything
            gates.setdefault("*" if f["level"] == "system" else f["entity"], []).extend((k, f["rule"], f["job"]) for k in f["arg"].split()[0].split(","))
    soft = {f["entity"]: f["rule"] for f in fired if f["act"] == "SOFTEN"}

    def burning(e):
        return check({"id": "", "when": "sure_bad(7, 2.5)", "action": "PAUSE", "job": ""}, w, e)[0] is True

    def gate(e, kinds, act=""):
        for x in ["*", str(e["id"]), *(str(a["id"]) for a in w.ancestors(e))]:
            # good numbers of a campaign say nothing about a weak ad set in it, so its kill/cut shield is its own only
            own = x in ("*", str(e["id"])) or w.ents[x]["level"] in ("account", "segment")
            for k, rid, job in gates.get(x, []):
                if act == "RESUME" and job in ("SCALE", "PACE"):
                    continue  # timing of raises has nothing to do with switching an object back on
                if job == "SEAS" and k == "kill" and burning(e):
                    continue  # an expensive market does not excuse an object far above target
                if k in kinds and (own or k not in ("kill", "cut") and not (k == "raise" and job == "SCALE")):
                    return f"{rid} ({k})"
    proposals, held, info = [], [], []
    by = {}
    for f in fired:
        if f["act"] in MONEY:
            by.setdefault(f["entity"], []).append(f)
        elif f["act"] not in ("BLOCK", "SOFTEN"):
            kinds = {"LAUNCH": {"all", "launch"}, "DUP": {"all", "launch"}, "REFRESH": {"all", "launch"}, "SHIFT": {"all", "raise", "edit"}}
            g = gate(w.ents[f["entity"]], kinds[f["act"]]) if f["act"] in kinds else None
            (held if g else info).append({**f, **({"held_by": g} if g else {})})

    def pct(f):
        m = re.match(r"[\d.]+", f["arg"])
        return float(m.group()) if m else 0
    order = {"ROLLBACK": 1, "PAUSE": 2, "SET": 3, "DOWN": 3, "BID-": 4, "RESUME": 5, "UP": 6, "BID+": 7}
    for eid, fs in by.items():
        e, alive = w.ents[eid], []
        change = [_dt(e[k]) for k in ("last_budget_change_at", "last_budget_up_at", "last_budget_down_at") if e.get(k)]
        cur = next((x[k] for x in (e, *w.ancestors(e)) for k in ("currency", "account_currency") if x.get(k)), P["CURRENCY"])
        for f in fs:
            a, why = f["act"], None
            if cur != P["CURRENCY"] and "TCPA" not in (e.get("params") or {}) and (f["priced"] or a not in ("PAUSE", "RESUME")):
                why = f"money here is in {cur}, the target is in {P['CURRENCY']}: convert or give this object its own TCPA"
            if a == "PAUSE" and not f["hard"] and eid in soft and not burning(e):
                if (e.get("daily_budget") or 0) > (P["MIN_BUDGET"] or 0):
                    f = {**f, "act": "DOWN", "arg": "20", "softened_by": soft[eid]}
                    a = "DOWN"
                else:  # there is no budget to cut, and silence would let it burn
                    f = {**f, "needs_human": f"{soft[eid]} asks for a cut instead of a stop, but there is no own budget left to cut"}
            if why:
                pass
            elif a == "PAUSE":
                why = gate(e, {"all"} if f["hard"] else {"all", "kill"})
            elif a in ("DOWN", "SET", "BID-"):
                why = gate(e, {"all", "edit"} if f["structural"] else {"all", "cut", "edit"})
            elif a in ("UP", "BID+", "RESUME"):
                why = gate(e, {"all", "raise", "edit"}, a)
            elif a == "ROLLBACK":
                why = gate(e, {"all", "edit"})
                if not why and e.get("last_budget_down_at") and e.get("last_budget_up_at") and _dt(e["last_budget_down_at"]) >= _dt(e["last_budget_up_at"]):
                    why = "the raise was already undone or followed by a cut"
            if not why and a in ("UP", "DOWN", "SET", "BID+", "BID-") and change:
                h = (w.now - max(change)).total_seconds() / 3600
                lim = P["COOLDOWN_UP_H"] if a in ("UP", "BID+") else P["COOLDOWN_DOWN_H"]
                if h < lim:
                    why = f"cooldown: {h:.0f} h of {lim} h"
            if not why and a in ("UP", "DOWN", "SET") and not e.get("daily_budget"):
                why = "no own daily_budget here: decide on the level that holds the budget"
            if why:
                held.append({**f, "held_by": why})
            else:
                alive.append(f)
        if not alive:
            continue
        # 2. one money action per entity: hard stop > undo a recent raise > stop > cut > raise; biggest cut, smallest raise
        alive.sort(key=lambda f: (0 if f["hard"] else order[f["act"]], -pct(f) if f["act"] in ("DOWN", "BID-") else pct(f)))
        best = dict(alive[0])
        best["also"] = [f["rule"] for f in alive[1:]]
        for f in alive[1:]:
            if order[f["act"]] >= 5 and order[best["act"]] < 5:
                held.append({**f, "held_by": f"{best['rule']} is stronger"})
        # 3. size limits
        b = e.get("daily_budget")
        if best["act"] in ("UP", "DOWN", "SET"):
            if best["act"] == "UP":
                new = b * (1 + min(pct(best), P["MAX_UP_PCT"]) / 100)
            elif best["act"] == "DOWN":
                new = b * (1 - min(pct(best), P["MAX_DOWN_PCT"]) / 100)
            else:
                new = pct(best)
            if P["MAX_BUDGET"] is not None and new > b:
                new = max(b, min(new, P["MAX_BUDGET"]))
            if P["MIN_BUDGET"] is not None and new < b and new < P["MIN_BUDGET"]:
                new = min(b, P["MIN_BUDGET"])
                best["note"] = "budget floor reached: next step is a stop, decide by hand"
            if abs(new - b) < 0.005:
                held.append({**best, "held_by": "budget limit: nothing left to change"})
                continue
            if best["act"] == "UP" and not change:
                best["needs_human"] = "date of the last budget change is unknown: check that it was more than 3 days ago"
            best.update(budget_from=b, budget_to=round(new, 2), currency=cur,
                        api_hint={"object": eid, "daily_budget": to_minor(new, cur)})
        elif best["act"] in ("PAUSE", "RESUME"):
            if e["level"] in ("campaign", "adset", "ad"):
                best["api_hint"] = {"object": eid, "status": "PAUSED" if best["act"] == "PAUSE" else "ACTIVE"}
        proposals.append(best)
    # 4. a stopped parent makes child actions pointless
    stop = {p["entity"] for p in proposals if p["act"] == "PAUSE"}
    for p in list(proposals):
        up = [str(a["id"]) for a in w.ancestors(w.ents[p["entity"]]) if str(a["id"]) in stop]
        if up:
            proposals.remove(p)
            held.append({**p, "held_by": f"parent {up[0]} is being stopped"})
        elif p["act"] in ("UP", "DOWN") and not p["structural"] and any(str(a["id"]) == p["entity"] for x in stop for a in w.ancestors(w.ents[x])):
            proposals.remove(p)
            held.append({**p, "held_by": "objects inside are being stopped in this run: look at the total again afterwards"})
    # 5. blast radius: never stop more than MAX_PAUSE_SHARE of yesterday's spend in one run; never empty a parent
    def y(e):  # newest closed day that has a row
        return next((r.get("spend") or 0 for r in (e["_days"].get(w.today - dt.timedelta(days=i)) for i in range(1, 8)) if r), 0)
    total = max([sum(y(e) for e in w.ents.values() if e["level"] == lvl) for lvl in ("campaign", "adset", "ad")])
    used = 0  # children of a stopped parent are already gone, so nothing is counted twice
    for p in sorted((p for p in proposals if p["act"] == "PAUSE"), key=lambda p: (not p["hard"], -y(w.ents[p["entity"]]))):
        s = y(w.ents[p["entity"]])
        if total and used + s > P["MAX_PAUSE_SHARE"] * total:
            p["needs_human"] = "; ".join(filter(None, [p.get("needs_human"), f"stops would exceed {P['MAX_PAUSE_SHARE']:.0%} of yesterday's spend"]))
        elif not total:
            p["needs_human"] = p.get("needs_human") or "no recent spend in the data: the size of this stop is unknown"
        else:
            used += s
        last3 = [w.ents[p["entity"]]["_days"].get(w.today - dt.timedelta(days=i)) for i in (1, 2, 3)]
        if all(last3) and not any(r.get("spend") for r in last3):
            p["note"] = "no spend in the last 3 days: this stop saves nothing right now"
    for pid, kids in w.kids.items():
        live = [k for k in kids if w.ents[k].get("status", "ACTIVE") == "ACTIVE"]
        ps = [p for p in proposals if p["act"] == "PAUSE" and p["entity"] in live]
        if ps and len(ps) == len(live) and w.ents.get(pid, {}).get("level") in ("campaign", "adset"):
            for p in ps:
                p["needs_human"] = (p["needs_human"] + "; " if p.get("needs_human") else "") + f"would leave {pid} without a live {p['level']}"
    for x in (*fired, *info, *held, *proposals):
        for k in ("job", "structural", "priced"):
            x.pop(k, None)
    rank = {"PAUSE": 0, "ROLLBACK": 1, "DOWN": 2, "SET": 2}
    proposals.sort(key=lambda p: (not p["hard"], rank.get(p["act"], 3), -y(w.ents[p["entity"]])))
    for p in proposals:  # protections nobody could check for this object, with the inputs they lack
        ids = [p["entity"], *(str(a["id"]) for a in w.ancestors(w.ents[p["entity"]]))]
        u = {k: v for i in ids for k, v in unchecked.get(i, {}).items()}
        if u:
            p["unchecked_protections"] = u
    return dict(mode="proposal only", proposals=proposals, gates=[f for f in fired if f["act"] in ("BLOCK", "SOFTEN")],
                info=info, held=held, checked=dict(entities=len(w.ents), rules=len(rules)),
                no_data={k: len(v) for k, v in sorted(nodata.items(), key=lambda x: -len(x[1]))[:25]})


def coverage(data, rules):
    w, ok, lack = World(data), set(), {}
    levels = {e["level"] for e in w.ents.values()}
    for r in rules:
        for e in w.ents.values():
            if e["level"] in r["level"]:
                v, _, miss = check(r, w, e)
                if v is not None:
                    ok.add(r["id"])
                    lack.pop(r["id"], None)
                    break
                lack.setdefault(r["id"], set()).update(miss)
    need = {}
    for rid, ms in lack.items():
        for m in ms:
            if not m.startswith("day "):
                need.setdefault(m, []).append(rid)
    return dict(levels=sorted(levels), can_run=len(ok), total=len(rules),
                add_next=[dict(input=k, unlocks_up_to=len(v), examples=v[:3]) for k, v in
                          sorted(need.items(), key=lambda x: -len(x[1]))[:20]])


def search(rules, q="", job=None, level=None, starter=None, limit=20):
    ws = [x[:5] for x in re.findall(r"\w+", (q or "").lower()) if len(x) > 1]
    out = []
    for r in rules:
        if (job and r["job"] != job.upper()) or (level and level not in r["level"]) or (starter and not r.get("starter")):
            continue
        hay = " ".join((r["id"], r["title"], r["job_name"], r["when"], r["action"], r["when_text"])).lower()
        s = sum(3 * (x in r["title"].lower()) + (x in hay) for x in ws)
        if s or not ws:
            out.append((s, r))
    out.sort(key=lambda x: -x[0])
    return [dict(id=r["id"], title=r["title"], level=r["level"], action=r["action"], starter=bool(r.get("starter")))
            for _, r in out[:limit]]


# ---------- MCP over stdio ----------
_obj = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}
_s = {"type": "string"}
_data = {"type": "object", "description": "{now, today, zero_fill, params:{TCPA,TROAS,KPI,...}, entities:[{id,level,parent,status,daily_budget,days:[{date,spend,...}]}]}. See ad_rules_schema."}
TOOLS = [
    ("ad_rules_search", "Find ad automation rules by words, job or level.", _obj({"query": _s, "job": _s, "level": _s, "starter": {"type": "boolean"}, "limit": {"type": "integer"}})),
    ("ad_rules_get", "Full text of one rule by id.", _obj({"id": _s}, ["id"])),
    ("ad_rules_jobs", "List the jobs (sections) with rule counts.", _obj({})),
    ("ad_rules_schema", "Input format: daily metrics, facts, functions, global parameters.", _obj({})),
    ("ad_rules_evaluate", "Run rules on ad data. Returns proposals only; never writes to an ad account. pack: starter (default), all, or job codes / rule ids separated by commas.", _obj({"data": _data, "pack": _s}, ["data"])),
    ("ad_rules_coverage", "Which rules this data can feed and which inputs to add next.", _obj({"data": _data}, ["data"])),
]


def schema(rules):
    facts = {}
    for r in rules:
        for f in r["inputs"]:
            facts.setdefault(f, []).append(r["id"])
    return dict(daily=DAILY, ratios=list(RATIOS), functions=sorted(FUNCS), global_params=GLOBAL,
                facts={k: v[:3] for k, v in sorted(facts.items()) if k not in DAILY and k not in RATIOS},
                note="Set zero_fill=true when the source omits days without delivery (Meta Insights does) and send the account row too. "
                     "today = the current date in the ad account's time zone. Give the raw daily numbers; ratios are computed. A missing input makes a rule answer 'no data', it never fires on it.")


def call(name, a, rules):
    if name == "ad_rules_search":
        return search(rules, a.get("query", ""), a.get("job"), a.get("level"), a.get("starter"), a.get("limit") or 20)
    if name == "ad_rules_get":
        r = [r for r in rules if r["id"] == a["id"].upper()]
        if not r:
            raise ValueError(f"no rule {a['id']}")
        return r[0]
    if name == "ad_rules_jobs":
        c = {}
        for r in rules:
            c.setdefault((r["job"], r["job_name"]), []).append(r)
        return [dict(job=k[0], name=k[1], rules=len(v), starter=sum(bool(r.get("starter")) for r in v)) for k, v in c.items()]
    if name == "ad_rules_schema":
        return schema(rules)
    if name == "ad_rules_evaluate":
        return run(a["data"], pick(rules, a.get("pack") or "starter"))
    if name == "ad_rules_coverage":
        return coverage(a["data"], rules)
    raise ValueError(f"unknown tool {name}")


def _clean(x):
    if isinstance(x, float) and not math.isfinite(x):
        return str(x)
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    return [_clean(v) for v in x] if isinstance(x, (list, tuple, set)) else x


def dumps(x, **k):
    return json.dumps(_clean(x), ensure_ascii=False, default=str, **k)


def mcp(rules):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            q = json.loads(line)
        except (ValueError, RecursionError):
            print(dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}), flush=True)
            continue
        if not isinstance(q, dict) or "id" not in q:
            continue  # notification
        m, p, res, err = q.get("method"), q.get("params"), None, None
        p = p if isinstance(p, dict) else {}
        if m == "initialize":
            res = {"protocolVersion": p.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "ad-automation-rules", "version": "1.0.0"}}
        elif m == "ping":
            res = {}
        elif m == "tools/list":
            res = {"tools": [dict(name=n, description=d, inputSchema=s, annotations={"readOnlyHint": True}) for n, d, s in TOOLS]}
        elif m == "tools/call":
            try:
                args = p.get("arguments")
                res = {"content": [{"type": "text", "text": dumps(call(p.get("name"), args if isinstance(args, dict) else {}, rules))}]}
            except Exception as e:  # a tool error goes back to the model, the server stays up
                res = {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}
        else:
            err = {"code": -32601, "message": f"unknown method {m}"}
        print(dumps({"jsonrpc": "2.0", "id": q["id"], **({"error": err} if err else {"result": res})}), flush=True)


def main(a):
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to another encoding
    if not a or a[0] in ("-h", "--help") or (a[0] in ("run", "coverage", "get") and len(a) < 2):
        return print(__doc__)
    opt = {a[i][2:]: a[i + 1] for i in range(len(a) - 1) if a[i].startswith("--")}
    pos = [x for i, x in enumerate(a[1:], 1) if not x.startswith("--") and not a[i - 1].startswith("--")]
    rules = load_rules(opt.get("rules"))
    if a[0] == "mcp":
        return mcp(rules)
    if a[0] == "search":
        return [print(f"{r['id']:<10} {'*' if r['starter'] else ' '} {'/'.join(r['level']):<16} {r['action'][:28]:<28} {r['title']}")
                for r in search(rules, " ".join(pos), opt.get("job"), opt.get("level"), limit=int(opt.get("limit", 20)))]
    if a[0] == "get":
        return print(dumps(call("ad_rules_get", {"id": pos[0]}, rules), indent=1))
    if a[0] in ("run", "coverage"):
        with open(pos[0], encoding="utf-8") as f:
            data = json.load(f)
        if opt.get("params"):
            with open(opt["params"], encoding="utf-8") as f:
                data["params"] = {**(data.get("params") or {}), **json.load(f)}
        return print(dumps(run(data, pick(rules, opt.get("pack", "starter"))) if a[0] == "run" else coverage(data, rules), indent=1))
    if a[0] in ("jobs", "schema"):
        return print(dumps(call("ad_rules_" + a[0], {}, rules), indent=1))
    raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
