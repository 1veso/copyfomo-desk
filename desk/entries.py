"""Entry pipeline. One leader BUY event -> one decision per strategy (UNIQUE(event,strategy)).
Order of gates (cheap first): eligibility -> freshness -> pause -> holdings/limits ->
token facts (Rugcheck) -> liquidity (Jupiter round trip) -> [grok strategy: Grok] ->
atomic reservation (BEGIN IMMEDIATE, limits re-checked incl. active reservations) ->
simulated execution delay -> fresh executable quote checks -> fill (atomic) or fail."""
import json, time
from . import config, db, rugcheck, grok as grokmod, live_gate
from .jupiter import buy_quote, sell_quote, QuoteError
from .leaders import active_selection
from .util import now, save_evidence

class Clients:
    def __init__(self, rug, jup, grok, sleep=time.sleep):
        self.rug, self.jup, self.grok, self.sleep = rug, jup, grok, sleep

def _decide(c, ev, strategy, verdict, stage, reason, sel_ver, evidence_ids=(), grok_call_id=None, detail=None):
    detail = dict(detail or {})
    detail.setdefault("timing", {"leader_block_time": ev["block_time"], "detected_at": ev["received_at"],
                               "poll_cadence_s": 8, "decision_at": now(), "additional_simulated_delay_applied": False})
    c.execute("""INSERT OR IGNORE INTO decisions(event_id,strategy,verdict,stage,reason,rules_version,selection_version,evidence_ids,
        grok_call_id,detail_json,event_to_decision_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (ev["id"], strategy, verdict, stage, reason, config.RULES_VERSION, sel_ver, json.dumps(list(evidence_ids)),
               grok_call_id, json.dumps(detail or {}, default=str), (now() - ev["received_at"]) * 1000, now()))
    return {"strategy": strategy, "verdict": verdict, "stage": stage, "reason": reason}

def _evidence(c, ev_id, kind, ok, payload, summary):
    p, h = save_evidence(kind, payload)
    return c.execute("INSERT INTO evidence(event_id,kind,fetched_at,ok,path,sha256,summary_json) VALUES(?,?,?,?,?,?,?)",
                     (ev_id, kind, now(), int(ok), p, h, json.dumps(summary, default=str))).lastrowid

def entry_fill_math(ticket_usd, fee_pct, adverse_bps, quoted_qty, network_fee_usd):
    """Pure paper-fill accounting for one entry. Adverse execution is EMBEDDED once as a token-qty
    haircut (it is NOT an extra cash charge); cash leaves exactly ticket + network fee."""
    venue_fee = ticket_usd * fee_pct / 100
    swap_usd = ticket_usd - venue_fee                     # Jupiter input (USDC)
    qty = quoted_qty * (1 - adverse_bps / 1e4)            # tokens credited
    adverse_usd = swap_usd * adverse_bps / 1e4            # value of the haircut, informational (embedded)
    cost = ticket_usd + network_fee_usd                   # cash debit
    return {"ticket_usd": ticket_usd, "venue_fee_usd": venue_fee, "swap_input_usd": swap_usd, "quoted_qty": quoted_qty,
            "filled_qty": qty, "adverse_embedded_usd": adverse_usd, "network_fee_usd": network_fee_usd, "cash_debit_usd": cost,
            "quoted_price_usd": swap_usd / quoted_qty, "swap_fill_price_usd": swap_usd / qty,
            "ticket_over_qty_usd": ticket_usd / qty, "basis_price_usd": cost / qty}

def exit_fill_math(qty, quoted_usd_out, fee_pct, adverse_bps, network_fee_usd):
    """Pure paper-fill accounting for one exit at the observed executable quote."""
    adverse = quoted_usd_out * adverse_bps / 1e4
    gross = quoted_usd_out - adverse
    venue_fee = gross * fee_pct / 100
    net = gross - venue_fee - network_fee_usd
    return {"qty": qty, "quoted_usd_out": quoted_usd_out, "adverse_embedded_usd": adverse, "gross_usd": gross,
            "venue_fee_usd": venue_fee, "network_fee_usd": network_fee_usd, "cash_credit_usd": net, "swap_fill_price_usd": gross / qty}

def exposure(c, strategy):
    R = config.RULES
    open_rows = c.execute("SELECT COUNT(*) n, COALESCE(SUM(ticket_usd),0) s FROM positions WHERE strategy=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0", (strategy,)).fetchone()
    res = c.execute("SELECT COUNT(*) n, COALESCE(SUM(amount_usd),0) s FROM reservations WHERE strategy=? AND state='ACTIVE' AND COALESCE(archived,0)=0", (strategy,)).fetchone()
    return {"open_positions": open_rows["n"], "open_ticket_usd": open_rows["s"], "reserved_n": res["n"], "reserved_usd": res["s"],
            "cash": db.cash(c, strategy), "committed_usd": open_rows["s"] + res["s"]}

def limit_reasons(c, strategy, mint):
    R = config.RULES; t = now(); x = exposure(c, strategy); out = []
    if c.execute("SELECT 1 FROM positions WHERE strategy=? AND mint=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0", (strategy, mint)).fetchone():
        out.append(f"already_held_no_additions(mint={mint[:8]})")
    if c.execute("SELECT 1 FROM reservations WHERE strategy=? AND mint=? AND state='ACTIVE' AND COALESCE(archived,0)=0", (strategy, mint)).fetchone():
        out.append(f"entry_pending_same_token(mint={mint[:8]})")
    last = c.execute("SELECT MAX(closed_at) t FROM positions WHERE strategy=? AND mint=? AND state='CLOSED' AND COALESCE(archived,0)=0", (strategy, mint)).fetchone()["t"]
    if last and t - last < R["no_rebuy_after_exit_seconds"]:
        rem = R["no_rebuy_after_exit_seconds"] - (t - last)
        out.append(f"no_rebuy_24h(rem={rem:.0f}s<{R['no_rebuy_after_exit_seconds']}s)")
    lastopen = c.execute("SELECT MAX(opened_at) t FROM positions WHERE strategy=? AND mint=? AND COALESCE(archived,0)=0", (strategy, mint)).fetchone()["t"]
    if lastopen and t - lastopen < R["cooldown"]["seconds"]:
        rem = R["cooldown"]["seconds"] - (t - lastopen)
        out.append(f"token_cooldown(rem={rem:.0f}s<{R['cooldown']['seconds']}s)")
    if x["open_positions"] + x["reserved_n"] >= R["max_positions"]:
        out.append(f"max_positions({x['open_positions']+x['reserved_n']}>={R['max_positions']})")
    if x["committed_usd"] + R["ticket_usd"] > R["max_aggregate_entry_capital_usd"] + 1e-9:
        out.append(f"aggregate_ceiling({x['committed_usd']+R['ticket_usd']:.2f}>{R['max_aggregate_entry_capital_usd']:.2f})")
    if x["reserved_n"] >= R["max_pending_entry_orders"]:
        out.append(f"max_pending_orders({x['reserved_n']}>={R['max_pending_entry_orders']})")
    avail = x["cash"] - x["reserved_usd"]
    if avail < R["ticket_usd"] + 1:
        out.append(f"insufficient_paper_cash(avail={avail:.2f}<{R['ticket_usd']+1:.2f})")
    return out

def shared_checks(c, cl, ev, cache):
    """Token facts + liquidity, computed once per event and reused by both strategies."""
    if "result" in cache: return cache["result"]
    R = config.RULES; ev_ids = []
    raw = cl.rug.fetch(ev["mint"])
    facts, missing = rugcheck.normalize(raw)
    ok, reasons = rugcheck.check(facts, missing)
    ev_ids.append(_evidence(c, ev["id"], "rugcheck", ok, raw, {"facts": facts, "missing": missing, "reasons": reasons}))
    if not ok:
        cache["result"] = ("token", "token_rules:" + ";".join(reasons), ev_ids, facts, None); return cache["result"]
    dec = facts.get("decimals")
    fee = R["costs"]["copyfomo_fee_pct_per_side"] / 100
    swap_usd = R["ticket_usd"] * (1 - fee)
    try:
        bq = buy_quote(cl.jup, ev["mint"], swap_usd, dec)
        sq = sell_quote(cl.jup, ev["mint"], bq["qty"], dec)
    except QuoteError as e:
        ev_ids.append(_evidence(c, ev["id"], "jupiter", False, {"error": str(e)}, {"error": e.kind}))
        cache["result"] = ("liquidity", "no_route:" + e.kind, ev_ids, facts, None); return cache["result"]
    rt_loss = (1 - sq["usd_out"] / swap_usd) * 100
    liq = {"buy_impact_pct": bq["price_impact_pct"], "sell_impact_pct": sq["price_impact_pct"], "round_trip_loss_pct": rt_loss,
           "qty": bq["qty"], "price_usd": bq["price_usd"], "route": bq["route"], "quoted_at": bq["quoted_at"]}
    L = R["liquidity"]; rs = []
    if bq["price_impact_pct"] > L["max_buy_price_impact_pct"]:
        rs.append(f"buy_impact={bq['price_impact_pct']:.2f}%>{L['max_buy_price_impact_pct']}%")
    if sq["price_impact_pct"] > L["max_sell_price_impact_pct"]:
        rs.append(f"sell_impact={sq['price_impact_pct']:.2f}%>{L['max_sell_price_impact_pct']}%")
    if rt_loss > L["max_round_trip_loss_pct"]:
        rs.append(f"round_trip_loss={rt_loss:.2f}%>{L['max_round_trip_loss_pct']}%")
    ev_ids.append(_evidence(c, ev["id"], "jupiter", not rs, {"buy": bq, "sell": sq}, liq))
    if rs:
        cache["result"] = ("liquidity", "liquidity:" + ";".join(rs), ev_ids, facts, liq); return cache["result"]
    cache["result"] = (None, None, ev_ids, facts, liq); return cache["result"]

def grok_gate(c, cl, ev, facts, liq):
    G = config.RULES["grok"]
    if G.get("require_manual_approval", True) and not grokmod.manual_approved(c):
        return None, "grok_unavailable:AWAITING_MANUAL_APPROVAL", None
    if cl.grok is None or cl.grok.status != "OK":   # infrastructure, not a model decision
        return None, "grok_unavailable:" + (cl.grok.status if cl.grok else "NONE"), None
    cap = grokmod.hard_cap_usd(c)
    spent = c.execute("SELECT COALESCE(SUM(cost_usd),0) s FROM grok_calls WHERE started_at>=?", (now() - 30 * 86400,)).fetchone()["s"]
    if spent >= cap:
        return None, "grok_unavailable:BLOCKED_BUDGET", None
    payload = {"token": {k: facts.get(k) for k in ("symbol", "top10_pct", "max_holder_pct", "lp_locked_pct", "liquidity_usd",
                                                   "insider_holders", "risks", "launchpad", "extensions")},
               "liquidity": {k: round(liq[k], 3) for k in ("buy_impact_pct", "sell_impact_pct", "round_trip_loss_pct")},
               "leader_trade": {"usd": round(ev["usd_value"], 2), "age_s": round(now() - ev["block_time"], 1)}}
    t0 = now(); r = cl.grok.review_token(payload)
    cost = grokmod.cost_usd(r.get("usage"))
    gid = c.execute("""INSERT INTO grok_calls(event_id,purpose,model_requested,model_reported,started_at,latency_ms,status,input_tokens,
        output_tokens,cost_usd,cost_status,raw_text,validated_json,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ev["id"], "token_review", r.get("model_requested"), r.get("model"), t0, r.get("latency_ms"), r["status"],
         (r.get("usage") or {}).get("prompt_tokens"), (r.get("usage") or {}).get("completion_tokens"), cost,
         G["price_status"], r.get("raw_text"), json.dumps(r.get("obj")) if r.get("obj") else None, r.get("error"))).lastrowid
    if r["status"] == "INVALID": return False, f"grok_invalid:{r.get('error')}", gid     # model output failed schema -> model SKIP
    if r["status"] != "OK": return None, f"grok_infra_{r['status'].lower()}:{r.get('error')}", gid   # http error/timeout -> infra BLOCKED
    o = r["obj"]
    if o["verdict"] != "APPROVE": return False, "grok_reject", gid
    if o["confidence"] < G["min_confidence"]: return False, "grok_low_confidence", gid
    return True, "grok_approve", gid

