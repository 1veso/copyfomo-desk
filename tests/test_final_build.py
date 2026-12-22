"""Final-build unit tests covering Sections A1-A3, B1-B7, and D2 (strict LIVE-lock gate)."""
import json, os, tempfile, unittest
from desk import config, db, rugcheck, entries, exits, live_gate, executor
from desk.util import now
from tests.fakes import FakeRug, FakeJup, FakeGrok


def _mk_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    c = db.connect(path)
    db.init(c)
    return c, path


def _setup_all_live_conditions(c):
    db.set_control(c, "live_trial_21d_approved", "1", "test")
    db.set_control(c, "live_trial_days_verified", "21.5", "test")
    db.set_control(c, "live_ticket_usd", "25", "test")
    db.set_control(c, "live_max_capital_usd", "200", "test")
    db.set_control(c, "live_daily_loss_limit_usd", "50", "test")
    env = {
        "CFD_ALLOW_LIVE_HOST": "1",
        "CFD_LIVE_SERVER_HOST": "cbrmggr",
        "SOLANA_WALLET_PUBKEY": "11111111111111111111111111111111",
    }
    return env


class TestSectionA(unittest.TestCase):
    def test_a1_top10_excludes_pools_curves_lockers_burns_keeps_exchanges_and_unknown(self):
        raw = {
            "fetched_at": now(),
            "mint": "TestMint111",
            "report": {
                "token": {"mintAuthority": None, "freezeAuthority": None, "supply": 1000000, "decimals": 6},
                "tokenProgram": config.SPL_TOKEN,
                "token_extensions": None,
                "transferFee": {"pct": 0},
                "totalMarketLiquidity": 50000,
                "rugged": False,
                "insiderNetworks": [],
                "graphInsidersDetected": False,
                "risks": [],
                "score_normalised": 10,
                "tokenMeta": {"symbol": "TST"},
                "markets": [{
                    "pubkey": "PoolPda111",
                    "marketType": "pump_fun_amm",
                    "liquidityA": "VaultA111",
                    "liquidityB": "VaultB111",
                    "lp": {"base": "LpBase111", "quote": "LpQuote111", "lpLockedPct": 100.0},
                }],
                "knownAccounts": {
                    "AmmOwner1": {"name": "Pump Fun", "type": "AMM"},
                    "CurveOwner1": {"name": "Pump.fun Bonding Curve", "type": "BONDING_CURVE"},
                    "LockerOwner1": {"name": "Streamflow Locker", "type": "LOCKER"},
                    "BinanceHot1": {"name": "Binance Hot Wallet", "type": "EXCHANGE"},
                    "OkxHot1": {"name": "OKX", "type": "CEX"},
                },
                "topHolders": [
                    {"owner": "AmmOwner1", "address": "A1", "pct": 25.0},           # EXCLUDED (AMM)
                    {"owner": "CurveOwner1", "address": "A2", "pct": 15.0},         # EXCLUDED (BONDING_CURVE)
                    {"owner": "LockerOwner1", "address": "A3", "pct": 10.0},        # EXCLUDED (LOCKER)
                    {"owner": "SomeOwner", "address": "VaultA111", "pct": 8.0},     # EXCLUDED (MARKET_ACCOUNT)
                    {"owner": "11111111111111111111111111111111", "address": "B1", "pct": 7.5},  # EXCLUDED (BURN)
                    {"owner": "1nc1nerator11111111111111111111111111111111", "address": "B2", "pct": 4.5},  # EXCLUDED (BURN)
                    {"owner": "BinanceHot1", "address": "C1", "pct": 6.0},          # KEPT (EXCHANGE)
                    {"owner": "OkxHot1", "address": "C2", "pct": 5.0},              # KEPT (CEX)
                    {"owner": "UnknownWallet1", "address": "U1", "pct": 4.0},       # KEPT (UNKNOWN)
                    {"owner": "UnknownWallet2", "address": "U2", "pct": 3.0},       # KEPT (UNKNOWN)
                ],
            },
            "summary": {"lpLockedPct": 100.0, "tokenProgram": config.SPL_TOKEN},
        }
        facts, missing = rugcheck.normalize(raw)
        self.assertEqual(missing, [])
        # Kept: 6.0 + 5.0 + 4.0 + 3.0 = 18.0%
        self.assertAlmostEqual(facts["top10_pct"], 18.0, places=4)
        self.assertEqual(len(facts["holders_excluded"]), 6)
        ok, reasons = rugcheck.check(facts, missing)
        self.assertTrue(ok, reasons)

        # If Binance (exchange) + unknown exceed 30%, MUST still fail!
        raw["report"]["topHolders"][-4]["pct"] = 20.0  # Binance 20 + OKX 5 + U1 4 + U2 3 = 32% > 30%
        facts2, missing2 = rugcheck.normalize(raw)
        ok2, reasons2 = rugcheck.check(facts2, missing2)
        self.assertFalse(ok2)
        self.assertTrue(any("top10=32.00%>30.0%" in r for r in reasons2), reasons2)

    def test_a2_qualified_leader_tim_reaches_token_check_while_watch_only_skipped(self):
        c, path = _mk_db()
        try:
            t = now()
            tim = "E1wBzPvSWNaFiViCr5vGCAeMkZJqj3pWTM8oedSD4QMb"
            yami = "7Js5gmq57y9jG2sseKrAeJt3vbncSWSFFHDEsyJDnyVm"
            c.execute("""INSERT INTO selections(version,refresh_id,published_at,expires_at,status,leaders_json,rules_version,classification,watch_json,source)
                VALUES('sel-test',1,?,?,'OK',?,?,'ORIGINAL',?,'onchain')""",
                (t - 10, t + 3600, json.dumps([{"wallet": tim, "label": "Tim", "stats": {}}]),
                 config.RULES_VERSION, json.dumps([{"wallet": yami, "label": "Yami", "qualification": "REJECTED"}])))
            # Yami buy -> MAIN skips leader_watch_only
            ev_y = c.execute("""INSERT INTO events(chain,leader_wallet,signature,mint,side,token_qty,quote_asset,quote_amount,usd_value,leader_price_usd,block_time,slot,received_at,source,selection_version)
                VALUES('solana',?,'sigY','MintY','BUY',1000,'SOL',0.5,50.0,0.05,?,1,?,'ws','sel-test')""", (yami, t, t)).lastrowid
            # Tim buy -> MAIN reaches token check!
            ev_t = c.execute("""INSERT INTO events(chain,leader_wallet,signature,mint,side,token_qty,quote_asset,quote_amount,usd_value,leader_price_usd,block_time,slot,received_at,source,selection_version)
                VALUES('solana',?,'sigT','MintT','BUY',1000,'SOL',0.5,50.0,0.05,?,2,?,'ws','sel-test')""", (tim, t, t)).lastrowid
            rug = FakeRug("BONK"); jup = FakeJup(); grk = FakeGrok()
            cl = entries.Clients(rug, jup, grk, sleep=lambda s: None)
            decs_y = {d["strategy"]: d for d in entries.process_event(c, cl, c.execute("SELECT * FROM events WHERE id=?", (ev_y,)).fetchone())}
            self.assertTrue(decs_y["baseline"]["reason"].startswith("leader_watch_only:wallet=7Js5gmq5"))
            self.assertEqual(rug.calls, 0)
            decs_t = {d["strategy"]: d for d in entries.process_event(c, cl, c.execute("SELECT * FROM events WHERE id=?", (ev_t,)).fetchone())}
            self.assertGreaterEqual(rug.calls, 1)
            self.assertNotIn("leader_watch_only", decs_t["baseline"]["reason"])
        finally:
            c.close(); os.unlink(path)

    def test_a3_real_values_logged_in_rejections(self):
        c, path = _mk_db()
        try:
            t = now()
            facts = {"fetched_at": t, "mint": "M1", "mint_authority": None, "freeze_authority": None,
                     "token_program": config.SPL_TOKEN, "extensions": [], "transfer_fee_pct": 1.5,
                     "score_normalised": 75.0, "lp_locked_pct": 40.0, "top10_pct": 34.2,
                     "max_holder_pct": 25.0, "liquidity_usd": 1000.0, "rugged": False,
                     "insider_networks": 2, "graph_insiders": True, "risks": []}
            ok, rs = rugcheck.check(facts, [])
            self.assertFalse(ok)
            joined = ";".join(rs)
            for expected in ("transfer_fee=1.50%>0", "risk_score=75.0>50", "lp_locked=40.00%<90.0%",
                             "top10=34.20%>30.0%", "holder=25.00%>", "liquidity_low(usd=1000<",
                             "insider_network(nets=2,graph=True)"):
                self.assertIn(expected, joined)
        finally:
            c.close(); os.unlink(path)


