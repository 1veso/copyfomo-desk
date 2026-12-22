"""Honest evaluation: commissioning vs forward-paper coverage, equity, metrics."""
import json, statistics
from . import config, db
from .leaders import active_selection
from .util import now

STALE = {"watcher": 120, "rugcheck": 1200, "jupiter": 300, "exits": 120, "grok": 1800}

def component_status(c):
    t = now(); st = {}
    for r in c.execute("SELECT * FROM health"):
        fresh = t - r["updated_at"] <= STALE.get(r["component"], 600)
        st[r["component"]] = {"status": r["status"] if fresh else "STALE", "detail": r["detail"], "updated_at": r["updated_at"]}
    sel = active_selection(c)
    st["selection"] = {"status": "OK" if sel and sel["status"] == "OK" else ("EMPTY" if sel else "NONE"),
                       "detail": sel["version"] if sel else "no active (expired or never published)"}
    return st

def functional(st, strategy):
    E = config.RULES["evaluation"]
    req = list(E["forward_requires"]) + (E["forward_requires_grok"] if strategy == "grok" else [])
    missing = [k for k in req if (st.get(k) or {}).get("status") != "OK"]
    return not missing, missing

def original_qualification(c):
    """Original-strategy trial gate: an ORIGINAL selection under the current rules with >=1 qualified leader."""
    E = config.RULES["evaluation"]; sel = active_selection(c)
    if not sel: return False, "BLOCKED: no active selection"
    if sel.get("classification", "ORIGINAL") != "ORIGINAL" or sel.get("rules_version") != config.RULES_VERSION:
        return False, f"BLOCKED: active selection is {sel.get('classification')} / {sel.get('rules_version')}"
    n = len(sel["leaders"])
    if n < E["forward_requires_qualified_leaders"]:
        return False, f"BLOCKED: {n} qualified leaders (need >= {E['forward_requires_qualified_leaders']}); missing on-chain 7d evidence"
    return True, f"OK: {n} qualified leaders"

