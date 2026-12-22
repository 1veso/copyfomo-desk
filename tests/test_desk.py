"""Section-10 failure cases + core semantics. Run: python3 -m unittest discover -s tests -v"""
import json, os, shutil, threading, unittest
from fakes import *
from desk import config, db, entries, exits, reconcile, rugcheck, grok, leaders, watcher, evaluation, solana
from desk.util import now, set_clock

def decisions(c, ev):
    return {r["strategy"]: dict(r) for r in c.execute("SELECT * FROM decisions WHERE event_id=?", (ev["id"],))}

class Base(unittest.TestCase):
    def setUp(self):
        set_clock(None); self.c, self.dir = fresh_db(); select(self.c)
        db.set_control(self.c, "grok_entries_approved", "1", "test_legacy")
    def tearDown(self): set_clock(None)

# ---------- Rugcheck semantics / missing report fields ----------
class TestRugcheck(unittest.TestCase):
    def run_fx(self, name, mutate=None):
        raw = FakeRug(name, mutate).fetch("m"); f, miss = rugcheck.normalize(raw); return rugcheck.check(f, miss), f, miss
    def test_pass_fixtures(self):
        for n in ("dexprof_7DCPaK", "dexprof_7xgnrv"):
            (ok, rs), f, _ = self.run_fx(n); self.assertTrue(ok, (n, rs))
            self.assertLessEqual(f["top10_pct"], 30)  # percent units
    def test_fail_fixtures(self):
        for n in ("BONK", "recent_Anakin", "authnew_AouB2Y", "T22new_E8UFkt", "missing_fake"):
            (ok, rs), _, _ = self.run_fx(n); self.assertFalse(ok, n)
    def test_missing_mint_authority_field_fails(self):
        (ok, rs), _, miss = self.run_fx("dexprof_7DCPaK", lambda r: r["report"]["token"].pop("mintAuthority"))
        self.assertFalse(ok); self.assertIn("token.authorities", miss)
    def test_missing_summary_lp_fails(self):
        (ok, rs), _, _ = self.run_fx("dexprof_7DCPaK", lambda r: r["summary"].pop("lpLockedPct", None))
        self.assertFalse(ok)
    def test_missing_summary_entirely_fails(self):
        (ok, rs), _, miss = self.run_fx("dexprof_7DCPaK", lambda r: r.__setitem__("summary", None))
        self.assertFalse(ok); self.assertIn("summary", miss)
    def test_empty_holders_fails(self):
        (ok, rs), _, miss = self.run_fx("dexprof_7DCPaK", lambda r: r["report"].__setitem__("topHolders", []))
        self.assertFalse(ok)
    def test_stale_rugcheck_fails(self):
        (ok, rs), _, _ = self.run_fx("dexprof_7DCPaK", lambda r: r.__setitem__("fetched_at", now() - 1000))
        self.assertFalse(ok)

# ---------- Grok output validation ----------
class TestGrokValidate(unittest.TestCase):
    def test_bad_outputs(self):
        bad = ["", "Sure! {\"verdict\":\"APPROVE\"}", "```json\n{\"verdict\":\"APPROVE\",\"confidence\":0.9,\"why\":\"\",\"risks\":[]}\n```",
               '{"verdict":"APPROVE","confidence":0.9,"why":"x","risks":[],"size":100}', '{"verdict":"BUY","confidence":0.9,"why":"x","risks":[]}',
               '{"verdict":"APPROVE","confidence":1.5,"why":"x","risks":[]}', '{"verdict":"APPROVE","confidence":true,"why":"x","risks":[]}',
               '{"verdict":"APPROVE","why":"x","risks":[]}', '{"verdict":"APPROVE","confidence":0.9,"why":"' + "x" * 301 + '","risks":[]}', "[1,2]", "{bad json}"]
        for b in bad:
            o, e = grok.validate(b); self.assertIsNone(o, b); self.assertTrue(e)
    def test_good(self):
        o, e = grok.validate('{"verdict":"REJECT","confidence":0.7,"why":"concentrated","risks":["a"]}'); self.assertEqual(o["verdict"], "REJECT")

# ---------- Entry pipeline ----------
class TestEntries(Base):
    def test_happy_path_both_enter(self):
        ev = event(self.c); entries.process_event(self.c, clients(), ev); d = decisions(self.c, ev)
        self.assertEqual(d["baseline"]["verdict"], "ENTER"); self.assertEqual(d["grok"]["verdict"], "ENTER")
        x = entries.exposure(self.c, "baseline"); self.assertEqual(x["open_positions"], 1); self.assertLess(x["cash"], 3000 - 500)
    def test_malformed_model_output_skips_grok_only(self):
        ev = event(self.c); entries.process_event(self.c, clients(grok=FakeGrok(text="I think APPROVE")), ev); d = decisions(self.c, ev)
        self.assertEqual(d["baseline"]["verdict"], "ENTER"); self.assertEqual(d["grok"]["verdict"], "SKIP"); self.assertIn("grok_invalid", d["grok"]["reason"])
        self.assertEqual(self.c.execute("SELECT status FROM grok_calls").fetchone()[0], "INVALID")
    def test_grok_blocked_credits(self):
        ev = event(self.c); entries.process_event(self.c, clients(grok=FakeGrok(status="BLOCKED_CREDITS")), ev); d = decisions(self.c, ev)
        self.assertEqual(d["baseline"]["verdict"], "ENTER"); self.assertEqual(d["grok"]["reason"], "grok_unavailable:BLOCKED_CREDITS")
    def test_grok_low_confidence_and_reject(self):
        for txt, why in (('{"verdict":"APPROVE","confidence":0.3,"why":"x","risks":[]}', "grok_low_confidence"),
                         ('{"verdict":"REJECT","confidence":0.9,"why":"x","risks":[]}', "grok_reject")):
            ev = event(self.c, mint=mint(hash(why) % 9999)); entries.process_event(self.c, clients(grok=FakeGrok(text=txt)), ev)
            self.assertEqual(decisions(self.c, ev)["grok"]["reason"], why)
    def test_empty_selection(self):
        self.c.execute("DELETE FROM selections"); select(self.c, wallets=())
        ev = event(self.c); entries.process_event(self.c, clients(), ev)
        self.assertEqual(decisions(self.c, ev)["baseline"]["reason"], "leader_selection_empty")
    def test_expired_selection(self):
        self.c.execute("DELETE FROM selections"); select(self.c, expiry_h=36, published=now() - 37 * 3600)
        ev = event(self.c); entries.process_event(self.c, clients(), ev)
        self.assertEqual(decisions(self.c, ev)["baseline"]["reason"], "no_active_leader_selection")
    def test_leader_not_selected(self):
        ev = event(self.c, wallet="Other111"); entries.process_event(self.c, clients(), ev)
        self.assertTrue(decisions(self.c, ev)["baseline"]["reason"].startswith("leader_not_in_active_selection"))
    def test_stale_event(self):
        ev = event(self.c, age=300); rug = FakeRug(); entries.process_event(self.c, clients(rug=rug), ev)
        self.assertTrue(decisions(self.c, ev)["baseline"]["reason"].startswith("stale_event")); self.assertEqual(rug.calls, 0)
    def test_duplicate_alerts(self):
        tr = {"signature": "dupsig", "mint": GOOD, "side": "BUY", "token_qty": 2e5, "leader_pre_qty": 0, "leader_post_qty": 2e5,
              "quote_asset": "USDC", "quote_amount": 200, "block_time": now() - 3, "slot": 1}
        self.assertTrue(watcher.ingest_trade(self.c, LEADER, tr, 150, None))
        self.assertFalse(watcher.ingest_trade(self.c, LEADER, tr, 150, None))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        ev = self.c.execute("SELECT * FROM events").fetchone(); cl = clients()
        entries.process_event(self.c, cl, ev); entries.process_event(self.c, cl, ev)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 2)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 2)  # one per strategy
    def test_no_additions_and_cooldown(self):
        e1 = event(self.c); entries.process_event(self.c, clients(), e1)
        e2 = event(self.c); entries.process_event(self.c, clients(), e2)
        self.assertIn("already_held_no_additions", decisions(self.c, e2)["baseline"]["reason"])
    def test_limits_five_positions_250(self):
        for i in range(7):
            entries.process_event(self.c, clients(), event(self.c, mint=mint(i)))
        x = entries.exposure(self.c, "baseline")
        self.assertEqual(x["open_positions"], 5); self.assertLessEqual(x["committed_usd"], 2500)
    def test_concurrent_entries(self):
        evs = [event(self.c, mint=mint(100 + i)) for i in range(10)]
        def worker(e):
            c = db.connect(config.DB_PATH); entries.process_event(c, clients(), e)
        ths = [threading.Thread(target=worker, args=(e,)) for e in evs]; [t.start() for t in ths]; [t.join() for t in ths]
        for s in config.STRATEGIES:
            x = entries.exposure(self.c, s)
            self.assertLessEqual(x["open_positions"], 5); self.assertLessEqual(x["committed_usd"], 2500 + 1e-9)
            self.assertEqual(x["reserved_n"], 0)
            n_fill = self.c.execute("SELECT COUNT(*) FROM orders WHERE strategy=? AND state='FILLED'", (s,)).fetchone()[0]
            self.assertEqual(n_fill, x["open_positions"])
            self.assertAlmostEqual(x["cash"], 3000 + self.c.execute("SELECT SUM(delta) FROM cash_ledger WHERE strategy=?", (s,)).fetchone()[0])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 20)
    def test_entry_pause_blocks_entries_not_exits(self):
        e1 = event(self.c); entries.process_event(self.c, clients(), e1)
        db.set_control(self.c, "entries_paused", "1")
        e2 = event(self.c, mint=mint(5)); entries.process_event(self.c, clients(), e2)
        self.assertTrue(decisions(self.c, e2)["baseline"]["reason"].startswith("entries_paused"))
        jup = FakeJup(price=0.0004)   # -60% -> stop loss while paused
        exits.tick(self.c, jup)
        self.assertEqual(self.c.execute("SELECT state, close_reason FROM positions WHERE strategy='baseline'").fetchone()[1], "STOP_LOSS")
    def test_pause_during_execution_delay(self):
        cl = clients(); cl.sleep = lambda s: db.set_control(self.c, "entries_paused", "1")
        ev = event(self.c); entries.process_event(self.c, cl, ev)
        self.assertEqual(decisions(self.c, ev)["baseline"]["verdict"], "ORDER_FAILED")
        self.assertEqual(entries.exposure(self.c, "baseline")["reserved_n"], 0)
    def test_uncertain_order_outcome(self):
        jup = FakeJup(); calls = {"n": 0}
        def flaky():
            calls["n"] += 1; return "timeout" if calls["n"] > 2 else None   # decision quotes ok, fill quote times out
        jup.fail[GOOD] = flaky
        ev = event(self.c); entries.process_event(self.c, clients(jup=jup), ev); d = decisions(self.c, ev)
        self.assertEqual(d["baseline"]["verdict"], "ORDER_UNKNOWN")
        x = entries.exposure(self.c, "baseline"); self.assertEqual(x["reserved_n"], 1)   # still counts against limits
        self.assertTrue(any(r.startswith("entry_pending_same_token") for r in entries.limit_reasons(self.c, "baseline", GOOD)))
        reconcile.run(self.c, startup=True)
        self.assertEqual(entries.exposure(self.c, "baseline")["reserved_n"], 0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 0)
        self.assertAlmostEqual(db.cash(self.c, "baseline"), 3000)
    def test_leader_exited_before_fill(self):
        ev = event(self.c)
        cl = clients(); cl.sleep = lambda s: event(self.c, side="SELL", age=1, qty=ev["token_qty"])
        entries.process_event(self.c, cl, ev)
        self.assertEqual(decisions(self.c, ev)["baseline"]["reason"], "leader_already_exited")
    def test_chase_and_slippage(self):
        jup = FakeJup(); n = {"q": 0}
        orig = jup.px
        jup.px = lambda m: orig(m) * (1.0 if n.setdefault("q", 0) < 2 else 1.4)
        q0 = jup.quote
        def q(*a, **k): n["q"] += 1; return q0(*a, **k)
        jup.quote = q
        ev = event(self.c); entries.process_event(self.c, clients(jup=jup), ev)
        d = decisions(self.c, ev)["baseline"]; self.assertEqual(d["verdict"], "ORDER_FAILED", d["reason"])
    def test_illiquid_rejected(self):
        ev = event(self.c); entries.process_event(self.c, clients(jup=FakeJup(impact=0.08)), ev)
        self.assertEqual(decisions(self.c, ev)["baseline"]["stage"], "liquidity")
    def test_bad_token_rejected(self):
        ev = event(self.c); entries.process_event(self.c, clients(rug=FakeRug("BONK")), ev)
        self.assertEqual(decisions(self.c, ev)["baseline"]["stage"], "token")
        self.assertEqual(decisions(self.c, ev)["grok"]["stage"], "token")

