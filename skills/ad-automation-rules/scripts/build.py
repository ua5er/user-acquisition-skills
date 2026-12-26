#!/usr/bin/env python3
"""src/*.txt -> rules.json and ../references/catalog.csv. Line: levels|title|when|action|note. '+' = variant of the rule above, '*' = starter."""
import ast, csv, glob, json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import adrules as A
HERE = os.path.dirname(os.path.abspath(__file__))
LV = dict(A="account", C="campaign", S="adset", D="ad", K="creative", G="segment", T="test", X="system")
ORDER = ("DATA TRACK ACCT MOD LOCK SEAS KILL SAVE CUT BID SCALE PACE GOAL VALUE SUBS SHOP LEAD FRESH SCORE TESTQ TESTE LAUNCH RELAUNCH "
         "GEO AUD CROSS ALMONEY ALDELIV NOISE REPORT WATCH SAFE HAND SELF").split()
NOT_STARTER = {"SUBS", "SHOP", "LEAD", "GEO", "TESTQ", "NOISE", "REPORT", "WATCH", "SAFE", "HAND", "SELF", "GOAL", "LAUNCH",
               "Expensive weekday repeats within expected index", "Three raises in a row and marginal CPA 30% over average: copy to a new audience",
               "Results matured: paused object hit break-even"}  # need inputs a new user does not have yet
KIND = {  # action: (risk, undo)
 "PAUSE": ("medium", "turn it back on; learning may restart"), "RESUME": ("medium", "pause it again"),
 "UP": ("medium", "restore the previous budget from the log"), "DOWN": ("low", "restore the previous budget from the log"),
 "SET": ("medium", "restore the previous budget from the log"), "BID+": ("medium", "restore the previous bid"),
 "BID-": ("medium", "restore the previous bid"), "ROLLBACK": ("low", "redo the reverted change"),
 "SHIFT": ("medium", "restore both budgets"), "LAUNCH": ("medium", "pause the new object"),
 "DUP": ("medium", "pause the copy"), "REFRESH": ("medium", "pause the new ads, keep the old ones"),
 "BLOCK": ("low", "lift the block"), "SOFTEN": ("low", "remove the protection"), "SHADOW": ("low", "make the rule live again"),
 "CONFIG": ("medium", "restore the previous setting")}
LAB = {"cpa": "cost per result", "roas": "ROAS", "spend": "spend", "results": "results", "cpm": "CPM",
 "ctr": "CTR", "cpc": "CPC", "cvr": "click to result rate", "impressions": "impressions", "clicks": "clicks",
 "revenue": "revenue", "purchases": "purchases", "installs": "installs", "trials": "trials", "aov": "average order value",
 "util": "share of budget spent", "lpv": "landing page views", "signups": "signups", "leads": "leads", "atc": "adds to cart",
 "checkouts": "checkouts", "hook": "3-second view rate", "hold": "hold rate", "refunds": "refunds", "refund_amount": "refund amount",
 "spend2": "spend in source 2", "purchases2": "purchases in source 2", "trials2": "trials in source 2", "revenue2": "revenue in source 2", "installs2": "installs in source 2",
 "events_sent": "events sent", "events_matched": "events matched"}
GL = {"LAG": "lag days", "TCPA": "target cost", "TROAS": "target ROAS", "BE_CPA": "break-even cost", "MATURE": "days to mature", "MIN_BUDGET": "minimum budget"}
OPS = {ast.Gt: ">", ast.GtE: ">=", ast.Lt: "<", ast.LtE: "<=", ast.Eq: "=", ast.NotEq: "!=", ast.In: "in", ast.NotIn: "not in",
       ast.Add: "+", ast.Sub: "-", ast.Mult: "x", ast.Div: "/"}


