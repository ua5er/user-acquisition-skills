"""Every rule must (1) fire on some input, (2) stay silent on another, (3) answer 'no data' on an empty entity.
Random search over inputs, fixed seed. python3 tests/test_rules.py"""
import ast, datetime as dt, os, random, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import adrules as A
from multiprocessing import Pool
NOW = dt.datetime(2026, 3, 18, 12, tzinfo=dt.timezone.utc)
RULES = A.load_rules()
FN = A.FUNCS | set(A.PLAIN) | set(A.RATIOS) | set(A.DAILY) | {"results"}


def kinds(rule):
    """Guess the type of each fact from how the rule uses it."""
    tree, P = A.compile_when(rule["when"])
    k, consts = {}, [v for v in P.values() if isinstance(v, (int, float))]
    funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and id(n) not in funcs and n.id.islower():
            k.setdefault(n.id, ("num", None))
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            consts.append(n.value)
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and n.func.id in ("hrs", "until"):
            for x in n.args:
                k[x.id] = (n.func.id, None)
        if isinstance(n, ast.Compare):
            side = [n.left, *n.comparators]
            names = [x.id for x in side if isinstance(x, ast.Name) and x.id.islower()]
            vals = [c.value for x in side for c in ast.walk(x) if isinstance(c, ast.Constant)]
            for m in names:
                if any(isinstance(v, bool) for v in vals):
                    k[m] = ("bool", None)
                elif any(isinstance(v, str) for v in vals):
                    k[m] = ("str", [v for v in vals if isinstance(v, str)] + ["OTHER"])
            if isinstance(n.ops[0], (ast.Eq, ast.NotEq)) and len(names) == 2:
                for m in names:
                    k[m] = ("str", ["a", "b"])
            if isinstance(n.ops[0], (ast.In, ast.NotIn)) and isinstance(n.comparators[0], ast.Name):
                k[n.comparators[0].id] = ("list", [n.left.value])
        for v in (n.values if isinstance(n, ast.BoolOp) else [n.operand] if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not) else []):
            if isinstance(v, ast.Name):
                k[v.id] = ("bool", None)
    if isinstance(tree, ast.Name):
        k[tree.id] = ("bool", None)
    return k, consts