# ---------- Restart recovery ----------
class TestRestart(Base):
    def test_orphan_submitted_order_and_reservation(self):
        ev = event(self.c)
        ids, why = entries.reserve(self.c, "baseline", dict(ev), {})   # crash right after reservation
        self.assertTrue(ids)
        c2 = db.connect(config.DB_PATH); reconcile.run(c2, startup=True)
        self.assertEqual(c2.execute("SELECT state FROM orders WHERE id=?", (ids[1],)).fetchone()[0], "FAILED")
        self.assertEqual(c2.execute("SELECT state FROM reservations WHERE id=?", (ids[0],)).fetchone()[0], "RELEASED")
        # reprocessing the event after restart does not crash on UNIQUE and records a decision
        entries.process_event(c2, clients(), ev)
        self.assertIn(decisions(c2, ev)["baseline"]["verdict"], ("SKIP", "ENTER"))
    def test_fill_after_reconcile_not_booked(self):
        ev = event(self.c); cl = clients()
        cl.sleep = lambda s: reconcile.run(db.connect(config.DB_PATH), startup=True)
        entries.process_event(self.c, cl, ev)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM positions").fetchone()[0], 0)
        self.assertAlmostEqual(db.cash(self.c, "baseline"), 3000)
    def test_open_positions_survive_restart_and_exit(self):
        entries.process_event(self.c, clients(), event(self.c))
        c2 = db.connect(config.DB_PATH); reconcile.run(c2, startup=True)
        self.assertEqual(c2.execute("SELECT COUNT(*) FROM positions WHERE state='OPEN'").fetchone()[0], 2)
        # selection expired after restart: leader still watched for open positions
        c2.execute("DELETE FROM selections")
        w, _ = watcher.watched_wallets(c2); self.assertIn(LEADER, w)
        exits.tick(c2, FakeJup(price=0.0004))
        self.assertEqual(c2.execute("SELECT COUNT(*) FROM positions WHERE state='CLOSED'").fetchone()[0], 2)

# ---------- Exits ----------
class TestExits(Base):
    def open(self):
        entries.process_event(self.c, clients(), event(self.c)); return self.c.execute("SELECT * FROM positions WHERE strategy='baseline'").fetchone()
    def pos(self, pid): return self.c.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
    def test_tp_half_then_breakeven(self):
        p = self.open(); exits.tick(self.c, FakeJup(price=0.0025))
        p2 = self.pos(p["id"]); self.assertEqual(p2["tp_done"], 1); self.assertAlmostEqual(p2["remaining_qty"], p["entry_qty"] * 0.5)
        exits.tick(self.c, FakeJup(price=0.0025)); self.assertAlmostEqual(self.pos(p["id"])["remaining_qty"], p["entry_qty"] * 0.5)  # no second TP
        exits.tick(self.c, FakeJup(price=0.00095))
        p3 = self.pos(p["id"]); self.assertEqual(p3["state"], "CLOSED"); self.assertEqual(p3["close_reason"], "STOP_LOSS_AFTER_TP_BREAKEVEN")
    def test_partial_mirror_then_full(self):
        p = self.open(); q = p["entry_qty"]
        event(self.c, side="SELL", age=1, qty=60000, pre=200000, post=140000)   # leader sold 30%
        exits.tick(self.c, FakeJup()); p2 = self.pos(p["id"])
        self.assertAlmostEqual(p2["remaining_qty"], q * 0.7, places=3); self.assertEqual(p2["state"], "OPEN")
        exits.tick(self.c, FakeJup()); self.assertAlmostEqual(self.pos(p["id"])["remaining_qty"], q * 0.7, places=3)  # applied once
        event(self.c, side="SELL", age=1, qty=140000, pre=140000, post=0)
        exits.tick(self.c, FakeJup()); p3 = self.pos(p["id"])
        self.assertEqual(p3["state"], "CLOSED"); self.assertEqual(p3["close_reason"], "MIRROR_FULL"); self.assertEqual(p3["remaining_qty"], 0)
        sold = self.c.execute("SELECT SUM(f.qty) FROM fills f JOIN orders o ON o.id=f.order_id WHERE o.kind='EXIT' AND o.position_id=?", (p["id"],)).fetchone()[0]
        self.assertAlmostEqual(sold, q, places=3)   # never sells more than held
    def test_stop_priority_over_mirror(self):
        p = self.open(); event(self.c, side="SELL", age=1, qty=60000, pre=200000, post=140000)
        exits.tick(self.c, FakeJup(price=0.0003)); self.assertEqual(self.pos(p["id"])["close_reason"], "STOP_LOSS")
    def test_max_hold(self):
        p = self.open(); set_clock(now() + 73 * 3600)
        exits.tick(self.c, FakeJup()); self.assertEqual(self.pos(p["id"])["close_reason"], "MAX_HOLD")
    def test_route_failure_backoff_unsellable_other_positions_continue(self):
        self.open(); entries.process_event(self.c, clients(), event(self.c, mint=mint(7)))
        jup = FakeJup(price=0.0003); jup.fail[GOOD] = "no_route"
        exits.tick(self.c, jup)
        rows = {r["mint"]: r for r in self.c.execute("SELECT * FROM positions WHERE strategy='baseline'")}
        self.assertEqual(rows[mint(7)]["state"], "CLOSED"); self.assertEqual(rows[GOOD]["state"], "OPEN")
        self.assertTrue(rows[GOOD]["mark_status"].startswith("UNAVAILABLE")); self.assertTrue(rows[GOOD]["route_fail_since"]); self.assertIsNone(rows[GOOD]["last_mark_usd"])
        t0 = now()
        for h in (1, 25):
            set_clock(t0 + h * 3600); exits.tick(self.c, jup)
        self.assertEqual(self.c.execute("SELECT state FROM positions WHERE mint=? AND strategy='baseline'", (GOOD,)).fetchone()[0], "UNSELLABLE")
        set_clock(t0 + 26 * 3600); exits.tick(self.c, FakeJup(price=0.0003))
        self.assertEqual(self.c.execute("SELECT state FROM positions WHERE mint=? AND strategy='baseline'", (GOOD,)).fetchone()[0], "CLOSED")
    def test_unknown_exit_order_reconciled(self):
        p = self.open(); jup = FakeJup(price=0.0003); n = {"i": 0}
        def f():
            n["i"] += 1; return "timeout" if n["i"] == 2 else None   # mark ok, sell times out
        jup.fail[GOOD] = f
        exits.tick(self.c, jup)
        self.assertEqual(self.c.execute("SELECT state FROM orders WHERE kind='EXIT'").fetchone()[0], "UNKNOWN")
        reconcile.run(self.c, startup=True)
        self.assertEqual(self.c.execute("SELECT state FROM orders WHERE kind='EXIT'").fetchone()[0], "FAILED")
        self.assertEqual(self.pos(p["id"])["remaining_qty"], p["entry_qty"])   # nothing booked