def say(n, P):
    s = lambda x: say(x, P)
    if isinstance(n, ast.BoolOp):
        return (" AND " if isinstance(n.op, ast.And) else " OR ").join(f"({s(v)})" if isinstance(v, ast.BoolOp) else s(v) for v in n.values)
    if isinstance(n, ast.UnaryOp):
        return f"NOT ({s(n.operand)})" if isinstance(n.op, ast.Not) else "-" + s(n.operand)
    if isinstance(n, ast.Constant):
        return {True: "yes", False: "no"}.get(n.value, str(n.value)) if isinstance(n.value, bool) else f'"{n.value}"' if isinstance(n.value, str) else f"{n.value:g}"
    if isinstance(n, ast.Name):
        return f"{P[n.id]:g}" if n.id in P else GL.get(n.id, n.id)
    if isinstance(n, ast.Tuple):
        return ", ".join(map(s, n.elts))
    if isinstance(n, ast.BinOp):
        w = lambda x: f"({s(x)})" if isinstance(x, ast.BinOp) and isinstance(x.op, (ast.Add, ast.Sub)) and isinstance(n.op, (ast.Mult, ast.Div)) else s(x)
        return f"{w(n.left)} {OPS[type(n.op)]} {w(n.right)}"
    if isinstance(n, ast.Compare):
        out = s(n.left)
        for o, c in zip(n.ops, n.comparators):
            out += f" {OPS[type(o)]} {s(c)}"
        return out
    f, a = n.func.id, n.args
    v = [s(x) for x in a]
    L = lambda x: LAB.get(x.strip('"'), x.strip('"'))
    win = lambda i: (f" over {v[i]}d" if len(v) > i else " yesterday") + (f" (shifted back {v[i+1]}d)" if len(v) > i + 1 else "")
    if f in A.RATIOS or f in A.DAILY or f in ("results", "util"):
        return L(f) + win(0)
    k = lambda: "" if len(v) < 2 or v[1] == "1" else f"{v[1]} x "
    return {"sure_bad": lambda: f"even the best-case cost per result{win(0).split(' (')[0]} is above {k()}target",
            "sure_good": lambda: f"even the worst-case cost per result{win(0).split(' (')[0]} is within {k()}target",
            "chg": lambda: f"change of [{v[0]} vs {v[1]}]", "r": lambda: f"{L(v[0])} / {L(v[1])}{win(2)}",
            "streak": lambda: f"days in a row with {L(v[0])} {v[1].strip('"')} {v[2]}", "age": lambda: "days with spend", "lived": lambda: "lifetime",
            "gaps": lambda: f"missing days over {v[0]}d", "hrs": lambda: f"hours since {v[0]}", "until": lambda: f"days until {v[0]}",
            "roasd": lambda: f"cohort D{v[0]} ROAS over {v[1]}d", "med": lambda: f"median {L(v[0])}{win(1)}",
            "mx": lambda: f"max {L(v[0])}{win(1)}", "mn": lambda: f"min {L(v[0])}{win(1)}", "cv": lambda: f"variation of {L(v[0])}{win(1)}",
            "trend": lambda: f"daily slope of {L(v[0])}{win(1)}", "cpa_ex_worst": lambda: f"cost per result over {v[0]}d without the worst day",
            "up": lambda: f"{L(v[1])}{win(2)} of the parent ({v[0].strip('"')})", "peer_med": lambda: f"sibling median {L(v[0])}{win(1)}",
            "share": lambda: f"share of parent spend over {v[0] if v else 7}d", "siblings": lambda: "live siblings",
            "max": lambda: f"larger of ({', '.join(v)})", "min": lambda: f"smaller of ({', '.join(v)})", "abs": lambda: f"|{v[0]}|"}[f]()


