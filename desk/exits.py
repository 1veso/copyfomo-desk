"""Independent exit manager. Runs regardless of entry pause, Grok state, or leader
selection expiry. Per open position, every tick:
  mark with an executable Jupiter sell quote for the remaining qty (net of venue fee + network fee),
  evaluate triggers, execute the single highest-priority action:
  STOP_LOSS > MIRROR_FULL > MAX_HOLD > TAKE_PROFIT_HALF > MIRROR_PARTIAL.
Stops/TP are execution triggers evaluated on executable value; the fill is a fresh quote,
never the trigger price. Exit qty never exceeds remaining qty. Failures back off and do
not block other positions; after `unsellable_after_hours` of failures -> UNSELLABLE
(valued at 0, still retried).
Valuation (t1u): if the sell route disappears, the mark is set UNAVAILABLE immediately
(last_mark_usd=NULL) - no stale favourable mark is carried until the 24h UNSELLABLE flag;
equity reports valuation_complete=False while any position is UNAVAILABLE."""
import json
from . import config, db
from .jupiter import sell_quote, QuoteError
from .util import now
from .entries import exit_fill_math

def net_value(R, usd_out, sol_usd):
    C = R["costs"]
    return usd_out * (1 - C["copyfomo_fee_pct_per_side"] / 100) - C["network_fee_lamports"] / 1e9 * sol_usd

def pending_exit(c, pid):
    return c.execute("SELECT 1 FROM orders WHERE position_id=? AND kind='EXIT' AND state IN ('SUBMITTED','UNKNOWN')", (pid,)).fetchone()

def mirror_events(c, p):
    r_eb = c.execute("SELECT block_time FROM events WHERE id=?", (p["entry_event_id"],)).fetchone()
    if not r_eb: return []
    entry_bt = r_eb["block_time"]
    return c.execute("""SELECT * FROM events WHERE leader_wallet=? AND mint=? AND side='SELL' AND block_time>=?
        AND id NOT IN (SELECT event_id FROM exit_events_applied WHERE position_id=?) ORDER BY block_time, id""",
                     (p["leader_wallet"], p["mint"], entry_bt, p["id"])).fetchall()

def triggers(R, p, value_net, t, mirrors):
    """Return list of (reason, qty, mirror_event_ids) candidates, already priority ordered."""
    X = R["exits"]; out = []; rem = p["remaining_qty"]
    cost_rem = p["entry_price_usd"] * rem
    pnl_pct = (value_net / cost_rem - 1) * 100 if (value_net is not None and cost_rem > 0) else None
    if pnl_pct is not None:
        if not p["tp_done"] and pnl_pct <= X["stop_loss_pct"]: out.append(("STOP_LOSS", rem, []))
        if p["tp_done"] and value_net <= cost_rem: out.append(("STOP_LOSS_AFTER_TP_BREAKEVEN", rem, []))
    full = [m for m in mirrors if (m["leader_pre_qty"] and m["token_qty"] / m["leader_pre_qty"] >= X["mirror_full_if_leader_sold_fraction_ge"])
            or (m["leader_post_qty"] or 0) <= 1e-9]
    if full: out.append(("MIRROR_FULL", rem, [m["id"] for m in mirrors]))
    if t - p["opened_at"] >= X["max_hold_hours"] * 3600: out.append(("MAX_HOLD", rem, []))
    if pnl_pct is not None and not p["tp_done"] and pnl_pct >= X["tp_trigger_pct"]:
        out.append(("TAKE_PROFIT_HALF", min(rem, p["entry_qty"] * X["tp_sell_fraction_of_original"]), []))
    partial = [m for m in mirrors if m not in full]
    if partial and not full:
        m = partial[0]; frac = m["token_qty"] / m["leader_pre_qty"] if m["leader_pre_qty"] else 1.0
        out.append(("MIRROR_PARTIAL", min(rem, rem * frac), [m["id"]]))
    order = {"STOP_LOSS": 0, "STOP_LOSS_AFTER_TP_BREAKEVEN": 0, "MIRROR_FULL": 1, "MAX_HOLD": 2, "TAKE_PROFIT_HALF": 3, "MIRROR_PARTIAL": 4}
    out.sort(key=lambda x: order[x[0]])
    return out, pnl_pct