# ---------- Evaluation honesty ----------
class TestEvaluation(Base):
    def test_commissioning_until_functional(self):
        evaluation.coverage_tick(self.c)
        self.assertEqual(self.c.execute("SELECT kind FROM eval_windows WHERE strategy='baseline'").fetchone()[0], "COMMISSIONING")
        for k in ("watcher", "rugcheck", "jupiter", "exits"): db.set_health(self.c, k, "OK")
        db.set_health(self.c, "grok", "BLOCKED_CREDITS")
        evaluation.coverage_tick(self.c)
        w = {r["strategy"]: r["kind"] for r in self.c.execute("SELECT * FROM eval_windows WHERE ended_at IS NULL")}
        self.assertEqual(w, {"baseline": "FORWARD", "grok": "COMMISSIONING"})

# ---------- t1u: qualification from on-chain history, UNKNOWN blocks ----------
from unittest import mock
RESEARCH = os.path.join(os.path.dirname(FIX), "research")
W1 = "Wa11etQua1ify11111111111111111111111111111"

def hist(c, wallet=W1, complete=True, trades=(), pending=0, signed_extra=0):
    t = now(); leaders.ensure_history(c, wallet, "w", 0, {}, t)
    if complete: c.execute("UPDATE wallet_history SET paging_complete=1, pages=3, stop_reason='reached_window_start', oldest_ts=? WHERE wallet=?", (t - 8 * 86400, wallet))
    for i, tr in enumerate(trades):
        c.execute("INSERT INTO sig_log(wallet,signature,source,block_time,slot,sig_err,status,reason,n_trades,sides,trades_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (wallet, f"s{i}", "history", tr["block_time"], i, 0, "DECODED", "ok", 1, tr["side"], json.dumps([tr])))
    for j in range(pending):
        c.execute("INSERT INTO sig_log(wallet,signature,source,block_time,slot,sig_err,status) VALUES(?,?,?,?,?,?,?)", (wallet, f"p{j}", "history", t - 100, 10**6 + j, 0, "PENDING"))
    for j in range(signed_extra):
        c.execute("INSERT INTO sig_log(wallet,signature,source,block_time,slot,sig_err,status,reason,n_trades) VALUES(?,?,?,?,?,?,?,?,?)", (wallet, f"x{j}", "history", t - 100, 2 * 10**6 + j, 0, "DECODED", "no_token_delta", 0))

def winners(n=25, one_coin=False):
    t = now(); T = []
    for i in range(n):
        m = "big" if (one_coin and i == 0) else f"m{i}"
        T += [{"mint": m, "side": "BUY", "token_qty": 100, "quote_amount": 0.1, "quote_asset": "SOL", "block_time": t - 90000 + i, "signature": f"b{i}"},
              {"mint": m, "side": "SELL", "token_qty": 100, "quote_amount": (5.0 if (one_coin and i == 0) else 0.12), "quote_asset": "SOL", "block_time": t - 80000 + i, "signature": f"z{i}"}]
    return T

class TestQualification(unittest.TestCase):
    def setUp(self): set_clock(None); self.c, _ = fresh_db()
    def test_original_thresholds_restored(self):
        T, K = config.RULES["trader"], config.RULES["token"]
        self.assertEqual(K["min_lp_locked_pct"], 90.0); self.assertEqual(K["max_risk_score"], 50)
        self.assertEqual((T["min_closed_trades"], T["min_win_rate"], T["max_top_coin_share"], T["min_window_pnl_usd"], T["window_days"]), (20, 0.55, 0.5, 0, 7))
    def test_no_history_blocks(self):
        self.assertEqual(leaders.qualify(self.c, W1, 150)[0], "BLOCKED_UNKNOWN")
    def test_incomplete_paging_blocks(self):
        hist(self.c, complete=False, trades=winners())
        st, _, _, missing = leaders.qualify(self.c, W1, 150)
        self.assertEqual(st, "BLOCKED_UNKNOWN"); self.assertTrue(missing[0].startswith("signature_paging_incomplete"))
    def test_pending_decode_blocks(self):
        hist(self.c, trades=winners(), pending=3)
        st, _, _, missing = leaders.qualify(self.c, W1, 150)
        self.assertEqual(st, "BLOCKED_UNKNOWN"); self.assertTrue(any(m.startswith("decode_incomplete") for m in missing))
    def test_complete_good_history_qualifies(self):
        hist(self.c, trades=winners())
        st, s, r, m = leaders.qualify(self.c, W1, 150)
        self.assertEqual((st, r, m), ("QUALIFIED", [], [])); self.assertEqual(s["closed_trades"], 25)
    def test_one_coin_rejected(self):
        hist(self.c, trades=winners(one_coin=True))
        st, s, r, _ = leaders.qualify(self.c, W1, 150); self.assertEqual(st, "REJECTED"); self.assertIn("one_coin_dependence", r)
    def test_unknown_top_coin_blocks(self):
        hist(self.c, trades=winners())
        real = leaders.compute_stats
        def fake(*a, **k):
            s, r = real(*a, **k); s["top_coin_share"] = None; return s, r
        with mock.patch.object(leaders, "compute_stats", fake):
            st, _, r, m = leaders.qualify(self.c, W1, 150)
        self.assertEqual(st, "BLOCKED_UNKNOWN"); self.assertTrue(any("top_coin_share_UNKNOWN" in x for x in m))
        s, _ = leaders.compute_stats([], 0, 150, {}, 7 * 86400, 0, now()); self.assertIsNone(s["top_coin_share"])
    def test_bot_like_rejected(self):
        hist(self.c, trades=winners(), signed_extra=7 * 260)
        st, _, r, _ = leaders.qualify(self.c, W1, 150); self.assertEqual(st, "REJECTED"); self.assertIn("too_active_bot_like", r)
    def test_rsc_parse_all_timeframes(self):
        p = os.path.join(RESEARCH, "kolscan.html")
        if not os.path.exists(p): self.skipTest("no snapshot")
        d = leaders.parse_kolscan_rsc(open(p).read())
        self.assertEqual(sorted(d), [1, 7, 30]); self.assertTrue(all(len(v) == 50 for v in d.values()))
    def test_prescreen_order_only(self):
        rows = [{"wallet": "A", "kolscan_pnl_sol": 5.0}, {"wallet": "B", "kolscan_pnl_sol": 50.0}, {"wallet": "C", "kolscan_pnl_sol": -1.0}]
        self.assertEqual([r["wallet"] for r in leaders.prescreen(rows, 12)], ["B", "A"])
    def test_refresh_publishes_empty_original_with_watch_only(self):
        p = os.path.join(RESEARCH, "kolscan.html")
        if not os.path.exists(p): self.skipTest("no snapshot")
        before = json.dumps(config.RULES, sort_keys=True), config.RULES_VERSION
        ver, ls = leaders.refresh(self.c, None, FakeJup(), None, fetch=lambda u: open(p).read())
        sel = leaders.active_selection(self.c)
        self.assertEqual(ls, []); self.assertEqual(sel["status"], "EMPTY"); self.assertEqual(sel["classification"], "ORIGINAL")
        self.assertEqual(len(sel["watch"]), config.RULES["history"]["max_wallets"])
        self.assertTrue(all(w["qualification"] == "BLOCKED_UNKNOWN" for w in sel["watch"]))
        self.assertEqual((json.dumps(config.RULES, sort_keys=True), config.RULES_VERSION), before)   # zero trades never changes rules
        self.assertIsNone(leaders.requalify(self.c, FakeJup()))   # nothing changed -> no republish

class TestTrialClassification(unittest.TestCase):
    def setUp(self): set_clock(None); self.c, _ = fresh_db()
    def ok_all(self):
        for k in ("watcher", "rugcheck", "jupiter", "exits"): db.set_health(self.c, k, "OK")
        db.set_health(self.c, "grok", "BLOCKED_CREDITS")
    def test_empty_original_selection_keeps_trial_blocked(self):
        select(self.c, wallets=(), watch=(LEADER,)); self.ok_all()
        evaluation.coverage_tick(self.c)
        kinds = {r["kind"] for r in self.c.execute("SELECT kind FROM eval_windows WHERE ended_at IS NULL")}
        self.assertEqual(kinds, {"COMMISSIONING"}); self.assertFalse(evaluation.original_qualification(self.c)[0])
        self.assertEqual(evaluation.compare(self.c)["status"], "NO_COMMON_INTERVAL")
    def test_exploratory_selection_never_forward_or_entries(self):
        select(self.c, classification="EXPLORATORY_KOLSCAN_1D"); self.ok_all()
        evaluation.coverage_tick(self.c)
        self.assertNotIn("FORWARD", {r["kind"] for r in self.c.execute("SELECT kind FROM eval_windows")})
        d = decisions(self.c, (entries.process_event(self.c, clients(), event(self.c)), self.c.execute("SELECT * FROM events").fetchone())[1])
        self.assertTrue(d["baseline"]["reason"].startswith("selection_not_original"))
    def test_migration_reclassifies_without_deleting(self):
        old = sorted(config.EXPLORATORY_RULES_VERSIONS)[1]
        select(self.c, rules_version=old, classification=None)
        self.c.execute("INSERT INTO eval_windows(strategy,kind,rules_version,started_at,note) VALUES('baseline','FORWARD',?,?,'auto')", (old, now()))
        self.c.execute("UPDATE selections SET classification=NULL"); self.c.execute("DELETE FROM migrations")
        n = [self.c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("selections", "eval_windows")]
        db.migrate(self.c)
        self.assertEqual(n, [self.c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("selections", "eval_windows")])
        w = self.c.execute("SELECT * FROM eval_windows").fetchone()
        self.assertEqual((w["kind"], w["original_kind"], w["classification"]), ("EXPLORATORY_COMMISSIONING", "FORWARD", "EXPLORATORY_KOLSCAN_1D"))
        self.assertEqual(self.c.execute("SELECT classification FROM selections").fetchone()[0], "EXPLORATORY_KOLSCAN_1D")
    def test_watch_only_leader_skipped(self):
        select(self.c, wallets=(), watch=(LEADER,))
        ev = event(self.c); entries.process_event(self.c, clients(), ev)
        self.assertTrue(decisions(self.c, ev)["baseline"]["reason"].startswith("leader_watch_only"))
        self.assertIn(LEADER, watcher.watched_wallets(self.c)[0])

class TestTokenRulesT1u(unittest.TestCase):
    def chk(self, mut):
        raw = FakeRug("dexprof_7DCPaK", mut).fetch("m"); f, miss = rugcheck.normalize(raw); return rugcheck.check(f, miss)
    def test_lp_below_90_fails(self):
        ok, rs = self.chk(lambda r: r["summary"].__setitem__("lpLockedPct", 85.0)); self.assertFalse(ok)
    def test_risk_score(self):
        ok, rs = self.chk(lambda r: r["report"].__setitem__("score_normalised", 80)); self.assertFalse(ok); self.assertTrue(any("risk_score=80" in r and ">50" in r for r in rs), rs)
        ok, rs = self.chk(lambda r: r["report"].pop("score_normalised")); self.assertFalse(ok)

# ---------- t1u: watcher never skips silently ----------
class FakeRPC:
    def __init__(self, n): self.sigs = []; self.add(n)
    def add(self, n):
        base = len(self.sigs)
        new = [{"signature": f"S{base + i}", "slot": base + i, "blockTime": now(), "err": None} for i in range(n)]
        self.sigs = list(reversed(new)) + self.sigs   # newest first
    def signatures(self, w, limit=100, before=None, until=None):
        i = [s["signature"] for s in self.sigs].index(before) + 1 if before else 0
        out = []
        for s in self.sigs[i:]:
            if s["signature"] == until: break
            out.append(s)
        return out[:limit]
    def transaction(self, sig): return {"meta": {"err": None, "preTokenBalances": [], "postTokenBalances": [], "preBalances": [], "postBalances": []},
                                        "transaction": {"message": {"accountKeys": []}}, "blockTime": now(), "slot": 1}

class TestWatcherNoSilentSkip(unittest.TestCase):
    def setUp(self):
        set_clock(None); self.c, _ = fresh_db(); select(self.c)
        self.cap, self.bud = watcher.MAX_PAGES_PER_POLL, watcher.DECODE_BUDGET
        watcher.MAX_PAGES_PER_POLL, watcher.DECODE_BUDGET = 1, 0
    def tearDown(self): watcher.MAX_PAGES_PER_POLL, watcher.DECODE_BUDGET = self.cap, self.bud
    def test_backlog_beyond_one_page_fully_logged_cursor_held(self):
        rpc = FakeRPC(1); jup = FakeJup()
        watcher.poll_once(self.c, rpc, jup)          # first poll: cursor at S0, no backfill
        rpc.add(2500)
        watcher.poll_once(self.c, rpc, jup)
        wc = self.c.execute("SELECT * FROM watch_cursor").fetchone()
        self.assertEqual(wc["last_signature"], "S0"); self.assertEqual(wc["catchup_status"], "PAGING_BACKLOG(cursor held)")
        rpc.add(10)                                   # new activity during catch-up
        watcher.poll_once(self.c, rpc, jup); watcher.poll_once(self.c, rpc, jup)
        wc = self.c.execute("SELECT * FROM watch_cursor").fetchone()
        self.assertEqual(wc["last_signature"], "S2500"); self.assertTrue(wc["catchup_status"].startswith("DECODE_BACKLOG"))
        watcher.poll_once(self.c, rpc, jup)
        logged = {r[0] for r in self.c.execute("SELECT signature FROM sig_log WHERE source='live'")}
        self.assertEqual(logged, {f"S{i}" for i in range(1, 2511)})   # nothing skipped
        self.assertEqual(self.c.execute("SELECT last_signature FROM watch_cursor").fetchone()[0], "S2510")
    def test_decode_oldest_first_and_counted(self):
        watcher.DECODE_BUDGET = 5
        rpc = FakeRPC(1); jup = FakeJup(); watcher.poll_once(self.c, rpc, jup); rpc.add(8)
        watcher.poll_once(self.c, rpc, jup)
        done = [r[0] for r in self.c.execute("SELECT signature FROM sig_log WHERE status='DECODED' ORDER BY slot")]
        self.assertEqual(done, ["S1", "S2", "S3", "S4", "S5"])
        cov = leaders.coverage(self.c, LEADER)["live"]
        self.assertEqual((cov["fetched"], cov["decoded"], cov["pending"]), (8, 5, 3))
        self.assertEqual(self.c.execute("SELECT catchup_status FROM watch_cursor").fetchone()[0], "DECODE_BACKLOG:3")

# ---------- t1u: accounting, timing, Grok infra vs model ----------
class TestAccountingT1u(Base):
    def test_entry_math_adverse_embedded_once(self):
        m = entries.entry_fill_math(50, 1.0, 50, 49252.5, 0.0096)
        self.assertAlmostEqual(m["filled_qty"], 49006.2375, places=3); self.assertAlmostEqual(m["swap_input_usd"], 49.5)
        self.assertAlmostEqual(m["cash_debit_usd"], 50.0096)   # ticket + network only; adverse NOT added
        self.assertAlmostEqual(m["adverse_embedded_usd"], 0.2475); self.assertAlmostEqual(m["ticket_over_qty_usd"], 0.00102028, places=7)
        self.assertAlmostEqual(m["swap_fill_price_usd"], 49.5 / 49006.2375)
    def test_cash_charged_once(self):
        entries.process_event(self.c, clients(), event(self.c))
        f = self.c.execute("SELECT * FROM fills").fetchone()
        nf = config.RULES["costs"]["network_fee_lamports"] / 1e9 * 150
        self.assertAlmostEqual(db.cash(self.c, "baseline"), 3000 - 500 - nf, places=9)
        self.assertAlmostEqual(f["price_usd"], f["gross_usd"] / f["qty"]); self.assertTrue(f["price_semantics"].startswith("SWAP_GROSS"))
        m = evaluation.metrics(self.c, "baseline"); self.assertIn("adverse_embedded_usd", m["costs"]); self.assertNotIn("adverse_usd", m["costs"])
    def test_exit_fills_at_quote_not_threshold(self):
        entries.process_event(self.c, clients(), event(self.c))
        p = self.c.execute("SELECT * FROM positions WHERE strategy='baseline'").fetchone()
        jup = FakeJup(price=0.0002); exits.tick(self.c, jup)
        f = self.c.execute("SELECT f.* FROM fills f JOIN orders o ON o.id=f.order_id WHERE o.kind='EXIT' AND o.position_id=?", (p["id"],)).fetchone()
        quoted = p["entry_qty"] * 0.0002 * (1 - jup.impact)
        m = entries.exit_fill_math(p["entry_qty"], quoted, config.RULES["costs"]["copyfomo_fee_pct_per_side"], 50, f["network_fee_usd"])
        self.assertAlmostEqual(f["net_usd"], m["cash_credit_usd"], places=4)
        self.assertLess(f["net_usd"], p["entry_cost_usd"] * 0.5)   # gap through the -50% stop: filled at the quote, not at the trigger
    def test_timing_chain_recorded(self):
        ev = event(self.c, age=3); entries.process_event(self.c, clients(), ev)
        tm = json.loads(decisions(self.c, ev)["baseline"]["detail_json"])["timing"]
        for k in ("leader_block_time", "detected_at", "detection_lag_s", "poll_cadence_s", "checks_done", "pre_quote_at", "reserved_at",
                  "processing_before_delay_ms", "delay_start", "delay_end", "fill_quote_at", "filled_at", "leader_to_fill_s"):
            self.assertIn(k, tm)
        self.assertEqual(tm["poll_cadence_s"], 8)
    def test_grok_infra_blocked_vs_model_skip(self):
        ev = event(self.c); entries.process_event(self.c, clients(grok=FakeGrok(status="BLOCKED_CREDITS")), ev)
        d = decisions(self.c, ev); self.assertEqual((d["grok"]["verdict"], d["grok"]["stage"]), ("BLOCKED", "infra"))
        ev2 = event(self.c, mint=mint(3)); entries.process_event(self.c, clients(grok=FakeGrok(text='{"verdict":"REJECT","confidence":0.9,"why":"x","risks":[]}')), ev2)
        self.assertEqual(decisions(self.c, ev2)["grok"]["verdict"], "SKIP")
        m = evaluation.metrics(self.c, "grok"); self.assertEqual((m["infra_blocked"], m["model_skips"]), (1, 1))
    def test_grok_activation_gate(self):
        g = FakeGrok(status="PENDING_ACTIVATION"); g.activated = False
        self.assertEqual(grok.activate(self.c, g), "OK")
        self.assertEqual(self.c.execute("SELECT purpose,status FROM grok_calls").fetchone()[:], ("activation", "OK"))
        g2 = FakeGrok(status="PENDING_ACTIVATION", text="not json"); self.assertEqual(grok.activate(self.c, g2), "DEGRADED")
        g3 = FakeGrok(status="BLOCKED_CREDITS"); self.assertEqual(grok.activate(self.c, g3), "BLOCKED_CREDITS")

# ---------- Parsers ----------
class TestParsers(unittest.TestCase):
    def test_sample_tx(self):
        tx = json.load(open(os.path.join(FIX, "sample_tx_v1.json")))
        tx = tx.get("result", tx)
        payer = tx["transaction"]["message"]["accountKeys"][0]["pubkey"]
        tr, why = solana.parse_swaps(tx, payer)
        self.assertIn(why, ("ok", "multi_token_delta", "no_token_delta", "no_opposite_quote_flow", "dust_quote"))
        tr2, why2 = solana.parse_swaps(tx, "NotInKeys1111111111111111111111111111111111")
        self.assertEqual((tr2, why2), ([], "wallet_not_in_keys"))
    def test_failed_tx_ignored(self):
        tx = json.load(open(os.path.join(FIX, "sample_tx_v1.json"))); tx = tx.get("result", tx)
        tx = json.loads(json.dumps(tx)); tx["meta"]["err"] = {"x": 1}
        self.assertEqual(solana.parse_swaps(tx, tx["transaction"]["message"]["accountKeys"][0]["pubkey"])[1], "tx_failed")
    def test_leader_stats_conservative(self):
        t = now(); T = []
        for i in range(25):   # 20 winners closed
            m = f"m{i}"; T += [{"mint": m, "side": "BUY", "token_qty": 100, "usd": 10, "block_time": t - 90000 + i},
                              {"mint": m, "side": "SELL", "token_qty": 100, "usd": 12 if i < 20 else 5, "block_time": t - 80000 + i}]
        T += [{"mint": "bag", "side": "BUY", "token_qty": 100, "usd": 50, "block_time": t - 100000}]   # open loser >24h
        s, r = leaders.compute_stats(T, 0.1, 150, {"bag": 0.0}, 7 * 86400, 60, t)
        self.assertEqual(s["closed_trades"], 25); self.assertEqual(s["open_losers_counted"], 1)
        self.assertAlmostEqual(s["win_rate"], 20 / 26, places=3)
    def test_kolscan_parse(self):
        p = [f for f in os.listdir(os.path.join(os.path.dirname(FIX), "research")) if "kolscan" in f.lower() and f.endswith(".html")] \
            if os.path.isdir(os.path.join(os.path.dirname(FIX), "research")) else []
        if not p: self.skipTest("no kolscan snapshot")
        rows = leaders.parse_kolscan(open(os.path.join(os.path.dirname(FIX), "research", p[0])).read())
        self.assertGreater(len(rows), 10)



class TestT5uHardening(unittest.TestCase):
    def setUp(self):
        set_clock(1700000000.0); self.c, self.d = fresh_db()

    def tearDown(self):
        self.c.close(); shutil.rmtree(self.d, ignore_errors=True)

    def test_1_restart_missed_buy_rejected_as_stale_and_missed_sell_filled_at_current_price(self):
        select(self.c)
        t_now = now()
        # Simulate daemon restarted at t_now
        db.set_control(self.c, "last_start", t_now, "test")
        # Missed BUY from 10s before restart -> must be rejected as stale_missed_buy_after_restart
        ev_old_buy = event(self.c, mint=mint(101), age=10)
        decs = {d["strategy"]: d for d in entries.process_event(self.c, clients(), ev_old_buy)}
        self.assertEqual(decs["baseline"]["verdict"], "SKIP")
        self.assertIn("stale_missed_buy_after_restart", decs["baseline"]["reason"])

        # Open a live position BEFORE restart, then simulate restart + missed leader SELL from downtime
        db.set_control(self.c, "last_start", t_now - 500, "test")
        ev_buy = event(self.c, mint=mint(102), age=5)
        decs2 = {d["strategy"]: d for d in entries.process_event(self.c, clients(), ev_buy)}
        self.assertEqual(decs2["baseline"]["verdict"], "ENTER")
        # Now daemon restarts at t_now + 100 and catches up a missed SELL from t_now + 20
        db.set_control(self.c, "last_start", t_now + 100, "test")
        ev_sell = event(self.c, mint=mint(102), side="SELL", pre=1000.0, post=0.0, qty=1000.0); self.c.execute("UPDATE events SET block_time=? WHERE id=?", (t_now + 20, ev_sell["id"]))
        # Exit manager processes missed SELL at CURRENT Jupiter market price (0.0012)
        exits.tick(self.c, FakeJup(price=0.0012))
        pos = self.c.execute("SELECT state, close_reason, realized_proceeds_usd FROM positions WHERE strategy='baseline' AND mint=?", (mint(102),)).fetchone()
        self.assertEqual(pos["state"], "CLOSED")
        self.assertEqual(pos["close_reason"], "MIRROR_FULL")
        self.assertGreater(pos["realized_proceeds_usd"], 0)

    def test_2_v4_unmatched_sell_buy_found_and_airdrop_1pct_rule(self):
        t = now()
        base_trades = []
        for i in range(20):
            m = f"m_{i}"
            base_trades.append({"mint": m, "side": "BUY", "token_qty": 100, "usd": 100.0, "quote_asset": "SOL", "quote_amount": 1.0, "block_time": t - 10000 + i * 100, "signature": f"b_{i}"})
            base_trades.append({"mint": m, "side": "SELL", "token_qty": 100, "usd": 130.0, "quote_asset": "SOL", "quote_amount": 1.3, "block_time": t - 9000 + i * 100, "signature": f"s_{i}"})
        # Add 1 unmatched sell resolved as earlier BUY (loss) + 1 airdrop sell <= 1% ($10 / $2610 = 0.38%)
        trades = base_trades + [
            {"mint": "prior_buy_m", "side": "SELL", "token_qty": 50, "usd": 40.0, "quote_asset": "SOL", "quote_amount": 0.4, "block_time": t - 500, "signature": "s_prior"},
            {"mint": "airdrop_m", "side": "SELL", "token_qty": 100, "usd": 10.0, "quote_asset": "SOL", "quote_amount": 0.1, "block_time": t - 400, "signature": "s_ad"},
        ]
        origins = {
            "prior_buy_m": {"origin_type": "BUY", "origin_sig": "b_prior", "buy_qty": 50.0, "buy_usd": 80.0, "buy_block_time": t - 86400 * 10},
            "airdrop_m": {"origin_type": "TRANSFER_OR_AIRDROP", "origin_sig": "tx_ad", "buy_qty": 100.0, "buy_usd": 0.0},
        }
        s, reasons = leaders.compute_stats(trades, 0.0, 100.0, {}, 7 * 86400, 100, t, origin_map=origins)
        self.assertEqual(reasons, [])
        self.assertEqual(s["missing_evidence"], [])
        self.assertEqual(s["closed_trades"], 21)  # 20 + 1 prior buy; airdrop excluded!
        self.assertEqual(s["wins"], 20)           # prior buy was a loss (-$40)
        self.assertEqual(len(s["airdrop_transfer_sells"]), 1)
        self.assertLess(s["airdrop_transfer_sell_share"], 0.01)
        self.assertIsNotNone(s["top3_profit_share"])
        self.assertIsNotNone(s["median_hold_hours"])

        # Now make airdrop sell > 1% of total sell proceeds ($100 / $2740 = 3.65%) -> MUST BLOCK!
        trades_big_ad = base_trades + [
            {"mint": "airdrop_m", "side": "SELL", "token_qty": 100, "usd": 100.0, "quote_asset": "SOL", "quote_amount": 1.0, "block_time": t - 400, "signature": "s_ad2"},
        ]
        s2, reasons2 = leaders.compute_stats(trades_big_ad, 0.0, 100.0, {}, 7 * 86400, 100, t, origin_map=origins)
        self.assertIn("airdrop_transfer_sells>1%", reasons2)

        # Unclear origin -> still UNKNOWN (blocks)
        s3, _ = leaders.compute_stats(trades_big_ad, 0.0, 100.0, {}, 7 * 86400, 100, t, origin_map={"airdrop_m": {"origin_type": "UNCLEAR"}})
        self.assertIn("unmatched_sell_no_buy:airdrop_m", s3["missing_evidence"])

    def test_3_v4_open_token_no_route_is_full_loss_and_api_error_is_unknown(self):
        t = now()
        trades = [
            {"mint": "m_dead", "side": "BUY", "token_qty": 100, "usd": 100.0, "quote_asset": "SOL", "quote_amount": 1.0, "block_time": t - 1000, "signature": "b1"},
        ]
        s_nr, _ = leaders.compute_stats(trades, 0.0, 100.0, {}, 7 * 86400, 10, t, route_status_map={"m_dead": "NO_ROUTE"})
        self.assertEqual(s_nr["missing_evidence"], [])
        self.assertEqual(s_nr["open_losers_counted"], 1)
        self.assertAlmostEqual(s_nr["window_pnl_usd"], -100.0)
        self.assertEqual(len(s_nr["no_route_full_losses"]), 1)

        s_err, _ = leaders.compute_stats(trades, 0.0, 100.0, {}, 7 * 86400, 10, t, route_status_map={"m_dead": "API_ERROR"})
        self.assertIn("open_token_mark_missing:m_dead", s_err["missing_evidence"])

    def test_4_ws_credit_metering_and_corrected_projection(self):
        from desk.solana import record_helius_ws_usage
        # 100,000 bytes (0.1 MB) = 2.0 credits per Helius official pricing
        cr = record_helius_ws_usage(self.c, 100000, caller="watcher_ws")
        self.assertAlmostEqual(cr, 2.0)
        db.log_helius_usage(self.c, "getSignaturesForAddress", 1, caller="scout")
        hu_ws = db.helius_usage_summary(self.c, watched_count=6, monitoring_mode="websocket+60s_backup")
        self.assertIn("watcher_ws", hu_ws["by_caller_today"])
        self.assertIn("scout", hu_ws["by_caller_today"])
        # 6 wallets * 1440 backup polls + 24 ws + 180 decode + 2500 scout = 11,344/day -> 340,320/mo (<1M!)
        self.assertLess(hu_ws["projected_monthly_steady"], 500000)
        hu_fb = db.helius_usage_summary(self.c, watched_count=6, monitoring_mode="fallback_poll_20s")
        self.assertGreater(hu_fb["projected_monthly_steady"], hu_ws["projected_monthly_steady"])

    def test_5_db_wal_limits_size_alert_and_verified_backup_before_delete(self):
        lim = self.c.execute("PRAGMA journal_size_limit").fetchone()[0]
        self.assertEqual(lim, config.RULES["db"]["journal_size_limit_bytes"])
        ds = db.db_size_summary(config.DB_PATH)
        self.assertFalse(ds["alert_over_1gb"])
        self.assertGreater(ds["total_bytes"], 0)
        # Test safe_delete_rows creates verified backup before deleting
        self.c.execute("INSERT INTO faults(ts,component,severity,message) VALUES(1,'test','WARN','tmp')")
        res = db.safe_delete_rows(self.c, "faults", "component=?", ("test",), reason="unit", backup_dir=os.path.join(config.DATA_DIR, "baks"))
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["backup"]["integrity"], "ok")
        self.assertTrue(os.path.exists(res["backup"]["path"]))

    def test_6_copytop_all_sorts_and_per_wallet_rejection(self):
        calls = []
        def fake_fetch(url):
            calls.append(url)
            return json.dumps({"window": "7d", "sort": "total", "traders": [{"handle": "h1", "pnl": 100, "winRate": 0.6, "closed": 30, "chains": ["solana"]}]})
        trs, meta = leaders.fetch_copytop_fomo_all_sorts(windows=("7d", "30d"), fetch=fake_fetch)
        self.assertEqual(len(calls), 10)  # 2 windows x 5 sorts
        self.assertEqual(len(trs), 1)     # deduplicated by handle
        wrow = {"reasons": ["win_rate<0.55"], "missing": ["unmatched_sell_no_buy:m1", "unmatched_sell_no_buy:m2"]}
        self.assertEqual(leaders._wallet_main_reason(wrow), "win_rate<0.55")
        self.assertEqual(len(leaders._wallet_unique_rule_failures(wrow)), 2)


