"""Local dashboard (stdlib http.server), bound to 127.0.0.1:%d. Read-only except the
entry-pause toggle (POST /api/pause|resume), which never touches exits.""" % 8797
from .jupiter import JupiterClient
import json, os
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from . import live_gate, executor, exits, config, db, evaluation, leaders, grok as grokmod, trace as tr
from .util import now


def _dual_cost_models(c):
    """Build Copyfomo (2%/side + gas) vs Jupiter direct (0.10% Swap V2 + gas) comparison for unarchived paper trades."""
    rows = c.execute("""SELECT * FROM positions WHERE COALESCE(ledger,'paper')='paper'
        AND state='CLOSED' AND COALESCE(archived,0)=0 ORDER BY id DESC LIMIT 50""").fetchall()
    trades = []
    by_strat = {}
    for p in rows:
        p = dict(p)
        ef = [dict(r) for r in c.execute("SELECT * FROM fills WHERE order_id=? AND COALESCE(archived,0)=0", (p["entry_order_id"],)).fetchall()]
        xf = [dict(r) for r in c.execute("""SELECT f.* FROM fills f JOIN orders o ON f.order_id=o.id
            WHERE o.position_id=? AND o.kind='EXIT' AND COALESCE(f.archived,0)=0""", (p["id"],)).fetchall()]
        dc = executor.compute_dual_cost_trade(p["entry_cost_usd"], p["ticket_usd"], p["realized_proceeds_usd"], ef, xf)
        trades.append({"position_id": p["id"], "strategy": p["strategy"], "symbol": p["symbol"], "mint": p["mint"], **dc})
        ag = by_strat.setdefault(p["strategy"], {"trades": 0, "copyfomo_pnl_usd": 0.0, "jupiter_direct_pnl_usd": 0.0,
                                                 "copyfomo_fees_usd": 0.0, "jupiter_direct_fees_usd": 0.0, "fee_savings_usd": 0.0})
        ag["trades"] += 1
        ag["copyfomo_pnl_usd"] = round(ag["copyfomo_pnl_usd"] + dc["copyfomo"]["pnl_usd"], 4)
        ag["jupiter_direct_pnl_usd"] = round(ag["jupiter_direct_pnl_usd"] + dc["jupiter_direct"]["pnl_usd"], 4)
        ag["copyfomo_fees_usd"] = round(ag["copyfomo_fees_usd"] + dc["copyfomo"]["venue_fees_usd"], 4)
        ag["jupiter_direct_fees_usd"] = round(ag["jupiter_direct_fees_usd"] + dc["jupiter_direct"]["venue_fees_usd"], 4)
        ag["fee_savings_usd"] = round(ag["fee_savings_usd"] + dc["fee_savings_usd"], 4)
    return {
        "copyfomo_model": f"{config.RULES['costs']['copyfomo_fee_pct_per_side']}% per side + Solana gas",
        "jupiter_direct_model": f"{executor.JUPITER_DOCS_VERIFIED['paper_comparison_fee_pct_per_side']}% per side (Swap V2 Meta-Aggregator 10 bps; 0 bps Router /build) + Solana gas",
        "by_strategy": by_strat,
        "trades": trades,
    }

