"""Leader watcher: polls RPC every 8s for new signatures of watched wallets
(qualified leaders + leaders of open positions; bounded watch-only fallback only when no leaders are qualified).
First poll of a wallet sets the cursor WITHOUT backfilling (history is the backfill thread's job).
No silent skips (t1u): every non-failed signature newer than the cursor is paged with `before` (limit 1000)
and logged durably in sig_log as PENDING before the fetch cursor advances; if the per-poll page
cap is hit, paging state is persisted and the cursor does NOT move. Pending signatures are
decoded oldest-first under a per-poll budget; the backlog is shown as catchup_status.
Dedup = UNIQUE(chain,wallet,sig,mint,side)."""
import json
from . import config, db
from .solana import sanitize_secret
from .leaders import active_selection, _log_sigs, decode_sig, decode_batch_enhanced
from .util import now

def watched_wallets(c):
    from .leaders import test_lane_status
    sel = active_selection(c)
    w = {}
    for r in c.execute("SELECT DISTINCT leader_wallet FROM positions WHERE state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0"):
        w[r["leader_wallet"]] = "open_position"
    for l in (sel["leaders"] if sel else []): w.setdefault(l["wallet"], "selection")
    tl = test_lane_status(c)
    if tl["active"] and tl["wallets"]:
        for tw in tl["wallets"]:
            w.setdefault(tw["wallet"], "test_lane")
    elif not (sel and sel.get("leaders")):
        for l in (sel.get("watch") or [] if sel else [])[:3]:
            w.setdefault(l["wallet"], "watch_only")
    return w, sel

def ingest_trade(c, wallet, tr, sol_usd, sel_version, source="solana_rpc", detected_at=None):
    usd = tr["quote_amount"] * (sol_usd if tr["quote_asset"] == "SOL" else 1.0)
    cur = c.execute("""INSERT OR IGNORE INTO events(chain,leader_wallet,signature,mint,side,token_qty,leader_pre_qty,leader_post_qty,
        quote_asset,quote_amount,usd_value,leader_price_usd,block_time,slot,received_at,source,selection_version)
        VALUES('solana',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (wallet, tr["signature"], tr["mint"], tr["side"], tr["token_qty"], tr["leader_pre_qty"], tr["leader_post_qty"],
         tr["quote_asset"], tr["quote_amount"], usd, usd / tr["token_qty"] if tr["token_qty"] else None,
         tr["block_time"], tr["slot"], detected_at if detected_at is not None else now(), source, sel_version))
    return cur.rowcount == 1   # False -> duplicate, ignored

PAGE = 1000; MAX_PAGES_PER_POLL = 3; DECODE_BUDGET = 30

def _discover(c, rpc, w, wc):
    """Page all signatures newer than the cursor into sig_log. Returns True when discovery is complete."""
    before = wc["page_before"]; pages = 0
    while pages < MAX_PAGES_PER_POLL:
        page = rpc.signatures(w, limit=PAGE, before=before, until=wc["last_signature"])
        pages += 1
        if page and not before and not wc["session_head"]:
            c.execute("UPDATE watch_cursor SET session_head=?, session_head_slot=? WHERE wallet=?", (page[0]["signature"], page[0]["slot"], w))
            wc = c.execute("SELECT * FROM watch_cursor WHERE wallet=?", (w,)).fetchone()
        _log_sigs(c, w, page, "live")
        if len(page) < PAGE:
            if wc["session_head"]:   # all signatures between old cursor and session head are durably logged
                c.execute("""UPDATE watch_cursor SET last_signature=session_head, last_slot=session_head_slot, session_head=NULL,
                    session_head_slot=NULL, page_before=NULL, backlog_pages=0 WHERE wallet=?""", (w,))
            return True
        before = page[-1]["signature"]
        c.execute("UPDATE watch_cursor SET page_before=?, backlog_pages=COALESCE(backlog_pages,0)+1 WHERE wallet=?", (before, w))
    return False

def poll_once(c, rpc, jup, log=None):
    wallets, sel = watched_wallets(c); new = 0; errors = []
    sel_version = sel["version"] if sel else None
    sol_usd = None
    for w in wallets:
        budget = DECODE_BUDGET
        try:
            wc = c.execute("SELECT * FROM watch_cursor WHERE wallet=?", (w,)).fetchone()
            if not wc or not wc["last_signature"]:
                page = rpc.signatures(w, limit=1)
                c.execute("INSERT OR REPLACE INTO watch_cursor(wallet,last_signature,last_slot,last_poll_ok,last_error,catchup_status) VALUES(?,?,?,?,NULL,?)",
                          (w, page[0]["signature"] if page else None, page[0]["slot"] if page else None, now(),
                           "LIVE_FROM_FIRST_POLL" if page else "NO_SIGNATURES_YET"))
                continue
            complete = _discover(c, rpc, w, wc)
            pend = c.execute("SELECT signature,fetched_at FROM sig_log WHERE wallet=? AND source='live' AND status IN ('PENDING','DECODE_ERROR') ORDER BY slot, signature LIMIT ?",
                             (w, budget)).fetchall()
            if pend and len(pend) > 5 and getattr(rpc, "has_enhanced", False):
                if sol_usd is None: sol_usd = jup.sol_usd()
                det_map = {r["signature"]: r["fetched_at"] for r in pend}
                decode_batch_enhanced(c, rpc, w, [r["signature"] for r in pend])
                for r in pend:
                    row = c.execute("SELECT trades_json FROM sig_log WHERE wallet=? AND signature=?", (w, r["signature"])).fetchone()
                    if row and row["trades_json"]:
                        for tr in json.loads(row["trades_json"]):
                            if ingest_trade(c, w, tr, sol_usd, sel_version, source=getattr(rpc, "provider", "solana_rpc"), detected_at=det_map[r["signature"]]):
                                new += 1
                                if log: log.info("event %s %s %s $%.0f", w[:6], tr["side"], tr["mint"][:6],
                                                 tr["quote_amount"] * (sol_usd if tr["quote_asset"] == "SOL" else 1.0))
            else:
                for r in pend:
                    if budget <= 0: break
                    budget -= 1
                    if sol_usd is None: sol_usd = jup.sol_usd()
                    trs, _ = decode_sig(c, rpc, w, r["signature"])
                    for tr in trs:
                        if ingest_trade(c, w, tr, sol_usd, sel_version, source=getattr(rpc, "provider", "solana_rpc"), detected_at=r["fetched_at"]):
                            new += 1
                            if log: log.info("event %s %s %s $%.0f", w[:6], tr["side"], tr["mint"][:6],
                                             tr["quote_amount"] * (sol_usd if tr["quote_asset"] == "SOL" else 1.0))
            left = c.execute("SELECT COUNT(*) FROM sig_log WHERE wallet=? AND source='live' AND status IN ('PENDING','DECODE_ERROR')", (w,)).fetchone()[0]
            st = ("PAGING_BACKLOG(cursor held)" if not complete else "CAUGHT_UP" if left == 0 else f"DECODE_BACKLOG:{left}")
            c.execute("UPDATE watch_cursor SET last_poll_ok=?, last_error=NULL, catchup_status=? WHERE wallet=?", (now(), st, w))
        except Exception as e:
            msg = sanitize_secret(e)
            c.execute("UPDATE watch_cursor SET last_error=? WHERE wallet=?", (msg[:300], w))
            db.fault(c, "watcher", f"{w[:8]}: {msg}")
            errors.append(f"{w[:8]}: {msg}")
    return new, len(wallets), errors