if __name__ == "__main__":
    unittest.main()


class TestContinuationCorrections(Base):
    def test_unknown_open_mark_is_not_evidence(self):
        t=now()
        tr={"mint":"bag","side":"BUY","block_time":t-100000,"token_qty":10,"usd":20}
        stats,_=leaders.compute_stats([tr],0,150,{},7*86400,1,t)
        self.assertIn("open_token_mark_missing:bag",stats["missing_evidence"])

    def test_actual_discovery_timestamp_survives_decode_delay(self):
        tr={"signature":"detection-test","mint":GOOD,"side":"BUY","token_qty":10,"leader_pre_qty":0,
            "leader_post_qty":10,"quote_asset":"USDC","quote_amount":10,"block_time":now()-120,"slot":5}
        detected=now()-100
        watcher.ingest_trade(self.c,LEADER,tr,150,None,detected_at=detected)
        self.assertEqual(self.c.execute("SELECT received_at FROM events").fetchone()[0],detected)

    def test_rejection_has_timing(self):
        self.c.execute("DELETE FROM selections");select(self.c,wallets=())
        ev=event(self.c);entries.process_event(self.c,clients(),ev)
        d=decisions(self.c,ev)["baseline"]
        tm=json.loads(d["detail_json"])["timing"]
        self.assertEqual(tm["poll_cadence_s"],8)
        self.assertFalse(tm["additional_simulated_delay_applied"])

    def test_all_watched_wallets_get_decode_budget(self):
        import inspect
        source=inspect.getsource(watcher.poll_once)
        self.assertIn("for w in wallets:\n        budget = DECODE_BUDGET",source)

    def test_history_is_not_starved_by_one_spam_wallet(self):
        import inspect
        self.assertIn("ORDER BY updated_at, priority",inspect.getsource(leaders.history_step))