class TestSectionBLiveLock(unittest.TestCase):
    def test_live_stays_locked_when_any_single_condition_fails(self):
        c, path = _mk_db()
        try:
            base_env = _setup_all_live_conditions(c)

            # Control: all 6 pass -> unlock succeeds
            ok, res = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=base_env, health_override=True)
            self.assertTrue(ok, res)
            self.assertEqual(live_gate.get_mode(c), "LIVE")

            # Reset to LIVE_LOCKED before testing each single failure
            live_gate.set_mode(c, "LIVE_LOCKED", actor="test")

            # 1. Fail on_user_server (wrong host)
            ok1, r1 = live_gate.unlock_live(c, typed_text="LIVE", hostname="sandbox-box", env=base_env, health_override=True)
            self.assertFalse(ok1); self.assertEqual(r1["failed"], ["on_user_server"]); self.assertEqual(live_gate.get_mode(c), "LIVE_LOCKED")

            # 1b. Fail on_user_server (missing CFD_ALLOW_LIVE_HOST)
            env_no_flag = dict(base_env, CFD_ALLOW_LIVE_HOST="0")
            ok1b, r1b = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=env_no_flag, health_override=True)
            self.assertFalse(ok1b); self.assertEqual(r1b["failed"], ["on_user_server"])

            # 2. Fail trial_21d_approved (not approved)
            db.set_control(c, "live_trial_21d_approved", "0", "test")
            ok2, r2 = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=base_env, health_override=True)
            self.assertFalse(ok2); self.assertEqual(r2["failed"], ["trial_21d_approved"])
            db.set_control(c, "live_trial_21d_approved", "1", "test")

            # 2b. Fail trial_21d_approved (<21 days)
            db.set_control(c, "live_trial_days_verified", "20.9", "test")
            ok2b, r2b = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=base_env, health_override=True)
            self.assertFalse(ok2b); self.assertEqual(r2b["failed"], ["trial_21d_approved"])
            db.set_control(c, "live_trial_days_verified", "21.5", "test")

            # 3. Fail limits_configured (missing daily_loss_limit)
            db.set_control(c, "live_daily_loss_limit_usd", "0", "test")
            ok3, r3 = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=base_env, health_override=True)
            self.assertFalse(ok3); self.assertEqual(r3["failed"], ["limits_configured"])
            db.set_control(c, "live_daily_loss_limit_usd", "50", "test")

            # 4. Fail health_ok
            ok4, r4 = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=base_env, health_override=False)
            self.assertFalse(ok4); self.assertEqual(r4["failed"], ["health_ok"])

            # 5. Fail typed_confirmation (wrong case / empty)
            ok5, r5 = live_gate.unlock_live(c, typed_text="live", hostname="cbrmggr", env=base_env, health_override=True)
            self.assertFalse(ok5); self.assertEqual(r5["failed"], ["typed_confirmation"])

            # 6. Fail via_gate_only (direct set_mode("LIVE") must always refuse)
            ok6, r6 = live_gate.set_mode(c, "LIVE", actor="test")
            self.assertFalse(ok6); self.assertEqual(live_gate.get_mode(c), "LIVE_LOCKED")
        finally:
            c.close(); os.unlink(path)

    def test_restart_never_boots_in_live(self):
        c, path = _mk_db()
        try:
            db.set_control(c, "desk_mode", "LIVE", "test")
            boot = live_gate.enforce_safe_boot_mode(c)
            self.assertEqual(boot, "LIVE_LOCKED")
            self.assertEqual(live_gate.get_mode(c), "LIVE_LOCKED")
        finally:
            c.close(); os.unlink(path)

    def test_leaving_live_stops_new_entries_but_manages_open_live_exits(self):
        c, path = _mk_db()
        try:
            env = _setup_all_live_conditions(c)
            ok, _ = live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=env, health_override=True)
            self.assertTrue(ok)
            t = now()
            # Create an open LIVE position (separate ledger='live')
            ev_id = c.execute("""INSERT INTO events(chain,leader_wallet,signature,mint,side,token_qty,quote_asset,quote_amount,usd_value,leader_price_usd,block_time,slot,received_at,source,selection_version)
                VALUES('solana','L1','sigL1','MintLive','BUY',1000,'SOL',0.5,50.0,0.05,?,1,?,'ws','sel1')""", (t - 10, t - 10)).lastrowid
            pid = c.execute("""INSERT INTO positions(strategy,mint,symbol,leader_wallet,entry_event_id,entry_order_id,opened_at,entry_qty,remaining_qty,
                ticket_usd,entry_cost_usd,entry_price_usd,leader_price_usd,stop_price_usd,state,decimals_hint,ledger)
                VALUES('live','MintLive','MLV','L1',?,1,?,1000,1000,50,50,0.0001,0.0001,0.00005,'OPEN',6,'live')""", (ev_id, t - 10)).lastrowid
            # Leader full SELL event
            c.execute("""INSERT INTO events(chain,leader_wallet,signature,mint,side,token_qty,leader_pre_qty,leader_post_qty,quote_asset,quote_amount,usd_value,leader_price_usd,block_time,slot,received_at,source,selection_version)
                VALUES('solana','L1','sigL2','MintLive','SELL',1000,1000,0,'SOL',0.5,50.0,0.05,?,2,?,'ws','sel1')""", (t, t))

            # Leave LIVE -> LIVE_LOCKED
            live_gate.set_mode(c, "LIVE_LOCKED", actor="test")
            self.assertFalse(live_gate.entries_allowed(c)[0])

            # Separate ledgers check: paper has 0 open, live has 1 open
            self.assertEqual(db.ledger_summary(c, "paper")["open_positions"], 0)
            self.assertEqual(db.ledger_summary(c, "live")["open_positions"], 1)

            # Exit manager STILL manages and closes the open live position!
            jup = FakeJup()
            acted = exits.tick(c, jup)
            self.assertEqual(acted, 1)
            st = c.execute("SELECT state, close_reason FROM positions WHERE id=?", (pid,)).fetchone()
            self.assertEqual(st["state"], "CLOSED")
            self.assertEqual(st["close_reason"], "MIRROR_FULL")
        finally:
            c.close(); os.unlink(path)

    def test_daily_loss_limit_sets_paused(self):
        c, path = _mk_db()
        try:
            env = _setup_all_live_conditions(c)
            live_gate.unlock_live(c, typed_text="LIVE", hostname="cbrmggr", env=env, health_override=True)
            t = now()
            # Record a closed live loss of $55 (>= $50 daily loss limit)
            c.execute("""INSERT INTO positions(strategy,mint,symbol,leader_wallet,entry_event_id,entry_order_id,opened_at,entry_qty,remaining_qty,
                ticket_usd,entry_cost_usd,entry_price_usd,leader_price_usd,stop_price_usd,state,closed_at,close_reason,realized_proceeds_usd,decimals_hint,ledger)
                VALUES('live','M2','M2','L1',1,1,?,1000,0,100,100,0.1,0.1,0.07,'CLOSED',?,'STOP_LOSS',45.0,6,'live')""", (t - 60, t))
            triggered, loss, limit = live_gate.check_daily_loss_limit(c, ledger="live")
            self.assertTrue(triggered)
            self.assertAlmostEqual(loss, 55.0, places=2)
            self.assertEqual(limit, 50.0)
            self.assertEqual(live_gate.get_mode(c), "PAUSED")
            self.assertFalse(live_gate.entries_allowed(c)[0])
        finally:
            c.close(); os.unlink(path)

    def test_emergency_buttons_stop_entries_and_sell_all(self):
        c, path = _mk_db()
        try:
            # Button 1: Stop new entries
            r1 = live_gate.emergency_stop_entries(c, actor="test")
            self.assertEqual(r1["mode"], "PAUSED")
            self.assertFalse(live_gate.entries_allowed(c)[0])

            # Open a paper position and run Button 2: Sell all
            t = now()
            pid = c.execute("""INSERT INTO positions(strategy,mint,symbol,leader_wallet,entry_event_id,entry_order_id,opened_at,entry_qty,remaining_qty,
                ticket_usd,entry_cost_usd,entry_price_usd,leader_price_usd,stop_price_usd,state,decimals_hint,ledger)
                VALUES('baseline','MintEm','EM','L1',1,1,?,1000,1000,50,50,0.05,0.05,0.035,'OPEN',6,'paper')""", (t - 10,)).lastrowid
            res = exits.sell_all_open_positions(c, FakeJup(), actor="test")
            self.assertTrue(res["ok"])
            self.assertEqual(res["positions_processed"], 1)
            st = c.execute("SELECT state, close_reason FROM positions WHERE id=?", (pid,)).fetchone()
            self.assertEqual(st["state"], "CLOSED")
            self.assertEqual(st["close_reason"], "EMERGENCY_SELL_ALL")
        finally:
            c.close(); os.unlink(path)

    def test_dual_cost_models_and_live_executor_locked(self):
        c, path = _mk_db()
        try:
            dc = executor.compute_dual_cost_trade(
                entry_cost_usd=50.006, ticket_usd=50.0, exit_proceeds_usd=39.9591,
                entry_fills=[{"venue_fee_usd": 1.0, "network_fee_usd": 0.006, "adverse_usd": 0.245}],
                exit_fills=[{"gross_usd": 40.781, "venue_fee_usd": 0.8156, "network_fee_usd": 0.006, "adverse_usd": 0.205}],
            )
            self.assertGreater(dc["jupiter_direct"]["pnl_usd"], dc["copyfomo"]["pnl_usd"])
            self.assertGreater(dc["fee_savings_usd"], 1.5)
            # JupiterLiveExecutor refuses execution in PAPER mode
            lex = executor.JupiterLiveExecutor(jup=FakeJup())
            with self.assertRaises(executor.LiveExecutionLockedError):
                lex.assert_unlocked(c)
        finally:
            c.close(); os.unlink(path)


if __name__ == "__main__":
    unittest.main()