def state(c):
    st = evaluation.component_status(c)
    sel = leaders.active_selection(c)
    pos = [dict(r) for r in c.execute("SELECT id,strategy,symbol,mint,leader_wallet,opened_at,entry_qty,remaining_qty,ticket_usd,entry_cost_usd,last_mark_usd,mark_status,tp_done,state,close_reason,closed_at,realized_proceeds_usd,COALESCE(archived,0) archived FROM positions WHERE COALESCE(archived,0)=0 ORDER BY id DESC LIMIT 60")]
    dec = [dict(r) for r in c.execute("""SELECT d.id,d.event_id,d.strategy,d.verdict,d.stage,d.reason,d.created_at,d.event_to_decision_ms,e.mint,e.leader_wallet,e.usd_value,e.side
        FROM decisions d JOIN events e ON e.id=d.event_id WHERE COALESCE(d.archived,0)=0 ORDER BY d.id DESC LIMIT 80""")]
    evs = [dict(r) for r in c.execute("SELECT id,leader_wallet,side,mint,usd_value,block_time,received_at,signature FROM events ORDER BY id DESC LIMIT 40")]
    refs = [dict(r) for r in c.execute("SELECT * FROM selection_refreshes ORDER BY id DESC LIMIT 8")]
    cands = [dict(r) | {"stats": json.loads(r["stats_json"]), "reasons": json.loads(r["reasons"])} for r in c.execute(
        """SELECT wallet,label,eligible,reasons,stats_json,computed_at FROM leader_stats WHERE id IN (SELECT MAX(id) FROM leader_stats
           WHERE refresh_id=(SELECT MAX(refresh_id) FROM leader_stats) GROUP BY wallet) ORDER BY id""")]
    for x in cands: x.pop("stats_json", None); x["stats"].pop("coverage", None)
    ws = set(r["wallet"] for r in c.execute("SELECT wallet FROM wallet_history WHERE priority IS NOT NULL")) | \
         set(r["wallet"] for r in c.execute("SELECT wallet FROM watch_cursor"))
    pri = {r["wallet"]: (r["priority"], r["label"]) for r in c.execute("SELECT wallet,priority,label FROM wallet_history")}
    qual = {x["wallet"]: x["stats"].get("qualification") for x in cands}
    coverage = sorted([leaders.coverage(c, w) | {"wallet": w, "label": (pri.get(w) or (None, None))[1], "qualification": qual.get(w, "WATCH(open position/legacy)")}
                       for w in ws], key=lambda r: ((pri.get(r.get("wallet")) or (99,))[0] if (pri.get(r.get("wallet")) or (None,))[0] is not None else 99))
    qok, qnote = evaluation.original_qualification(c)
    sels = [dict(r) for r in c.execute("SELECT version,published_at,status,rules_version,classification,source FROM selections ORDER BY published_at DESC LIMIT 6")]
    trial = {"original": "ACTIVE" if qok else "BLOCKED", "detail": qnote, "exploratory_selections": sum(1 for x in sels if x["classification"] != "ORIGINAL"),
             "windows": [dict(r) for r in c.execute("SELECT id,strategy,kind,classification,original_kind,rules_version,started_at,ended_at FROM eval_windows ORDER BY id DESC LIMIT 10")]}
    faults = [dict(r) for r in c.execute("SELECT * FROM faults ORDER BY id DESC LIMIT 25")]
    tl = leaders.test_lane_status(c)
    tl["metrics"] = evaluation.metrics(c, config.TEST_STRATEGY)
    funnels = {s: evaluation.funnel(c, s) for s in config.ALL_STRATEGIES}
    helius = db.helius_usage_summary(c)
    scout = leaders.latest_scout_summary(c)
    grok_gate = {"approved": grokmod.manual_approved(c), "hard_cap_usd": grokmod.hard_cap_usd(c)}
    hb = db.get_control(c, "heartbeat_at")
    return {"now": now(), "heartbeat_at": float(hb) if hb else None, "mode": live_gate.get_mode(c), "valid_modes": list(live_gate.VALID_MODES), "live_gate": live_gate.evaluate_live_gate(c), "ledgers": {"paper": db.ledger_summary(c, "paper"), "live": db.ledger_summary(c, "live")}, "dual_cost_models": _dual_cost_models(c), "jupiter_docs": executor.JUPITER_DOCS_VERIFIED, "live_execution": config.LIVE_EXECUTION_STATUS, "rules_version": config.RULES_VERSION,
            "entries_paused": db.get_control(c, "entries_paused") == "1", "last_start": db.get_control(c, "last_start"),
            "components": st, "selection": sel, "coverage": coverage, "trial": trial, "selections": sels,
            "comparison": evaluation.compare(c), "candidates": cands, "refreshes": refs,
            "metrics": {s: evaluation.metrics(c, s) for s in config.STRATEGIES},
            "test_lane": tl, "funnels": funnels, "helius": helius, "db_size": db.db_size_summary(), "monitoring": {"mode": db.get_control(c, "monitoring_mode", "websocket+60s_backup"), "ws": json.loads(db.get_control(c, "ws_status_json") or "{}")}, "scout": scout, "grok_gate": grok_gate,
            "positions": pos, "decisions": dec, "events": evs, "faults": faults, "rules": config.RULES}

PAGE = open(os.path.join(os.path.dirname(__file__), "dashboard.html")).read() if os.path.exists(os.path.join(os.path.dirname(__file__), "dashboard.html")) else "<h1>missing dashboard.html</h1>"

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path); c = db.connect()
        try:
            if u.path == "/": return self._send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/api/state": return self._send(200, json.dumps(state(c), default=str))
            if u.path == "/api/trace":
                eid = int(parse_qs(u.query).get("event", ["0"])[0]); t = tr.trace(c, eid)
                return self._send(200 if t else 404, json.dumps(t, default=str))
            self._send(404, "{}")
        finally: c.close()
    def _read_json(self):
        try:
            ln = int(self.headers.get("Content-Length") or 0)
            if ln <= 0: return {}
            return json.loads(self.rfile.read(ln).decode("utf-8"))
        except Exception:
            return {}
    def do_POST(self):
        u = urlparse(self.path); c = db.connect()
        try:
            body = self._read_json()
            if u.path in ("/api/pause", "/api/resume"):
                db.set_control(c, "entries_paused", "1" if u.path.endswith("pause") else "0", "dashboard")
                return self._send(200, json.dumps({"entries_paused": u.path.endswith("pause"), "mode": live_gate.get_mode(c)}))
            if u.path == "/api/emergency/stop-entries":
                return self._send(200, json.dumps(live_gate.emergency_stop_entries(c, actor="dashboard")))
            if u.path == "/api/emergency/sell-all":
                if body.get("confirm") != live_gate.SELL_ALL_CONFIRM_TEXT:
                    return self._send(400, json.dumps({"ok": False, "error": "confirmation required: send confirm='SELL_ALL'"}))
                jup = JupiterClient()
                return self._send(200, json.dumps(exits.sell_all_open_positions(c, jup, actor="dashboard"), default=str))
            if u.path == "/api/mode":
                target = str(body.get("mode") or "").upper()
                if target not in live_gate.VALID_MODES:
                    return self._send(400, json.dumps({"ok": False, "error": "invalid mode"}))
                ok, info = live_gate.set_mode(c, target, actor="dashboard")
                return self._send(200 if ok else 403, json.dumps({"ok": ok, **info}))
            if u.path == "/api/live/unlock":
                ok, info = live_gate.unlock_live(c, typed_text=str(body.get("typed_text") or ""), actor="dashboard")
                return self._send(200 if ok else 403, json.dumps({"ok": ok, **info}))
            self._send(404, "{}")
        finally: c.close()

def serve():
    ThreadingHTTPServer((config.DASHBOARD_HOST, config.DASHBOARD_PORT), H).serve_forever()