class TestEvidenceGaps(Base):
    def test_null_transaction_stays_retryable(self):
        leaders._log_sigs(self.c,LEADER,[{"signature":"missing","slot":1,"blockTime":now(),"err":None}],"history")
        class NullRPC:
            def transaction(self,sig): return None
        with self.assertRaises(RuntimeError): leaders.decode_sig(self.c,NullRPC(),LEADER,"missing")
        self.assertEqual(self.c.execute("SELECT status FROM sig_log WHERE signature='missing'").fetchone()[0],"DECODE_ERROR")

    def test_stale_window_blocks_even_complete_history(self):
        hist(self.c,trades=winners())
        self.c.execute("UPDATE wallet_history SET anchor_end=anchor_end-172800")
        st,_,_,missing=leaders.qualify(self.c,W1,150)
        self.assertEqual(st,"BLOCKED_UNKNOWN")
        self.assertTrue(any("historical_anchor_stale" in x for x in missing))

    def test_live_source_also_counts_for_anchored_window(self):
        hist(self.c,trades=winners())
        self.c.execute("UPDATE sig_log SET source='live'")
        st,stats,r,m=leaders.qualify(self.c,W1,150)
        self.assertEqual((st,r,m),("QUALIFIED",[],[]))
        self.assertEqual(stats["closed_trades"],25)