def world(rule, k, consts, rnd):
    f = {}
    scale = rnd.choice([0.1, 1, 1, 20, 200])
    for name, (t, opts) in k.items():
        c = rnd.choice(consts or [1])
        if t == "num":
            f[name] = rnd.choice([0, 1, 2, 5, c, c * 1.01, c * 0.99, c + 1, max(0, c - 1), rnd.uniform(0, 2), rnd.uniform(-1, 1), 10 ** rnd.uniform(-2, 5), scale * rnd.uniform(0, 3)])
        elif t == "bool":
            f[name] = rnd.random() < 0.5
        elif t == "str":
            f[name] = rnd.choice(opts)
        elif t == "list":
            f[name] = rnd.choice([opts, ["other"]])
        elif t == "hrs":
            f[name] = (NOW - dt.timedelta(hours=rnd.choice([1, c + 1, max(0, c - 1), rnd.uniform(0, 300), rnd.uniform(0, 3000)]))).isoformat()
        elif t == "until":
            f[name] = (NOW.date() + dt.timedelta(days=int(rnd.choice([-1, 0, 1, c, rnd.randint(-10, 120)])))).isoformat()
    ents = []

    def days(n, size, zero):
        out, cuts = [], sorted(rnd.sample(range(1, 40), 3))
        lv = [{m: rnd.uniform(0.3, 1.8) for m in A.DAILY} for _ in range(4)]
        base = dict(spend=100 * size, impressions=20000 * size, reach=15000 * size, clicks=400 * size, lpv=300 * size, installs=120 * size,
                    signups=80 * size, leads=60 * size, trials=30 * size, atc=60 * size, checkouts=30 * size, purchases=5 * size, revenue=100 * size)
        tr = rnd.choice([0, 0, 0.04, -0.04])
        gone = set(rnd.choices(range(1, 28), k=rnd.choice([1, 3, 6]))) if rnd.random() < 0.15 else ()
        for i in range(n, 0, -1):
            j = sum(i > c for c in cuts)
            r = {m: base.get(m, 20 * size) * lv[j][m] * rnd.choice([1, 1, rnd.uniform(0.8, 1.2)]) for m in A.DAILY}
            r["spend"] *= 1 + tr * (20 - min(i, 20))
            for m in A.DAILY:
                if m not in ("spend", "revenue") and not m.startswith("rev"):
                    r[m] = round(r[m])
            for m, z in zero.items():
                if i <= z:
                    r[m] = 0
            if i not in gone:
                out.append({"date": (NOW.date() - dt.timedelta(days=i)).isoformat(), **r})
        return out
    age = rnd.choice([1, 2, 3, 5, 8, 12, 16, 25, 45, 70])
    zero = {}
    if rnd.random() < 0.5:
        for m in rnd.sample(["purchases", "purchases2", "impressions", "clicks", "revenue", "installs", "spend"], rnd.choice([1, 1, 2, 4])):
            zero[m] = rnd.choice([1, 2, 5, 14, 70])
    lv = rnd.choice(rule["level"])
    size = 10 ** rnd.uniform(-1, 1.5)
    me = dict(id="me", level=lv, status=rnd.choice(["ACTIVE", "ACTIVE", "PAUSED"]), parent="p", daily_budget=100 * size * rnd.uniform(0.6, 3), days=days(age, size, zero))
    if "status" in f and k["status"][0] == "str":
        me["status"] = f.pop("status")
    if rnd.random() < 0.1 and len(me["days"]) > 1:
            me["days"][-1] = {**me["days"][-2], "date": me["days"][-1]["date"]}
    me.update({a: b for a, b in f.items() if a != "daily_budget"})
    if "daily_budget_live" in f and rnd.random() < 0.5:
        me["daily_budget_live"] = me["daily_budget"]
    ents.append(me)
    for i in range(rnd.choice([0, 2, 3])):
        ents.append(dict(id=f"s{i}", level=lv, parent="p", days=days(age, size * rnd.uniform(0.1, 2), {})))
    ents.append(dict(id="p", level=A.LEVEL_UP.get(lv, "account") if lv != "account" else "business", parent="acc", days=days(age, size * 4, {})))
    ents.append(dict(id="acc", level="account", days=days(max(age, 30), size * 20, {})))
    if ents[-2]["level"] == "account":
        ents.pop()
    P = dict(TCPA=20 * rnd.choice([0.3, 1, 1, 3]), TROAS=rnd.choice([0.5, 1, 2]), MIN_BUDGET=rnd.choice([5, 100, 1000]))
    return dict(now=NOW.isoformat(), params=P, entities=ents)


def one(rule):
    rnd = random.Random(rule["id"])
    k, consts = kinds(rule)
    yes = no = None
    err = []
    for i in range(30000):
        try:
            d = world(rule, k, consts, rnd)
            w = A.World(d)
            r, _, miss = A.check(rule, w, w.ents["me"])
        except Exception as e:
            err.append(repr(e)); break
        if any("bad value" in m for m in miss):
            err.append(str(miss)); break
        yes = yes or (r is True and i + 1)
        no = no or (r is False and i + 1)
        if yes and no:
            break
    w = A.World(dict(now=NOW.isoformat(), params=dict(TCPA=20, TROAS=1), entities=[dict(id="x", level=rule["level"][0])]))
    empty = A.check(rule, w, w.ents["x"])[0]
    return rule["id"], bool(yes), bool(no), empty is None, err[:1]


if __name__ == "__main__":
    with Pool() as p:
        res = p.map(one, RULES, chunksize=5)
    bad = [r for r in res if not (r[1] and r[2] and r[3]) or r[4]]
    for r in bad:
        print("FAIL", r, next(x["when"] for x in RULES if x["id"] == r[0]))
    print(f"{len(res) - len(bad)} of {len(res)} rules fire, stay silent and refuse empty data")
    sys.exit(bool(bad))