def coverage_tick(c):
    st = component_status(c); m = int(now() // 60)
    qok, qnote = original_qualification(c)
    st["original_qualification"] = {"status": "OK" if qok else "BLOCKED", "detail": qnote}
    for s in config.STRATEGIES:
        ok, missing = functional(st, s)
        if not qok: missing = missing + ["original_qualification"]; ok = False
        c.execute("INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?)", (m, s, int(ok), ",".join(missing), config.RULES_VERSION))
        w = c.execute("SELECT * FROM eval_windows WHERE strategy=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1", (s,)).fetchone()
        if w and w["rules_version"] != config.RULES_VERSION:
            c.execute("UPDATE eval_windows SET ended_at=?, note=COALESCE(note,'')||' ended: rules changed' WHERE id=?", (now(), w["id"])); w = None
        if w and w["kind"] == "FORWARD" and not ok:
            c.execute("UPDATE eval_windows SET ended_at=?, note=COALESCE(note,'')||? WHERE id=?",
                      (now(), " | stopped: unhealthy or qualification lost: " + ",".join(missing), w["id"]))
            w = None
        if not w:
            kind = "FORWARD" if ok else "COMMISSIONING"
            c.execute("INSERT INTO eval_windows(strategy,kind,rules_version,started_at,note,classification) VALUES(?,?,?,?,?,?)",
                      (s, kind, config.RULES_VERSION, now(), "auto" + ("" if ok else "; missing: " + ",".join(missing)), "ORIGINAL"))
        elif w["kind"] == "COMMISSIONING" and ok:
            c.execute("UPDATE eval_windows SET ended_at=?, note=COALESCE(note,'')||' | ended: all required components functional + original qualification OK' WHERE id=?", (now(), w["id"]))
            c.execute("INSERT INTO eval_windows(strategy,kind,rules_version,started_at,note) VALUES(?,?,?,?,?)",
                      (s, "FORWARD", config.RULES_VERSION, now(), "auto-start: components functional and original qualification OK"))
    return st

def equity(c, strategy):
    cash = db.cash(c, strategy)
    res = c.execute("SELECT COALESCE(SUM(amount_usd),0) s FROM reservations WHERE strategy=? AND state='ACTIVE' AND COALESCE(archived,0)=0", (strategy,)).fetchone()["s"]
    rows = c.execute("SELECT * FROM positions WHERE strategy=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0", (strategy,)).fetchall()
    mark = sum((r["last_mark_usd"] or 0) for r in rows if r["mark_status"] == "OK" and r["state"] == "OPEN")
    unp = sum(1 for r in rows if r["mark_status"] != "OK" or r["state"] == "UNSELLABLE")
    return {"cash": cash, "reserved": res, "open_ticket": sum(r["ticket_usd"] for r in rows), "open_mark": mark,
            "unpriceable": unp, "equity": cash + mark, "valuation_complete": unp == 0,
            "equity_note": None if unp == 0 else f"{unp} position(s) valuation UNAVAILABLE - equity excludes them (not a stale mark)"}

def snapshot_equity(c):
    t = now()
    for s in config.STRATEGIES:
        e = equity(c, s)
        c.execute("INSERT OR REPLACE INTO equity_snapshots VALUES(?,?,?,?,?,?,?,?)", (t, s, e["cash"], e["reserved"], e["open_ticket"], e["open_mark"], e["unpriceable"], e["equity"]))

def metrics(c, strategy):
    start = config.RULES["paper_starting_cash_usd"]
    e = equity(c, strategy)
    eq = [r["equity"] for r in c.execute("SELECT equity FROM equity_snapshots WHERE strategy=? ORDER BY ts", (strategy,))]
    peak, dd = start, 0.0
    for v in eq:
        peak = max(peak, v); dd = min(dd, (v - peak) / peak)
    fills = c.execute("""SELECT o.kind, f.* FROM fills f JOIN orders o ON o.id=f.order_id WHERE o.strategy=? AND COALESCE(f.archived,0)=0 AND COALESCE(o.archived,0)=0""", (strategy,)).fetchall()
    dec = c.execute("SELECT verdict, stage, reason, event_to_decision_ms FROM decisions WHERE strategy=? AND COALESCE(archived,0)=0", (strategy,)).fetchall()
    rej = {}
    for d in dec:
        if d["verdict"] != "ENTER":
            k = f"{d['stage']}:{d['reason'].split(':')[0]}"; rej[k] = rej.get(k, 0) + 1
    lat = sorted(d["event_to_decision_ms"] for d in dec if d["event_to_decision_ms"] is not None)
    pos = c.execute("SELECT * FROM positions WHERE strategy=? AND COALESCE(archived,0)=0", (strategy,)).fetchall()
    chase = [((r["entry_price_usd"] / r["leader_price_usd"]) - 1) * 100 for r in pos if r["leader_price_usd"]]
    cov = c.execute("SELECT COUNT(*) n, COALESCE(SUM(functional),0) f FROM coverage WHERE strategy=? AND rules_version=?", (strategy, config.RULES_VERSION)).fetchone()
    windows = [dict(w) for w in c.execute("SELECT * FROM eval_windows WHERE strategy=? ORDER BY id", (strategy,))]
    return {"strategy": strategy, "starting_cash": start, **e, "net_pnl_usd": e["equity"] - start,
            "max_drawdown_pct": round(dd * 100, 2),
            "costs": {"venue_fee_usd": sum(f["venue_fee_usd"] for f in fills), "network_fee_usd": sum(f["network_fee_usd"] for f in fills),
                      "adverse_embedded_usd": sum(f["adverse_usd"] for f in fills),
                      "note": "adverse is embedded in fill qty/proceeds (already in cash/P&L) - not an additional charge", "status": "PROVISIONAL"},
            "grok_cost_usd": c.execute("SELECT COALESCE(SUM(cost_usd),0) s FROM grok_calls").fetchone()["s"] if strategy == "grok" else 0,
            "infra_blocked": sum(1 for d in dec if d["verdict"] == "BLOCKED"),
            "model_skips": sum(1 for d in dec if d["stage"] == "grok" and d["verdict"] == "SKIP"),
            "entries": sum(1 for d in dec if d["verdict"] == "ENTER"), "decisions": len(dec), "skipped": sum(1 for d in dec if d["verdict"] != "ENTER"),
            "rejections": dict(sorted(rej.items(), key=lambda x: -x[1])),
            "decision_ms_p50": lat[len(lat) // 2] if lat else None, "decision_ms_p95": lat[int(len(lat) * 0.95)] if lat else None,
            "avg_entry_vs_leader_pct": round(statistics.mean(chase), 2) if chase else None,
            "closed_positions": sum(1 for r in pos if r["state"] == "CLOSED"),
            "coverage_minutes_total": cov["n"], "coverage_minutes_functional": cov["f"],
            "functional_days": round(cov["f"] / 1440, 2), "windows": windows}

def compare(c):
    """Strategy comparison only over a common healthy interval: both strategies functional in the
    same minutes, same rules version, same ORIGINAL selection (identical leaders and hard checks)."""
    rows = c.execute("""SELECT a.minute FROM coverage a JOIN coverage b ON a.minute=b.minute AND b.strategy='grok'
        WHERE a.strategy='baseline' AND a.functional=1 AND b.functional=1 AND a.rules_version=? AND b.rules_version=? ORDER BY a.minute""",
                     (config.RULES_VERSION, config.RULES_VERSION)).fetchall()
    qok, qnote = original_qualification(c)
    if not rows or not qok:
        return {"status": "NO_COMMON_INTERVAL", "common_minutes": len(rows), "original_qualification": qnote,
                "note": "no comparison is reported until both strategies are healthy over the same minutes with identical leaders and hard checks"}
    minutes = {r["minute"] for r in rows}
    m0, m1 = rows[0]["minute"] * 60, (rows[-1]["minute"] + 1) * 60
    out = {"status": "OK", "common_minutes": len(rows), "from": m0, "to": m1}
    for s in config.STRATEGIES:
        d = c.execute("SELECT verdict,created_at FROM decisions WHERE strategy=? AND created_at>=? AND created_at<? AND rules_version=?",
                      (s, m0, m1, config.RULES_VERSION)).fetchall()
        counts = {}
        for r in d:
            if int(r["created_at"] // 60) in minutes: counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
        out[s] = counts
    return out


def funnel(c, strategy):
    """Per-lane decision & execution funnel (non-archived rows only)."""
    dec = c.execute("""SELECT d.verdict, d.stage, d.reason, e.side
        FROM decisions d JOIN events e ON e.id=d.event_id
        WHERE d.strategy=? AND COALESCE(d.archived,0)=0""", (strategy,)).fetchall()
    buys_seen = 0
    rej = {}
    for d in dec:
        if d["side"] != "BUY":
            continue
        buys_seen += 1
        if d["verdict"] != "ENTER":
            k = f"{d['stage']}:{(d['reason'] or '').split(':')[0]}"
            rej[k] = rej.get(k, 0) + 1
    orders_opened = c.execute(
        "SELECT COUNT(*) FROM orders WHERE strategy=? AND kind='ENTRY' AND state='FILLED' AND COALESCE(archived,0)=0",
        (strategy,)
    ).fetchone()[0]
    pos_open = c.execute(
        "SELECT COUNT(*) FROM positions WHERE strategy=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0",
        (strategy,)
    ).fetchone()[0]
    pos_closed = c.execute(
        "SELECT COUNT(*) FROM positions WHERE strategy=? AND state='CLOSED' AND COALESCE(archived,0)=0",
        (strategy,)
    ).fetchone()[0]
    return {
        "strategy": strategy,
        "lane": "TEST" if strategy == config.TEST_STRATEGY else f"MAIN:{strategy}",
        "leader_buys_seen": buys_seen,
        "rejections_by_reason": rej,
        "orders_opened": orders_opened,
        "positions_open": pos_open,
        "positions_closed": pos_closed,
    }