class TestLivePaperDeskFixes(Base):
    def test_sanitize_secret_redacts_helius_key(self):
        from desk.solana import sanitize_secret
        s = sanitize_secret("HTTP 429 https://mainnet.helius-rpc.com/?api-key=abc123-secret-key&foo=1")
        self.assertNotIn("abc123-secret-key", s)
        self.assertIn("api-key=[REDACTED]", s)

    def test_ensure_history_rolls_stale_anchor(self):
        t0 = now() - 48 * 3600
        leaders.ensure_history(self.c, W1, "Tim", 0, {"kolscan_pnl_sol": 10}, t=t0)
        self.c.execute("UPDATE wallet_history SET paging_complete=1, pages=3 WHERE wallet=?", (W1,))
        t1 = now()
        leaders.ensure_history(self.c, W1, "Tim", 0, {"kolscan_pnl_sol": 12}, t=t1)
        h = self.c.execute("SELECT * FROM wallet_history WHERE wallet=?", (W1,)).fetchone()
        self.assertAlmostEqual(h["anchor_end"], t1, places=1)
        self.assertEqual(h["paging_complete"], 0)
        self.assertEqual(h["pages"], 0)

    def test_log_sigs_skips_failed_spam_txs(self):
        page = [
            {"signature": "ok1", "slot": 1, "blockTime": now(), "err": None},
            {"signature": "fail1", "slot": 2, "blockTime": now(), "err": {"InstructionError": [0, "Custom"]}},
            {"signature": "fail2", "slot": 3, "blockTime": now(), "err": {"InstructionError": [0, "Custom"]}},
        ]
        n = leaders._log_sigs(self.c, W1, page, "history")
        self.assertEqual(n, 1)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM sig_log WHERE wallet=?", (W1,)).fetchone()[0], 1)

    def test_history_step_decodes_live_source_in_window(self):
        t = now()
        leaders.ensure_history(self.c, W1, "Tim", 0, {}, t=t)
        self.c.execute("UPDATE wallet_history SET paging_complete=1 WHERE wallet=?", (W1,))
        leaders._log_sigs(self.c, W1, [{"signature": "live1", "slot": 10, "blockTime": t - 60, "err": None}], "live")
        class FakeOneRPC:
            has_enhanced = False
            def transaction(self, sig):
                return {"slot": 10, "blockTime": t - 60, "meta": {"err": None, "fee": 5000, "preBalances": [10**9], "postBalances": [10**9 - 5000],
                        "preTokenBalances": [], "postTokenBalances": []},
                        "transaction": {"signatures": [sig], "message": {"accountKeys": [{"pubkey": W1, "signer": True}]}}}
        r = leaders.history_step(self.c, FakeOneRPC())
        self.assertEqual(r, "decoded:1")
        self.assertEqual(self.c.execute("SELECT status FROM sig_log WHERE signature='live1'").fetchone()[0], "DECODED")

    def test_history_step_caps_spam_wallet_without_passing(self):
        t = now()
        leaders.ensure_history(self.c, W1, "Spam", 0, {}, t=t)
        class SpamRPC:
            has_enhanced = False
            def signatures(self, w, limit=1000, before=None):
                return [{"signature": f"f{before}_{i}", "slot": 1000 - i, "blockTime": t - 10, "err": {"x": 1}} for i in range(limit)]
        for _ in range(4):
            res = leaders.history_step(self.c, SpamRPC())
        self.assertEqual(res, "paged_cap")
        st, _, _, miss = leaders.qualify(self.c, W1, 150)
        self.assertEqual(st, "BLOCKED_UNKNOWN")
        self.assertTrue(any("volume_cap_exceeded" in m for m in miss))
        self.assertEqual(leaders.history_step(self.c, SpamRPC()), "idle")

    def test_pre_window_sell_excluded_not_blocking(self):
        t = now()
        T = [{**x, "usd": x["quote_amount"]} for x in winners()] + [{"mint": "prewin", "side": "SELL", "token_qty": 100, "usd": 50, "block_time": t - 50000, "quote_asset": "SOL"}]
        s, r = leaders.compute_stats(T, 0.0, 150, {}, 7 * 86400, 60, t)
        self.assertEqual(r, [])
        self.assertIn("unmatched_sell_no_buy:prewin", s["missing_evidence"])
        self.assertEqual(s["unmatched_sells_count"], 1)
        self.assertEqual(s["excluded_pre_window_sells"], 1)

    def test_evaluate_all_uses_jupiter_mark_prices(self):
        t = now()
        tr = winners() + [{"mint": "open_tok", "side": "BUY", "token_qty": 10, "usd": 20, "block_time": t - 1000, "quote_asset": "USDC", "quote_amount": 20}]
        hist(self.c, trades=tr)
        class MarkJup(FakeJup):
            def prices(self, mints):
                return {m: {"usdPrice": 2.5} for m in mints}
        rid = self.c.execute("INSERT INTO selection_refreshes(started_at,status) VALUES(?,?)", (t, "RUNNING")).lastrowid
        q, watch, smap = leaders.evaluate_all(self.c, MarkJup(), rid)
        self.assertEqual(smap[W1], "QUALIFIED")
        self.assertEqual(len(q), 1)

    def test_watcher_prioritizes_qualified_leaders_over_watch_only(self):
        t = now()
        rid = self.c.execute("INSERT INTO selection_refreshes(started_at,status) VALUES(?,?)", (t, "OK")).lastrowid
        leaders.publish(self.c, rid, [{"wallet": W1, "label": "Qual", "stats": {}}],
                        watch=[{"wallet": "SpamW2", "label": "Spam", "qualification": "BLOCKED_UNKNOWN"}])
        w, _ = watcher.watched_wallets(self.c)
        self.assertIn(W1, w)
        self.assertNotIn("SpamW2", w)

    def test_parse_helius_swaps_buy_and_sell(self):
        tx = {"signature": "s1", "slot": 123, "timestamp": 1700000000, "transactionError": None, "feePayer": W1, "fee": 5000,
              "accountData": [
                  {"account": W1, "nativeBalanceChange": -1_000_005_000, "tokenBalanceChanges": []},
                  {"account": "ata1", "nativeBalanceChange": 0, "tokenBalanceChanges": [
                      {"userAccount": W1, "mint": GOOD, "rawTokenAmount": {"tokenAmount": "5000000", "decimals": 6}}
                  ]}
              ]}
        trs, why = solana.parse_helius_swaps(tx, W1)
        self.assertEqual(why, "ok")
        self.assertEqual(len(trs), 1)
        self.assertEqual(trs[0]["side"], "BUY")
        self.assertAlmostEqual(trs[0]["quote_amount"], 1.0, places=6)
        self.assertAlmostEqual(trs[0]["token_qty"], 5.0, places=6)
        self.assertEqual(solana.parse_helius_swaps({**tx, "feePayer": "other"}, W1)[1], "leader_not_signer")

    def test_backup_fallback_when_replace_fails(self):
        import tempfile, shutil
        from desk import daemon
        d1 = tempfile.mkdtemp(); d2 = tempfile.mkdtemp()
        old_data, old_store = config.DATA_DIR, config.STORE_DIR
        orig_replace = os.replace
        def flaky_replace(src, dst):
            if dst.startswith(d2):
                raise OSError(22, "Invalid argument")
            return orig_replace(src, dst)
        try:
            config.DATA_DIR, config.STORE_DIR = d1, d2
            os.replace = flaky_replace
            daemon.backup(self.c)
            self.assertTrue(os.path.exists(os.path.join(d2, "desk.db.gz")))
        finally:
            os.replace = orig_replace
            config.DATA_DIR, config.STORE_DIR = old_data, old_store
            shutil.rmtree(d1, ignore_errors=True); shutil.rmtree(d2, ignore_errors=True)

    def test_dashboard_state_returns_valid_json(self):
        from desk import dashboard
        hist(self.c, trades=winners())
        st = dashboard.state(self.c)
        self.assertIn("components", st)
        self.assertIn("coverage", st)
        self.assertTrue(all("wallet" in row for row in st["coverage"]))