def reserve(c, strategy, ev, pre_quote):
    """Atomic: re-check pause + limits, then insert reservation + SUBMITTED order."""
    R = config.RULES
    with db.tx(c):
        ok_m, m_why = live_gate.entries_allowed(c)
        if not ok_m: return None, m_why
        if c.execute("SELECT 1 FROM reservations WHERE strategy=? AND event_id=?", (strategy, ev["id"])).fetchone():
            return None, "already_reserved_for_event"
        rs = limit_reasons(c, strategy, ev["mint"])
        if rs: return None, "limits:" + ";".join(rs)
        rid = c.execute("INSERT INTO reservations(strategy,event_id,mint,amount_usd,state,created_at) VALUES(?,?,?,?,?,?)",
                        (strategy, ev["id"], ev["mint"], R["ticket_usd"], "ACTIVE", now())).lastrowid
        oid = c.execute("""INSERT INTO orders(idem_key,strategy,kind,event_id,reservation_id,mint,leader_wallet,requested_usd,state,created_at,pre_quote_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (f"entry:{strategy}:{ev['id']}", strategy, "ENTRY", ev["id"], rid, ev["mint"], ev["leader_wallet"],
                                              R["ticket_usd"], "SUBMITTED", now(), json.dumps(pre_quote, default=str))).lastrowid
    return (rid, oid), None

def fail_order(c, oid, rid, state, err):
    with db.tx(c):
        c.execute("UPDATE orders SET state=?, error=?, resolved_at=? WHERE id=? AND state IN ('SUBMITTED','UNKNOWN')", (state, err, now(), oid))
        if state != "UNKNOWN" and rid:
            c.execute("UPDATE reservations SET state='RELEASED', closed_at=?, reason=? WHERE id=? AND state='ACTIVE'", (now(), err, rid))

def execute_entry(c, cl, strategy, ev, facts, liq, rid, oid, timing=None):
    R = config.RULES; E = R["execution"]; C = R["costs"]; timing = timing if timing is not None else {}
    timing["delay_start"] = now(); cl.sleep(E["simulated_delay_s"]); timing["delay_end"] = now()
    if not live_gate.entries_allowed(c)[0]:
        fail_order(c, oid, rid, "FAILED", "paused_before_fill"); return "FAILED", "paused_before_fill"
    exited = c.execute("SELECT 1 FROM events WHERE leader_wallet=? AND mint=? AND side='SELL' AND block_time>=?",
                       (ev["leader_wallet"], ev["mint"], ev["block_time"])).fetchone()
    if exited:
        fail_order(c, oid, rid, "FAILED", "leader_already_exited"); return "FAILED", "leader_already_exited"
    fee = C["copyfomo_fee_pct_per_side"] / 100; swap_usd = R["ticket_usd"] * (1 - fee)
    try:
        q = buy_quote(cl.jup, ev["mint"], swap_usd, facts["decimals"]); timing["fill_quote_at"] = q["quoted_at"]
    except QuoteError as e:
        if e.kind == "timeout":
            fail_order(c, oid, rid, "UNKNOWN", "quote_timeout_outcome_uncertain"); return "UNKNOWN", "quote_timeout"
        fail_order(c, oid, rid, "FAILED", "fill_route:" + e.kind); return "FAILED", "fill_route:" + e.kind
    q_age = now() - q["quoted_at"]
    if q_age > E["max_quote_age_s"]:
        msg = f"quote_stale(age={q_age:.1f}s>{E['max_quote_age_s']}s)"
        fail_order(c, oid, rid, "FAILED", msg); return "FAILED", msg
    sol = cl.jup.sol_usd(); net_fee = C["network_fee_lamports"] / 1e9 * sol
    m = entry_fill_math(R["ticket_usd"], C["copyfomo_fee_pct_per_side"], E["adverse_execution_bps"], q["qty"], net_fee)
    qty = m["filled_qty"]
    deterioration = (1 - qty / liq["qty"]) * 100 if liq.get("qty") else 0
    price = m["ticket_over_qty_usd"]   # chase is measured fee-inclusive (unchanged, not loosened)
    chase = (price / ev["leader_price_usd"] - 1) * 100 if ev["leader_price_usd"] else None
    if deterioration > E["max_quote_deterioration_pct"]:
        msg = f"slippage_vs_decision={deterioration:.2f}%>{E['max_quote_deterioration_pct']}%"
        fail_order(c, oid, rid, "FAILED", msg); return "FAILED", msg
    if chase is not None and chase > E["max_chase_vs_leader_pct"]:
        msg = f"chase_vs_leader={chase:.2f}%>{E['max_chase_vs_leader_pct']}%"
        fail_order(c, oid, rid, "FAILED", msg); return "FAILED", msg
    venue_fee, adverse, cost = m["venue_fee_usd"], m["adverse_embedded_usd"], m["cash_debit_usd"]
    with db.tx(c):
        o = c.execute("SELECT state FROM orders WHERE id=?", (oid,)).fetchone()
        if o["state"] != "SUBMITTED":   # reconciled meanwhile -> do not double book
            return "FAILED", "order_no_longer_submitted"
        timing["filled_at"] = now()
        c.execute("""INSERT INTO fills(order_id,qty,gross_usd,price_usd,venue_fee_usd,network_fee_usd,adverse_usd,net_usd,cost_status,quote_time,filled_at,
            swap_price_usd,basis_price_usd,price_semantics) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (oid, qty, m["swap_input_usd"], m["swap_fill_price_usd"], venue_fee, net_fee, adverse, -cost, "PROVISIONAL", q["quoted_at"],
                   timing["filled_at"], m["swap_fill_price_usd"], m["basis_price_usd"], "SWAP_GROSS_OVER_QTY(adverse embedded)"))
        pid = c.execute("""INSERT INTO positions(strategy,mint,symbol,leader_wallet,entry_event_id,entry_order_id,opened_at,entry_qty,remaining_qty,
            ticket_usd,entry_cost_usd,entry_price_usd,leader_price_usd,stop_price_usd,state,decimals_hint)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (strategy, ev["mint"], facts.get("symbol"), ev["leader_wallet"], ev["id"], oid, now(), qty, qty,
            R["ticket_usd"], cost, cost / qty, ev["leader_price_usd"], cost / qty * (1 + R["exits"]["stop_loss_pct"] / 100), "OPEN",
            facts["decimals"])).lastrowid
        c.execute("INSERT INTO cash_ledger(strategy,ts,delta,kind,ref) VALUES(?,?,?,?,?)", (strategy, now(), -cost, "ENTRY", f"order:{oid}"))
        c.execute("UPDATE reservations SET state='CONSUMED', closed_at=? WHERE id=?", (now(), rid))
        c.execute("UPDATE orders SET state='FILLED', resolved_at=?, position_id=?, fill_quote_json=? WHERE id=?",
                  (now(), pid, json.dumps(q, default=str), oid))
    return "FILLED", f"position:{pid} chase={chase:.1f}% det={deterioration:.1f}%" if chase is not None else f"position:{pid}"

def process_event(c, cl, ev):
    """Returns list of decision dicts. Idempotent: strategies already decided are skipped."""
    ev = dict(ev); R = config.RULES; E = R["execution"]; out = []; cache = {}
    sel = active_selection(c, ev["received_at"])
    sel_ver = sel["version"] if sel else None
    leaders = {l["wallet"] for l in (sel["leaders"] if sel else [])}
    watch = {l["wallet"] for l in (sel.get("watch") or [] if sel else [])}
    t0 = now()
    timing = {"leader_block_time": ev["block_time"], "detected_at": ev["received_at"],
              "detection_lag_s": (ev["received_at"] - ev["block_time"]) if ev["block_time"] else None,
              "poll_cadence_s": 8, "decision_start": t0, "simulated_delay_s": E["simulated_delay_s"]}
    for strategy in config.STRATEGIES:
        if c.execute("SELECT 1 FROM decisions WHERE event_id=? AND strategy=?", (ev["id"], strategy)).fetchone():
            continue
        D = lambda v, st, r, **k: out.append(_decide(c, ev, strategy, v, st, r, sel_ver, **k))
        if ev["side"] != "BUY": D("IGNORE", "eligibility", "not_a_buy(handled_by_exit_manager)"); continue
        if not sel: D("SKIP", "eligibility", "no_active_leader_selection"); continue
        if sel.get("classification", "ORIGINAL") != "ORIGINAL":
            D("SKIP", "eligibility", "selection_not_original:" + sel["classification"]); continue
        if ev["leader_wallet"] in watch:
            D("SKIP", "eligibility", f"leader_watch_only:wallet={ev['leader_wallet'][:8]}", detail={"values": {"wallet": ev["leader_wallet"]}}); continue
        if sel["status"] == "EMPTY": D("SKIP", "eligibility", "leader_selection_empty"); continue
        if ev["leader_wallet"] not in leaders:
            D("SKIP", "eligibility", f"leader_not_in_active_selection(wallet={ev['leader_wallet'][:8]})"); continue
        if (ev["usd_value"] or 0) < R["min_leader_trade_usd"]:
            D("SKIP", "eligibility", f"leader_trade_below_min(usd={float(ev['usd_value'] or 0):.2f}<{R['min_leader_trade_usd']})",
              detail={"values": {"usd_value": ev["usd_value"], "min_usd": R["min_leader_trade_usd"]}}); continue
        last_start = float(db.get_control(c, "last_start") or 0)
        if last_start and ev["block_time"] and ev["block_time"] < last_start - 2.0:
            D("SKIP", "freshness", f"stale_missed_buy_after_restart(bt={ev['block_time']:.0f}<start={last_start:.0f})"); continue
        if ev["block_time"] is None or now() - ev["block_time"] > E["max_event_age_s"]:
            age = (now() - (ev["block_time"] or 0))
            D("SKIP", "freshness", f"stale_event(age={age:.1f}s>{E['max_event_age_s']}s)", detail={"values": {"age_s": round(age, 2), "max_s": E["max_event_age_s"]}}); continue
        live_gate.check_daily_loss_limit(c)
        ok_mode, mode_why = live_gate.entries_allowed(c)
        if not ok_mode: D("SKIP", "pause", mode_why); continue
        lr = limit_reasons(c, strategy, ev["mint"])
        if lr: D("SKIP", "limits", ";".join(lr)); continue
        try:
            timing.setdefault("checks_started_at", now())
            stage, reason, ev_ids, facts, liq = shared_checks(c, cl, ev, cache)
            timing.setdefault("checks_done", now())
        except Exception as e:
            D("SKIP", "data", f"data_error:{e}"[:200]); continue
        if stage: D("SKIP", stage, reason, evidence_ids=ev_ids, detail={"values": {"token": facts, "liquidity": liq}}); continue
        gid = None
        if strategy == "grok":
            ok, why, gid = grok_gate(c, cl, ev, facts, liq)
            if ok is None: D("BLOCKED", "infra", why, evidence_ids=ev_ids, grok_call_id=gid); continue
            if not ok: D("SKIP", "grok", why, evidence_ids=ev_ids, grok_call_id=gid); continue
        if now() - ev["block_time"] > E["max_event_age_s"]:
            D("SKIP", "freshness", "stale_after_checks", evidence_ids=ev_ids, grok_call_id=gid); continue
        ids, why = reserve(c, strategy, ev, liq)
        if not ids: D("SKIP", "reservation", why, evidence_ids=ev_ids, grok_call_id=gid); continue
        tm = dict(timing); tm["pre_quote_at"] = liq.get("quoted_at"); tm["reserved_at"] = now()
        tm["processing_before_delay_ms"] = (tm["reserved_at"] - tm["detected_at"]) * 1000
        state, info = execute_entry(c, cl, strategy, ev, facts, liq, *ids, timing=tm)
        if tm.get("filled_at") and ev["block_time"]: tm["leader_to_fill_s"] = tm["filled_at"] - ev["block_time"]
        D("ENTER" if state == "FILLED" else "ORDER_" + state, "execution", info, evidence_ids=ev_ids, grok_call_id=gid,
          detail={"order_id": ids[1], "reservation_id": ids[0], "liquidity": liq, "timing": tm})
    # Isolated temporary TEST lane (never mixed into MAIN)
    TL = R.get("test_lane") or {}
    if TL.get("enabled"):
        from .leaders import test_lane_status
        tl = test_lane_status(c)
        tl_wallets = {w["wallet"] for w in tl["wallets"]}
        strategy = config.TEST_STRATEGY
        if ev["leader_wallet"] in tl_wallets and not c.execute("SELECT 1 FROM decisions WHERE event_id=? AND strategy=?", (ev["id"], strategy)).fetchone():
            DT = lambda v, st, r, **k: out.append(_decide(c, ev, strategy, v, st, r, sel_ver, **k))
            if ev["side"] != "BUY":
                DT("IGNORE", "eligibility", "not_a_buy(handled_by_exit_manager)")
            elif not tl["active"]:
                DT("SKIP", "test_lane", f"test_lane_complete:{tl['closed_trades']}_closed_trades")
            elif (ev["usd_value"] or 0) < R["min_leader_trade_usd"]:
                DT("SKIP", "eligibility", f"leader_trade_below_min(usd={float(ev['usd_value'] or 0):.2f}<{R['min_leader_trade_usd']})")
            elif ev["block_time"] is None or now() - ev["block_time"] > E["max_event_age_s"]:
                DT("SKIP", "freshness", f"stale_event(age={(now() - (ev['block_time'] or 0)):.1f}s>{E['max_event_age_s']}s)")
            elif not live_gate.entries_allowed(c)[0]:
                DT("SKIP", "pause", live_gate.entries_allowed(c)[1])
            else:
                lr = limit_reasons(c, strategy, ev["mint"])
                if lr:
                    DT("SKIP", "limits", ";".join(lr))
                else:
                    try:
                        timing.setdefault("checks_started_at", now())
                        stage, reason, ev_ids, facts, liq = shared_checks(c, cl, ev, cache)
                        timing.setdefault("checks_done", now())
                    except Exception as e:
                        DT("SKIP", "data", f"data_error:{e}"[:200])
                        stage = "ERR"
                    if stage and stage != "ERR":
                        DT("SKIP", stage, reason, evidence_ids=ev_ids, detail={"values": {"token": facts, "liquidity": liq}})
                    elif not stage:
                        if now() - ev["block_time"] > E["max_event_age_s"]:
                            DT("SKIP", "freshness", "stale_after_checks", evidence_ids=ev_ids)
                        else:
                            ids, why = reserve(c, strategy, ev, liq)
                            if not ids:
                                DT("SKIP", "reservation", why, evidence_ids=ev_ids)
                            else:
                                tm = dict(timing); tm["pre_quote_at"] = liq.get("quoted_at"); tm["reserved_at"] = now()
                                tm["processing_before_delay_ms"] = (tm["reserved_at"] - tm["detected_at"]) * 1000
                                state, info = execute_entry(c, cl, strategy, ev, facts, liq, *ids, timing=tm)
                                if tm.get("filled_at") and ev["block_time"]: tm["leader_to_fill_s"] = tm["filled_at"] - ev["block_time"]
                                DT("ENTER" if state == "FILLED" else "ORDER_" + state, "execution", info, evidence_ids=ev_ids,
                                   detail={"order_id": ids[1], "reservation_id": ids[0], "liquidity": liq, "timing": tm})
    c.execute("UPDATE events SET processed=1 WHERE id=?", (ev["id"],))
    return out

def process_pending(c, cl, log=None):
    rows = c.execute("SELECT * FROM events WHERE processed=0 ORDER BY id LIMIT 20").fetchall(); n = 0
    for ev in rows:
        try:
            for d in process_event(c, cl, ev):
                n += 1
                if log: log.info("decision ev=%s %s %s %s %s", ev["id"], d["strategy"], d["verdict"], d["stage"], d["reason"])
        except Exception as e:
            db.fault(c, "entries", f"event {ev['id']}: {e}", "ERROR")
            c.execute("UPDATE events SET processed=2 WHERE id=?", (ev["id"],))
    return n