def build():
    rules, job, jn, cnt, parent = [], None, None, {}, None
    for fn in sorted(glob.glob(HERE + "/src/*.txt")):
        for i, line in enumerate(open(fn, encoding="utf-8"), 1):
            line = line.rstrip("\n")
            if not line.strip():
                continue
            if line.startswith("## "):
                job, jn = [x.strip() for x in line[3:].split("|")]
                parent = None
                continue
            p = line.split("|")
            if len(p) != 5:
                # abs() has no pipes, so any other count is a typo
                raise SystemExit(f"{fn}:{i}: {len(p)} fields: {line[:90]}")
            lv, title, when, action, note = [x.strip() for x in p]
            flags = re.match(r"^[*+]*", lv).group()
            lv = lv.lstrip("*+")
            rid = f"tmp{len(rules)}"
            try:
                tree, params = A.compile_when(when)
            except Exception as e:
                raise SystemExit(f"{fn}:{i}: {e}: {when}")
            for m in re.finditer(r"\{([A-Z_]+):([^}]+)\}", action):  # parameters inside an action
                params = {**params, m.group(1): ast.literal_eval(m.group(2))}
            action = re.sub(r"\{([A-Z_]+):([^}]+)\}", lambda m: m.group(2), action)
            act, hard, arg = A.split_action(action)
            inputs = set()
            for n in ast.walk(tree):
                if isinstance(n, ast.Call):
                    f = n.func.id
                    if f in A.RATIOS:
                        inputs |= set(A.RATIOS[f][:2])
                    elif f in A.DAILY or f == "results":
                        inputs.add(f)
                    elif f.startswith("sure") or f == "cpa_ex_worst":
                        inputs |= {"spend", "results"}
                    elif f == "util":
                        inputs |= {"spend", "daily_budget"}
                    elif f in ("age", "share"):
                        inputs.add("spend")
                    for x in n.args:
                        if isinstance(x, ast.Constant) and isinstance(x.value, str):
                            inputs |= set(A.RATIOS[x.value][:2]) if x.value in A.RATIOS else {x.value} if x.value in A.DAILY + ["results"] else set()
                    if f == "roasd":
                        inputs |= {"spend", f"rev_d{n.args[0].value}"}
                elif isinstance(n, ast.Name) and n.id.islower() and n.id not in A.FUNCS | set(A.PLAIN) | set(A.RATIOS) | set(A.DAILY) | {"results"}:
                    inputs.add(n.id)
            risk, undo = KIND.get(act, ("low", "changes nothing in the ad account"))
            r = dict(id=rid, job=job, job_name=jn, level=[LV[c] for c in lv], title=title, when=when, when_text=say(tree, params), action=action,
                     params=params, inputs=sorted(inputs), risk="high" if hard else risk, undo=undo, starter="*" in flags and job not in NOT_STARTER and title not in NOT_STARTER, star="*" in flags,
                     variant_of=parent if "+" in flags else None, note=note)
            if "+" not in flags:
                parent = rid
            elif parent is None:
                raise SystemExit(f"{fn}:{i}: variant without parent")
            rules.append(r)
    # order: job, then starter families first, then file order; a variant always follows its parent
    kids = {}
    for r in rules:
        kids.setdefault(r["variant_of"] or r["id"], []).append(r)
    fam = sorted(kids.values(), key=lambda f: (ORDER.index(f[0]["job"]), not any(r["star"] for r in f)))
    out, new = [], {}
    for f in fam:
        for r in f:
            cnt[r["job"]] = cnt.get(r["job"], 0) + 1
            r["id"] = new.setdefault(r["id"], f"{r['job']}-{cnt[r['job']]:03d}")
            out.append(r)
    for r in out:
        r["variant_of"] = new.get(r["variant_of"])
        del r["star"]
    return out


if __name__ == "__main__":
    R = build()
    ids = {}
    for r in R:
        k = (r["title"], tuple(r["level"]))
        if k in ids: print("DUP TITLE", r["id"], ids[k], r["title"])
        ids[k] = r["id"]
    seen = {}
    for r in R:
        k = (re.sub(r"\{[A-Z_0-9]+:", "{", r["when"]), tuple(r["level"]), r["action"].split()[0])
        if k in seen: print("DUP WHEN", r["id"], seen[k], r["when"])
        seen[k] = r["id"]
    json.dump(dict(name="ad-automation-rules", version="1.0.0", rules=R), open(HERE + "/rules.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    head = ["id", "job", "title", "level", "when it fires", "proposed action", "default thresholds", "inputs", "risk", "undo", "starter", "variant of", "note", "condition"]
    with open(HERE + "/../references/catalog.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(head)
        for r in R:
            w.writerow([r["id"], r["job_name"], r["title"], ", ".join(r["level"]), r["when_text"], r["action"], ", ".join(f"{k}={v}" for k, v in r["params"].items()),
                        ", ".join(r["inputs"]), r["risk"], r["undo"], "yes" if r["starter"] else "", r["variant_of"] or "", r["note"], r["when"]])
    import collections
    print(len(R), "rules;", sum(r["variant_of"] is None for r in R), "parents;", sum(r["starter"] for r in R), "starter")
    print(dict(collections.Counter(r["job"] for r in R)))