def execute_exit(c, jup, p, reason, qty, mirror_ids, attempt_tag):
    R = config.RULES; qty = min(qty, p["remaining_qty"])
    if qty <= 0: return "NOOP"
    with db.tx(c):
        if pending_exit(c, p["id"]): return "PENDING"
        oid = c.execute("""INSERT INTO orders(idem_key,strategy,kind,exit_reason,position_id,mint,leader_wallet,requested_qty,state,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)""", (f"exit:{p['id']}:{attempt_tag}", p["strategy"], "EXIT", reason, p["id"], p["mint"],
                                             p["leader_wallet"], qty, "SUBMITTED", now())).lastrowid
    try:
        q = sell_quote(jup, p["mint"], qty, p["decimals_hint"])
        sol = jup.sol_usd()
    except QuoteError as e:
        st = "UNKNOWN" if e.kind == "timeout" else "FAILED"
        with db.tx(c):
            c.execute("UPDATE orders SET state=?, error=?, resolved_at=? WHERE id=?", (st, e.kind, now(), oid))
            back = R["exits"]["retry_backoff_s"]; n = (p["fail_count"] or 0)
            since = p["route_fail_since"] or now()
            new_state = "UNSELLABLE" if now() - since >= R["exits"]["unsellable_after_hours"] * 3600 else p["state"]
            c.execute("UPDATE positions SET last_mark_usd=NULL, mark_status='UNAVAILABLE:exit_route', fail_count=?, route_fail_since=?, next_retry_at=?, state=? WHERE id=?",
                      (n + 1, since, now() + back[min(n, len(back) - 1)], new_state, p["id"]))
        return st
    m = exit_fill_math(qty, q["usd_out"], R["costs"]["copyfomo_fee_pct_per_side"], R["execution"]["adverse_execution_bps"],
                       R["costs"]["network_fee_lamports"] / 1e9 * sol)
    adverse, gross, venue, netfee, net = m["adverse_embedded_usd"], m["gross_usd"], m["venue_fee_usd"], m["network_fee_usd"], m["cash_credit_usd"]
    with db.tx(c):
        if c.execute("SELECT state FROM orders WHERE id=?", (oid,)).fetchone()["state"] != "SUBMITTED":
            return "ABORTED_RECONCILED"
        cur = c.execute("SELECT * FROM positions WHERE id=?", (p["id"],)).fetchone()
        qty = min(qty, cur["remaining_qty"])
        if qty <= 0:
            c.execute("UPDATE orders SET state='FAILED', error='nothing_remaining', resolved_at=? WHERE id=?", (now(), oid)); return "NOOP"
        if qty < m["qty"]:   # rescale if remaining shrank meanwhile (proportional to the same quote)
            f = qty / m["qty"]; gross, venue, adverse = gross * f, venue * f, adverse * f; net = gross - venue - netfee
        c.execute("""INSERT INTO fills(order_id,qty,gross_usd,price_usd,venue_fee_usd,network_fee_usd,adverse_usd,net_usd,cost_status,quote_time,filled_at,
            swap_price_usd,basis_price_usd,price_semantics) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (oid, qty, gross, gross / qty, venue, netfee, adverse, net, "PROVISIONAL", q["quoted_at"], now(), gross / qty, None,
                   "SWAP_GROSS_OVER_QTY(adverse embedded)"))
        rem = cur["remaining_qty"] - qty
        closed = rem <= cur["entry_qty"] * 1e-9
        c.execute("""UPDATE positions SET remaining_qty=?, realized_proceeds_usd=realized_proceeds_usd+?, tp_done=CASE WHEN ?='TAKE_PROFIT_HALF' THEN 1 ELSE tp_done END,
            stop_price_usd=CASE WHEN ?='TAKE_PROFIT_HALF' THEN entry_price_usd ELSE stop_price_usd END,
            state=CASE WHEN ? THEN 'CLOSED' ELSE (CASE WHEN state='UNSELLABLE' THEN 'OPEN' ELSE state END) END,
            closed_at=CASE WHEN ? THEN ? ELSE closed_at END, close_reason=CASE WHEN ? THEN ? ELSE close_reason END,
            fail_count=0, route_fail_since=NULL, next_retry_at=NULL WHERE id=?""",
                  (max(rem, 0.0), net, reason, reason, closed, closed, now(), closed, reason, p["id"]))
        c.execute("INSERT INTO cash_ledger(strategy,ts,delta,kind,ref) VALUES(?,?,?,?,?)", (p["strategy"], now(), net, "EXIT:" + reason, f"order:{oid}"))
        c.execute("UPDATE orders SET state='FILLED', resolved_at=?, fill_quote_json=? WHERE id=?", (now(), json.dumps(q, default=str), oid))
        for mid in mirror_ids:
            c.execute("INSERT OR IGNORE INTO exit_events_applied VALUES(?,?,?,?)", (p["id"], mid, reason, now()))
        if closed:   # any remaining leader sells are superseded
            for m in mirror_events(c, cur):
                c.execute("INSERT OR IGNORE INTO exit_events_applied VALUES(?,?,?,?)", (p["id"], m["id"], "superseded_by_close", now()))
    return "FILLED"

def tick(c, jup, log=None):
    R = config.RULES; t = now(); acted = 0
    try: sol = jup.sol_usd()
    except Exception: sol = None
    for p in c.execute("SELECT * FROM positions WHERE state IN ('OPEN','UNSELLABLE') ORDER BY id").fetchall():
        try:
            p = dict(p)
            if pending_exit(c, p["id"]): continue
            if p["next_retry_at"] and t < p["next_retry_at"]: continue
            value = None
            try:
                if sol is None: raise QuoteError("network_fee_price_unavailable", "SOL/USD unavailable for net executable mark")
                q = sell_quote(jup, p["mint"], p["remaining_qty"], p["decimals_hint"])
                value = net_value(R, q["usd_out"], sol or 0)
                c.execute("""UPDATE positions SET last_mark_usd=?, last_mark_at=?, mark_status='OK',
                    route_fail_since=CASE WHEN fail_count=0 THEN NULL ELSE route_fail_since END,
                    state=CASE WHEN state='UNSELLABLE' THEN 'OPEN' ELSE state END WHERE id=?""", (value, t, p["id"]))
            except QuoteError as e:
                since = p["route_fail_since"] or t
                st = "UNSELLABLE" if t - since >= R["exits"]["unsellable_after_hours"] * 3600 else p["state"]
                c.execute("UPDATE positions SET last_mark_usd=NULL, last_mark_at=?, mark_status=?, route_fail_since=?, state=? WHERE id=?",
                          (t, "UNAVAILABLE:" + e.kind, since, st, p["id"]))
                p["route_fail_since"], p["state"] = since, st
            mirrors = mirror_events(c, p)
            cands, pnl = triggers(R, p, value, t, mirrors)
            if not cands: continue
            reason, qty, mids = cands[0]
            tag = f"{reason}:{int(t)}"
            st = execute_exit(c, jup, p, reason, qty, mids, tag)
            acted += 1
            if log: log.info("exit pos=%s %s %s qty=%.4g mark_pnl_pct_at_trigger=%s -> %s", p["id"], p["strategy"], reason, qty, pnl, st)
        except Exception as e:
            db.fault(c, "exits", f"position {p['id']}: {e}", "ERROR")
    db.set_health(c, "exits", "OK", f"tick acted={acted}")
    return acted


def sell_all_open_positions(c, jup, reason="EMERGENCY_SELL_ALL", actor="dashboard_button"):
    """Button 2 (confirmed): pause new entries and immediately exit all open positions across all ledgers."""
    from . import live_gate
    live_gate.emergency_stop_entries(c, actor=actor)
    t = now()
    rows = c.execute("SELECT * FROM positions WHERE state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0 ORDER BY id").fetchall()
    results = []
    for p in rows:
        p = dict(p)
        if pending_exit(c, p["id"]):
            results.append({"position_id": p["id"], "strategy": p["strategy"], "status": "PENDING_EXIT"})
            continue
        tag = f"{reason}:{int(t)}:{p['id']}"
        st = execute_exit(c, jup, p, reason, p["remaining_qty"], [], tag)
        results.append({"position_id": p["id"], "strategy": p["strategy"], "mint": p["mint"], "status": st})
    db.fault(c, "emergency", f"SELL ALL executed by {actor}: {len(results)} positions processed", "WARN")
    return {"ok": True, "mode": "PAUSED", "positions_processed": len(results), "results": results}
