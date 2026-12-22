import json
from . import db

def trace(c, event_id):
    ev = c.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not ev: return None
    out = {"event": dict(ev)}
    out["evidence"] = [dict(r) | {"summary": json.loads(r["summary_json"])} for r in c.execute("SELECT id,kind,fetched_at,ok,path,sha256,summary_json FROM evidence WHERE event_id=?", (event_id,))]
    for e in out["evidence"]: e.pop("summary_json", None)
    out["decisions"] = [dict(r) for r in c.execute("SELECT * FROM decisions WHERE event_id=?", (event_id,))]
    out["grok_calls"] = [dict(r) for r in c.execute("SELECT * FROM grok_calls WHERE event_id=?", (event_id,))]
    out["orders"] = [dict(r) for r in c.execute("SELECT id,idem_key,strategy,kind,state,error,created_at,resolved_at,position_id FROM orders WHERE event_id=?", (event_id,))]
    out["fills"] = [dict(r) for r in c.execute("SELECT f.* FROM fills f JOIN orders o ON o.id=f.order_id WHERE o.event_id=?", (event_id,))]
    pos = [dict(r) for r in c.execute("SELECT * FROM positions WHERE entry_event_id=?", (event_id,))]
    out["positions"] = pos
    out["exits"] = [dict(r) for r in c.execute("SELECT o.id,o.exit_reason,o.state,o.error,f.qty,f.net_usd,o.created_at FROM orders o LEFT JOIN fills f ON f.order_id=o.id WHERE o.kind='EXIT' AND o.position_id IN (%s)" % ",".join(str(p["id"]) for p in pos))] if pos else []
    return out
