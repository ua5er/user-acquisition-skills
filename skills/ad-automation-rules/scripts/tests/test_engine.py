"""Hand-computed checks of windows, statistics, conflicts, currency and the MCP server. python3 tests/test_engine.py"""
import datetime as dt, json, math, os, subprocess, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import adrules as A
R = {r["title"]: r for r in A.load_rules()}
NOW = "2026-03-18T09:00:00+00:00"


def days(rows, end="2026-03-17"):
    e = dt.date.fromisoformat(end)
    return [dict(date=str(e - dt.timedelta(days=len(rows) - 1 - i)), spend=s, purchases=p, revenue=v, impressions=int(s * 100), clicks=int(s * 2))
            for i, (s, p, v) in enumerate(rows)]


def ent(rows, **k):
    return {**dict(id="s1", level="adset", status="ACTIVE", daily_budget=100, days=days(rows)), **k}


def go(ents, titles, **P):
    return A.run(dict(now=NOW, params={"TCPA": 20, "TROAS": 1, **P}, entities=ents), [R[t] if isinstance(t, str) else t for t in titles])


def rule(rid, when, action, level=("adset",)):
    return dict(id=rid, title=rid, when=when, action=action, level=list(level), undo="", job="")


class T(unittest.TestCase):
    def ck(self, when, e, **P):
        w = A.World(dict(now=NOW, params={"TCPA": 20, "TROAS": 1, **P}, entities=e if isinstance(e, list) else [e]))
        return A.check(dict(id="x", when=when), w, next(iter(w.ents.values())))[0]

    def test_poisson(self):
        # zero events: exp(-mu) = 0.1 -> mu = 2.3026; textbook 90% one-sided bounds for 10 events: 6.221 and 15.407
        self.assertAlmostEqual(A.pois_bound(0, .9, True), math.log(10), 6)
        self.assertAlmostEqual(A.pois_bound(10, .9, True), 15.407, 3)
        self.assertAlmostEqual(A.pois_bound(10, .9, False), 6.221, 3)

    def test_zero_purchases(self):
        # exp(-mu) = 0.05 -> mu = 2.9957; target 20: stop needs spend > 59.91
        self.assertFalse(self.ck("results(3) == 0 and sure_bad(3)", ent([(19.9, 0, 0)] * 3)))
        self.assertTrue(self.ck("results(3) == 0 and sure_bad(3)", ent([(20, 0, 0)] * 3)))

    def test_windows(self):
        e = ent([(10, 1, 5), (20, 1, 5), (30, 1, 5), (40, 1, 5)])
        self.assertTrue(self.ck("spend(1) == 40 and spend(2) == 70 and spend(2,1) == 50 and spend(2,2) == 30", e))
        self.assertTrue(self.ck("cpa(2) == 35 and lived() == 4 and age() == 4", e))

    def test_today_is_ignored(self):
        e = ent([(10, 1, 5), (99, 0, 0)])
        e["days"][-1]["date"] = "2026-03-18"
        e["days"][0]["date"] = "2026-03-17"
        self.assertTrue(self.ck("spend(1) == 10", e))

    def test_missing_day_is_not_zero(self):
        e = ent([(20, 1, 5)] * 7)
        del e["days"][3]
        self.assertIsNone(self.ck("spend(7) > 0", e))
        self.assertTrue(self.ck("gaps(7) == 1", e))

    def test_zero_fill(self):
        acc = dict(id="a", level="account", days=days([(50, 1, 5)] * 7))
        del acc["days"][5]
        e = ent([(20, 1, 5)] * 7, parent="a")
        e["days"] = [e["days"][0], e["days"][6]]
        d = dict(now=NOW, zero_fill=True, params=dict(TCPA=20), entities=[e, acc])
        w = A.World(d)
        ask = lambda t: A.check(dict(id="x", when=t), w, w.ents["s1"])[0]
        self.assertTrue(ask("gaps(7) == 1"))            # the day the account misses stays unknown
        self.assertIsNone(ask("spend(7) > 0"))
        self.assertTrue(ask("spend(3,2) == 0"))

    def test_no_spend(self):
        e = ent([(0, 0, 0)] * 3)
        self.assertIsNone(self.ck("cpa(3) > 1", e))
        self.assertFalse(self.ck("sure_bad(3)", e))
        self.assertFalse(self.ck("sure_good(3)", e))

    def test_three_valued(self):
        e = ent([(20, 1, 5)] * 3)
        self.assertFalse(self.ck("spend(1) > 999 and nope > 1", e))
        self.assertTrue(self.ck("spend(1) > 1 or nope > 1", e))
        self.assertIsNone(self.ck("spend(1) > 1 and nope > 1", e))
        self.assertIsNone(self.ck("not nope", e))

    def test_cohort_roas_uses_old_installs_only(self):
        e = ent([(10, 1, 5)] * 10)
        for i, d in enumerate(e["days"]):
            d["rev_d7"] = 30 if i < 3 else 0      # only 3 cohorts are 7+ days old
        self.assertTrue(self.ck("roasd(7, 3) == 3", e))

    def test_unsafe_expression(self):
        for bad in ("__import__('os')", "().__class__", "open('x')", "[1 for x in y]", "spend.__class__"):
            with self.assertRaises(ValueError):
                A.compile_when(bad)

    def test_rollback_beats_stop_and_stop_beats_raise(self):
        e = ent([(20, 1, 5)] * 7)
        a = [rule("up", "spend(1) > 0", "UP 20"), rule("kill", "spend(1) > 0", "PAUSE"), rule("back", "spend(1) > 0", "ROLLBACK")]
        self.assertEqual(go([e], a[:2])["proposals"][0]["act"], "PAUSE")
        self.assertEqual(go([e], a)["proposals"][0]["act"], "ROLLBACK")

    def test_block_on_account_covers_adset(self):
        acc = dict(id="a", level="account", days=days([(20, 1, 5)] * 7))
        e = ent([(20, 1, 5)] * 7, parent="a")
        r = go([acc, e], [rule("stopall", "spend(1) > 0", "BLOCK all", ["account"]), rule("kill", "spend(1) > 0", "PAUSE!")])
        self.assertEqual((r["proposals"], len(r["held"])), ([], 1))

    def test_shield_of_a_campaign_is_not_inherited(self):
        c = dict(id="c", level="campaign", days=days([(500, 20, 5)] * 7))
        k = rule("k", "spend(1) > 0", "PAUSE")
        for what, n in (("kill,cut", 1), ("all", 0)):
            b = rule("b", "spend(1) > 0", "BLOCK " + what, ["campaign"])
            self.assertEqual(len(go([c, ent([(20, 1, 5)] * 7, parent="c")], [b, k])["proposals"]), n)

    def test_system_block_is_global(self):
        s = dict(id="sys", level="system", kill=True)
        r = go([s, ent([(20, 1, 5)] * 7)], [rule("b", "kill", "BLOCK raise", ["system"]), rule("up", "spend(1) > 0", "UP 20")])
        self.assertEqual(r["proposals"], [])

    def test_soften(self):
        e = ent([(20, 1, 5)] * 7)
        r = go([e], [rule("k", "spend(1) > 0", "PAUSE"), rule("s", "spend(1) > 0", "SOFTEN")])["proposals"][0]
        self.assertEqual((r["act"], r["budget_to"]), ("DOWN", 80))

    def test_caps_and_currency(self):
        up = [rule("u", "spend(1) > 0", "UP 90")]
        for cur, want in (("USD", 12000), ("JPY", 120), ("SEK", 12000)):
            p = go([ent([(20, 1, 5)], currency=cur)], up, CURRENCY=cur)["proposals"][0]
            self.assertEqual((p["budget_to"], p["api_hint"]["daily_budget"]), (120, want))
        self.assertEqual(go([ent([(20, 1, 5)])], up, MAX_BUDGET=110)["proposals"][0]["budget_to"], 110)
        self.assertEqual(go([ent([(20, 1, 5)])], up, MAX_BUDGET=100)["proposals"], [])
        self.assertEqual(go([ent([(20, 1, 5)])], [rule("d", "spend(1) > 0", "DOWN 30")], MIN_BUDGET=90)["proposals"][0]["budget_to"], 90)

    def test_cooldown(self):
        u, d = rule("u", "spend(1) > 0", "UP 10"), rule("d", "spend(1) > 0", "DOWN 10")
        for day, n in ((16, 0), (15, 1)):  # 48 h and 72 h ago
            for x in (u, d):
                self.assertEqual(len(go([ent([(20, 1, 5)], last_budget_change_at=f"2026-03-{day}T09:00:00+00:00")], [x])["proposals"]), n)
        self.assertIn("unknown", go([ent([(20, 1, 5)])], [u])["proposals"][0]["needs_human"])
        self.assertNotIn("needs_human", go([ent([(20, 1, 5)], last_budget_up_at="2026-03-10T09:00:00+00:00")], [u])["proposals"][0])

    def test_blast_radius_and_last_child(self):
        c = dict(id="c", level="campaign", days=days([(100, 5, 5)]))
        es = [ent([(25, 0, 0)], id=f"s{i}", parent="c") for i in range(4)]
        r = go([c, *es], [rule("k", "spend(1) > 0", "PAUSE")])["proposals"]
        self.assertTrue(all("needs_human" in p for p in r))

    def test_cbo_child_has_no_budget(self):
        r = go([ent([(20, 1, 5)], daily_budget=None)], [rule("u", "spend(1) > 0", "UP 10")])
        self.assertEqual((r["proposals"], len(r["held"])), ([], 1))

    def test_pack_brings_protections(self):
        rs = A.load_rules()
        p = A.pick(rs, "KILL")
        self.assertTrue({r["id"] for r in rs if r["action"].startswith(("BLOCK", "SOFTEN"))} <= {r["id"] for r in p})
        r = A.run(dict(now=NOW, params=dict(TCPA=20, TROAS=1), entities=[ent([(90, 0, 0)] * 5, manual_lock=True)]), p)
        self.assertEqual(r["proposals"], [])

    def test_own_target_beats_account_break_even(self):
        e = ent([(40, 1, 5)] * 3, params=dict(TCPA=50))
        self.assertFalse(self.ck("cpa(3) > BE_CPA", e, BE_CPA=30))
        self.assertTrue(self.ck("cpa(3) > BE_CPA", ent([(40, 1, 5)] * 3), BE_CPA=30))

    def test_paused_parent(self):
        c = dict(id="c", level="campaign", status="PAUSED")
        self.assertEqual(go([c, ent([(20, 0, 0)] * 5, parent="c")], [rule("k", "spend(1) > 0", "PAUSE")])["proposals"], [])

    def test_account_facts_are_inherited(self):
        a = dict(id="a", level="account", hour=15, frequency_7d=9)
        w = A.World(dict(now=NOW, entities=[a, ent([(20, 1, 5)], parent="a")]))
        ask = lambda t: A.check(dict(id="x", when=t), w, w.ents["s1"])[0]
        self.assertTrue(ask("hour == 15"))
        self.assertIsNone(ask("frequency_7d > 1"))

    def test_block_of_two_kinds(self):
        b = rule("b", "spend(1) > 0", "BLOCK kill,cut")
        for act, n in (("PAUSE", 0), ("DOWN 10", 0), ("PAUSE!", 1), ("UP 10", 1)):
            self.assertEqual(len(go([ent([(20, 1, 5)])], [b, rule("x", "spend(1) > 0", act)])["proposals"]), n, act)

    def test_percent_from_fact(self):
        r = rule("d", "spend(1) > 0", "DOWN @paused_ad_share share")
        self.assertEqual(go([ent([(20, 1, 5)], paused_ad_share=0.35)], [r])["proposals"][0]["budget_to"], 65)
        self.assertEqual(go([ent([(20, 1, 5)])], [r])["proposals"], [])

    def test_floor_never_blocks_a_raise(self):
        self.assertEqual(go([ent([(20, 1, 5)], daily_budget=10)], [rule("u", "spend(1) > 0", "UP 20")], MIN_BUDGET=50)["proposals"][0]["budget_to"], 12)

    def test_rollback_only_once(self):
        r = [rule("r", "spend(1) > 0", "ROLLBACK")]
        up = dict(last_budget_up_at="2026-03-14T09:00:00+00:00")
        self.assertEqual(len(go([ent([(20, 1, 5)], **up)], r)["proposals"]), 1)
        self.assertEqual(go([ent([(20, 1, 5)], **up, last_budget_down_at="2026-03-15T09:00:00+00:00")], r)["proposals"], [])

    def test_parent_waits_for_children(self):
        c = dict(id="c", level="campaign", daily_budget=300, days=days([(100, 5, 5)]))
        r = go([c, ent([(20, 0, 0)], parent="c"), ent([(80, 5, 5)], id="s2", parent="c")],
               [rule("k", "results(1) == 0", "PAUSE"), rule("d", "spend(1) > 0", "DOWN 10", ["campaign"])])
        self.assertEqual([p["act"] for p in r["proposals"]], ["PAUSE"])

    def test_blast_radius_is_shared_between_levels(self):
        c = [dict(id=f"c{i}", level="campaign", days=days([(100, 5, 5)])) for i in (1, 2)]
        s = [ent([(25, i and 5, 0)], id=f"s{i}", parent="c1") for i in range(4)] + [ent([(25, 5, 0)], id=f"t{i}", parent="c2") for i in range(4)]
        s[4]["days"][0]["purchases"] = 0
        s[5]["days"][0]["purchases"] = 0
        r = go([*c, *s], [rule("k", "results(1) == 0", "PAUSE")], MAX_PAUSE_SHARE=0.26)["proposals"]
        self.assertEqual(sorted("needs_human" in p for p in r), [False, False, True])  # 25 + 25 of 200 fit, the third does not

    def test_other_currency_is_held(self):
        k = [rule("k", "cpa(1) <= TCPA", "PAUSE")]
        self.assertEqual(go([ent([(20, 1, 5)], currency="JPY")], k)["proposals"], [])
        self.assertEqual(len(go([ent([(20, 1, 5)], currency="JPY", params=dict(TCPA=3000))], k)["proposals"]), 1)

    def test_lag_moves_money_windows_only(self):
        e = ent([(20, 1, 5)] * 5 + [(50, 0, 0)])
        k, a = rule("k", "results(1) == 0", "PAUSE"), rule("a", "results(1) == 0", "ALERT red")
        self.assertEqual(len(go([e], [k, a])["proposals"]), 1)
        r = go([e], [k, a], LAG=1)
        self.assertEqual((len(r["proposals"]), len(r["info"])), (0, 1))

    def test_soften_without_budget_keeps_the_stop(self):
        rs = [rule("k", "spend(1) > 0", "PAUSE"), rule("s", "spend(1) > 0", "SOFTEN")]
        for e, P in ((ent([(20, 1, 5)], daily_budget=None), {}), (ent([(20, 1, 5)]), dict(MIN_BUDGET=100))):
            p = go([e], rs, **P)["proposals"][0]
            self.assertEqual(p["act"], "PAUSE")
            self.assertIn("needs_human", p)

    def test_structural_cut_passes_cut_gate_and_child_stop(self):
        c = dict(id="c", level="campaign", daily_budget=300, paused_ad_share=0.4, days=days([(100, 5, 5)]))
        r = go([c, ent([(20, 0, 0)], parent="c"), ent([(80, 5, 5)], id="s2", parent="c")],
               [rule("k", "results(1) == 0", "PAUSE"), rule("b", "spend(1) > 0", "BLOCK cut", ["campaign"]),
                rule("d", "spend(1) > 0", "DOWN @paused_ad_share", ["campaign"])])
        self.assertEqual({p["act"]: p.get("budget_to") for p in r["proposals"]}, {"PAUSE": None, "DOWN": 180})
        self.assertEqual(go([{**c, "paused_ad_share": "bad"}], [rule("d", "spend(1) > 0", "DOWN @paused_ad_share", ["campaign"])])["proposals"], [])

    def test_blast_radius_without_yesterday(self):
        es = [ent([(25, 0, 0)] * 3, id=f"s{i}") for i in range(4)]
        for e in es:
            e["days"].pop()
        r = go(es, [rule("k", "spend(1) > 0", "PAUSE")], LAG=1)["proposals"]
        self.assertEqual(sum("needs_human" in p for p in r), 3)

    def test_currency_of_account_and_priceless_stop(self):
        a = dict(id="a", level="account", currency="EUR")
        e = ent([(20, 1, 5)], parent="a")
        self.assertEqual(go([a, e], [rule("u", "cpa(1) <= TCPA", "UP 10")])["proposals"], [])
        self.assertEqual(len(go([a, e], [rule("k", "spend(1) > 0", "PAUSE!")])["proposals"]), 1)

    def test_scale_gate_of_campaign_and_resume(self):
        c = dict(id="c", level="campaign")
        b = {**rule("b", "spend(1) > 0", "BLOCK raise", ["campaign", "adset"]), "job": "SCALE"}
        c["days"] = days([(500, 5, 5)])
        up = rule("u", "spend(1) > 0", "UP 10")
        self.assertEqual(len(go([c, ent([(20, 1, 5)], parent="c")], [{**b, "level": ["campaign"]}, up])["proposals"]), 1)
        self.assertEqual(go([ent([(20, 1, 5)])], [b, up])["proposals"], [])
        self.assertEqual(len(go([ent([(20, 1, 5)], status="PAUSED")], [b, rule("r", "spend(1) > 0", "RESUME")])["proposals"]), 1)

    def test_market_jump_does_not_save_a_burning_object(self):
        a = dict(id="a", level="account", days=days([(900, 40, 5)] * 7))
        b = {**rule("b", "spend(1) > 0", "BLOCK kill", ["account"]), "job": "SEAS"}
        k = rule("k", "spend(1) > 0", "PAUSE")
        self.assertEqual(len(go([a, ent([(90, 0, 0)] * 7, parent="a")], [b, k])["proposals"]), 1)
        self.assertEqual(go([a, ent([(90, 4, 0)] * 7, parent="a")], [b, k])["proposals"], [])

    def test_input_is_checked_and_named(self):
        e = ent([(30, 0, 0)] * 4, daily_budget="100", status="active")
        for d in e["days"]:
            d["spend"] = str(d["spend"])
        k = [rule("k", "sure_bad(4)", "PAUSE")]
        self.assertEqual(len(go([e], k, TCPA="20", LAG=None)["proposals"]), 1)
        ok = ent([(30, 0, 0)])
        for bad, P in (([{**ok, "daily_budget": "x"}], {}), ([{**ok, "days": [None]}], {}), ([{"id": 1}], {}), ([{**ok, "params": [1]}], {}),
                       ([{**ok, "last_budget_change_at": "soon"}], {}), ([ok], {"CONF_STOP": 95}), ([ok], {"LAG": -1}), ([ok], {"KILL-004": 1.5}), ([{**ok, "status": 1}], {})):
            with self.assertRaises(ValueError):
                go(bad, k, **P)
        self.assertEqual(go([{**ok, "last_budget_change_at": 1773824400}], [rule("u", "spend(1) > 0", "UP 5")])["proposals"], [])  # Unix time, today

    def test_soften_does_not_excuse_a_burning_object(self):
        r = go([ent([(50, 0, 0)] * 7)], [rule("k", "spend(1) > 0", "PAUSE"), rule("s", "spend(1) > 0", "SOFTEN")])["proposals"][0]
        self.assertEqual(r["act"], "PAUSE")

    def test_streak_stops_at_a_gap(self):
        e = ent([(20, 1, 5)] * 6)
        del e["days"][2]
        self.assertTrue(self.ck('streak("spend", ">", 1) == 3', e))
        del e["days"][-1]
        self.assertIsNone(self.ck('streak("spend", ">", 1) > 0', e))

    def test_duplicates_rejected(self):
        e = ent([(1, 1, 1)])
        e["days"] *= 2
        with self.assertRaises(ValueError):
            go([e], [rule("u", "spend(1) > 0", "UP 10")])

    def test_mcp(self):
        q = [dict(id=1, method="initialize", params={}), dict(method="notifications/initialized"), dict(id=2, method="tools/list"),
             dict(id=3, method="tools/call", params=dict(name="ad_rules_evaluate", arguments=dict(data=dict(now=NOW, params=dict(TCPA=20, TROAS=1), entities=[ent([(30, 0, 0)] * 4)])))),
             dict(id=4, method="tools/call", params=dict(name="ad_rules_get", arguments=dict(id="NOPE"))), dict(id=5, method="tools/call", params=dict(name="ad_rules_search", arguments=dict(query="frequency")))]
        o = subprocess.run([sys.executable, ROOT + "/adrules.py", "mcp"], input="\n".join(json.dumps({"jsonrpc": "2.0", **x}) for x in q) + "\n{bad\n", capture_output=True, text=True).stdout
        a = [json.loads(x) for x in o.splitlines()]
        self.assertEqual([x["id"] for x in a], [1, 2, 3, 4, 5, None])
        self.assertEqual(len(a[1]["result"]["tools"]), 6)
        self.assertIn('"act": "PAUSE"', a[2]["result"]["content"][0]["text"])
        self.assertTrue(a[3]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