class TestT4uUpgrades(unittest.TestCase):
    def setUp(self):
        set_clock(1700000000.0); self.c, self.d = fresh_db()

    def tearDown(self):
        self.c.close(); shutil.rmtree(self.d, ignore_errors=True)

    def test_1_archive_main_preserves_rows_and_resets_cash(self):
        select(self.c)
        entries.process_event(self.c, clients(), event(self.c))
        exits.tick(self.c, FakeJup(price=0.0003))   # close position at loss
        self.assertLess(db.cash(self.c, "baseline"), 3000.0)
        counts = db.archive_strategy_history(self.c, ("baseline", "grok"), note="test_archive")
        self.assertGreaterEqual(counts["positions"], 1)
        self.assertGreaterEqual(counts["cash_ledger"], 2)
        self.assertAlmostEqual(db.cash(self.c, "baseline"), 3000.0, places=6)
        self.assertAlmostEqual(db.cash(self.c, "grok"), 3000.0, places=6)
        # Rows still preserved in SQLite
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM positions WHERE archived=1").fetchone()[0], 1)

    def test_2_unmatched_sell_counts_as_unknown_and_blocks_qualify(self):
        t0 = now() - 3600
        trs = []
        for i in range(20):
            m = f"m{i}"
            trs.append({"mint": m, "side": "BUY", "token_qty": 100.0, "usd": 50.0, "block_time": t0 + i * 10, "quote_asset": "SOL", "signature": f"b{i}"})
            trs.append({"mint": m, "side": "SELL", "token_qty": 100.0, "usd": 80.0, "block_time": t0 + i * 10 + 5, "quote_asset": "SOL", "signature": f"s{i}"})
        trs.append({"mint": "orphan_mint", "side": "SELL", "token_qty": 50.0, "usd": 10.0, "block_time": t0 + 500, "quote_asset": "SOL", "signature": "orph_sig"})
        s, reasons = leaders.compute_stats(trs, 0.0, 100.0, {}, 7 * 86400, 41, now())
        self.assertEqual(reasons, [])
        self.assertEqual(s["closed_trades"], 20)
        self.assertEqual(s["unmatched_sells_count"], 1)
        self.assertIn("unmatched_sell_no_buy:orphan_mint", s["missing_evidence"])
        self.assertEqual(s["unmatched_sells"][0]["sell_sigs"], ["orph_sig"])

    def test_3_venue_fee_is_2_pct_provisional(self):
        self.assertEqual(config.RULES["costs"]["copyfomo_fee_pct_per_side"], 2.0)
        self.assertEqual(config.RULES["costs"]["copyfomo_fee_status"], "PROVISIONAL")
        m = entries.entry_fill_math(50.0, 2.0, 50, 49000.0, 0.01)
        self.assertAlmostEqual(m["venue_fee_usd"], 1.0)
        self.assertAlmostEqual(m["swap_input_usd"], 49.0)
        self.assertAlmostEqual(m["cash_debit_usd"], 50.01)

    def test_4_test_lane_isolated_and_stops_after_3_closed_trades(self):
        # Empty MAIN selection, 3 active watch-only wallets in wallet_history
        select(self.c, wallets=())
        w1 = "WatchWa11et1111111111111111111111111111111"
        for i, w in enumerate([w1, "WatchWa11et2222222222222222222222222222222", "WatchWa11et3333333333333333333333333333333"]):
            self.c.execute("INSERT INTO wallet_history(wallet,label,sigs_in_window,priority) VALUES(?,?,?,?)", (w, f"W{i}", 500 - i * 10, i))
        self.assertTrue(leaders.test_lane_status(self.c)["active"])
        # Open & close 3 trades on TEST lane
        for i in range(3):
            ev = event(self.c, mint=mint(50 + i), wallet=w1)
            decs = {d["strategy"]: d for d in entries.process_event(self.c, clients(), ev)}
            self.assertEqual(decs["baseline"]["verdict"], "SKIP")
            self.assertEqual(decs["test"]["verdict"], "ENTER")
            exits.tick(self.c, FakeJup(price=0.0003))
        # MAIN cash untouched!
        self.assertAlmostEqual(db.cash(self.c, "baseline"), 3000.0)
        self.assertAlmostEqual(db.cash(self.c, "grok"), 3000.0)
        # TEST lane now stopped after 3 closed trades
        tl = leaders.test_lane_status(self.c)
        self.assertFalse(tl["active"])
        self.assertEqual(tl["closed_trades"], 3)
        ev4 = event(self.c, mint=mint(99), wallet=w1)
        decs4 = {d["strategy"]: d for d in entries.process_event(self.c, clients(), ev4)}
        self.assertEqual(decs4["test"]["verdict"], "SKIP")
        self.assertIn("test_lane_complete", decs4["test"]["reason"])

    def test_5_funnel_per_lane(self):
        select(self.c)
        entries.process_event(self.c, clients(), event(self.c))
        fb = evaluation.funnel(self.c, "baseline")
        fg = evaluation.funnel(self.c, "grok")
        self.assertEqual(fb["leader_buys_seen"], 1)
        self.assertEqual(fb["orders_opened"], 1)
        self.assertEqual(fg["leader_buys_seen"], 1)
        self.assertEqual(fg["orders_opened"], 0)
        self.assertIn("infra:grok_unavailable", fg["rejections_by_reason"])

    def test_6_helius_usage_warning_and_throttle(self):
        db.log_helius_usage(self.c, "enhanced_transactions", 19000, "history")
        hu = db.helius_usage_summary(self.c, watched_count=3)
        self.assertTrue(hu["warning"])
        self.assertFalse(hu["throttle_scout"])
        db.log_helius_usage(self.c, "enhanced_transactions", 3000, "history")
        hu2 = db.helius_usage_summary(self.c, watched_count=3)
        self.assertTrue(hu2["throttle_scout"])

    def test_8_grok_manual_gate_blocks_by_default_and_preview_does_not_enable(self):
        select(self.c)
        # Default grok_entries_approved is '0'
        self.assertFalse(grok.manual_approved(self.c))
        g = FakeGrok(status="OK")
        decs = {d["strategy"]: d for d in entries.process_event(self.c, clients(grok=g), event(self.c))}
        self.assertEqual(decs["baseline"]["verdict"], "ENTER")
        self.assertEqual(decs["grok"]["verdict"], "BLOCKED")
        self.assertIn("AWAITING_MANUAL_APPROVAL", decs["grok"]["reason"])
        prev = grok.preview_call(self.c, g)
        self.assertEqual(prev["status"], "OK")
        self.assertFalse(grok.manual_approved(self.c))

    def test_9_scout_cheap_filter_and_slot_stability(self):
        traders = [
            {"handle": "bad1", "chains": ["solana"], "fairPlay": "flagged", "pnl": 1000, "closed": 50, "winRate": 0.7},
            {"handle": "bad2", "chains": ["solana"], "fairPlay": "clean", "pnl": 1000, "closed": 10, "winRate": 0.7},
            {"handle": "good1", "chains": ["solana"], "fairPlay": "clean", "pnl": 1000, "closed": 30, "winRate": 0.6},
        ]
        passed, rej = leaders.scout_cheap_filter_copytop(traders)
        self.assertEqual([t["handle"] for t in passed], ["good1"])
        self.assertEqual(rej["copytop_fairplay_flagged"], 1)
        self.assertEqual(rej["copytop_closed<min"], 1)
        # Slot stability: do NOT replace still-qualifying leader between weekly reviews
        db.set_control(self.c, "last_weekly_rank_review", str(now()), "test")
        prev = {"leaders": [{"wallet": "W1", "label": "L1"}, {"wallet": "W2", "label": "L2"}, {"wallet": "W3", "label": "L3"}]}
        q = [
            {"wallet": "W1", "label": "L1", "stats": {"window_pnl_usd": 100, "win_rate": 0.6}},
            {"wallet": "W2", "label": "L2", "stats": {"window_pnl_usd": 200, "win_rate": 0.6}},
            {"wallet": "W3", "label": "L3", "stats": {"window_pnl_usd": 300, "win_rate": 0.6}},
            {"wallet": "W4", "label": "L4", "stats": {"window_pnl_usd": 9999, "win_rate": 0.9}},
        ]
        chosen = leaders.select_with_stability(self.c, prev, q, force_weekly_rerank=False)
        self.assertEqual([x["wallet"] for x in chosen], ["W1", "W2", "W3"])
        # Weekly review DOES re-rank
        chosen_wk = leaders.select_with_stability(self.c, prev, q, force_weekly_rerank=True)
        self.assertEqual([x["wallet"] for x in chosen_wk], ["W4", "W3", "W2"])
