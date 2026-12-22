"""Reproducible leader selection (t1u + live-data Helius pass).
Candidate universe: Kolscan public KOL leaderboard. The page's embedded Next.js RSC payload
(`initLeaderboard`) carries 50 rows each for the Daily (1), Weekly (7) and Monthly (30)
timeframes; we combine deduplicated Weekly/Monthly/Daily positive-PnL candidates (Weekly first)
for candidate ordering. Kolscan numbers are CONTEXT ONLY: its wins/losses are per-token counts
and profit can include unrealized holdings (docs/kolscan_semantics.md), so they are never
qualification evidence.
Qualification uses only the wallet's own on-chain 7d history (paginated
getSignaturesForAddress + Helius Enhanced Transactions / getTransaction). Missing/incomplete
evidence -> BLOCKED_UNKNOWN (watch-only), never a pass. Copyfomo's own fomo-trader wallets
are not public."""
import json, os, re, statistics, time
from . import config, db
from .jupiter import confirm_no_sell_route
from .util import http_text, now, sha, iso
from .solana import parse_swaps, parse_helius_swaps, sanitize_secret, find_token_account_in_tx, parse_token_inbound

KOLSCAN = "https://kolscan.io/leaderboard"
ROW = re.compile(r'href="/account/([1-9A-HJ-NP-Za-km-z]{32,44})\?timeframe=\d"[^>]*>.*?<h1[^>]*>([^<]*)</h1>.*?'
                 r'var\(--buy-color\);margin-right:2px">(\d+)</p>/<p[^>]*>(\d+)</p>.*?<h1>([+\-][\d,\.]+)<!-- --> <!-- -->Sol</h1>', re.S)
PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
NOT_SIGNED = ("leader_not_signer", "wallet_not_in_keys", "tx_not_found")
ANCHOR_ROLL_AGE_S = 12 * 3600

def parse_kolscan(html):
    """Legacy: server-rendered HTML rows (Daily window only)."""
    out, seen = [], set()
    for w, name, wins, losses, pnl in ROW.findall(html):
        if w in seen: continue
        seen.add(w)
        out.append({"wallet": w, "label": name.strip(), "kolscan_wins": int(wins), "kolscan_losses": int(losses),
                    "kolscan_pnl_sol": float(pnl.replace(",", "")), "timeframe": 1})
    return out

def parse_kolscan_rsc(html):
    """All timeframes from the embedded RSC flight payload. Returns {timeframe: [rows]}."""
    flight = "".join(json.loads(m) for m in PUSH.findall(html))
    i = flight.find('"initLeaderboard":[')
    if i < 0: return {}
    arr, _ = json.JSONDecoder().raw_decode(flight[i + len('"initLeaderboard":'):])
    out = {}
    for r in arr:
        if not isinstance(r, dict) or not r.get("wallet_address"): continue
        out.setdefault(int(r.get("timeframe") or 0), []).append(
            {"wallet": r["wallet_address"], "label": (r.get("name") or "").strip(), "kolscan_wins": int(r.get("wins") or 0),
             "kolscan_losses": int(r.get("losses") or 0), "kolscan_pnl_sol": float(r.get("profit") or 0), "timeframe": int(r.get("timeframe") or 0)})
    return out

def snapshot_candidates(c, fetch=http_text):
    html = fetch(KOLSCAN); t = now()
    S = config.RULES["selection"]
    tfs = parse_kolscan_rsc(html)
    seen, rows = set(), []
    for tf in S.get("candidate_timeframes", [S["candidate_timeframe_days"]]):
        for r in (tfs.get(tf) or []):
            if r["wallet"] not in seen:
                seen.add(r["wallet"]); rows.append(r)
    src = f"kolscan_leaderboard_rsc_tf{S['candidate_timeframe_days']}"
    if not rows:
        rows = parse_kolscan(html); src = "kolscan_leaderboard_html_daily_FALLBACK"
    os.makedirs(config.EVIDENCE_DIR, exist_ok=True)
    h = sha(html.encode()); p = os.path.join(config.EVIDENCE_DIR, f"kolscan_{int(t)}_{h[:10]}.html")
    open(p, "w").write(html)
    cur = c.execute("INSERT INTO source_snapshots(source,url,fetched_at,sha256,path,n_items) VALUES(?,?,?,?,?,?)",
                    (src + " " + json.dumps({k: len(v) for k, v in tfs.items()}), KOLSCAN, t, h, p, len(rows)))
    return cur.lastrowid, rows

def prescreen(rows, n, R=None):
    """Candidate ORDER/filter only (not qualification): positive Kolscan profit, prioritizing
    realistic win-rate candidates (wins>=15 and WR>=45%) then remaining positive-PnL candidates."""
    ok = [r for r in rows if r["kolscan_pnl_sol"] > 0]
    def _key(r):
        w, l = r.get("kolscan_wins") or 0, r.get("kolscan_losses") or 0
        wr = w / (w + l) if (w + l) else 0.0
        promising = 0 if (w >= 15 and wr >= 0.45) else 1
        return (promising, -wr if promising == 0 else 0.0, -r["kolscan_pnl_sol"], r["wallet"])
    ok.sort(key=_key)
    return ok[:n]

# ---------------- on-chain 7d history (paginated, resumable, no silent gaps) ----------------
def ensure_history(c, wallet, label, priority, kolscan, t=None):
    t = t or now(); W = config.RULES["trader"]["window_days"] * 86400
    cur = c.execute("SELECT anchor_end FROM wallet_history WHERE wallet=?", (wallet,)).fetchone()
    if cur is None:
        c.execute("""INSERT INTO wallet_history(wallet,label,anchor_end,window_start,priority,started_at,updated_at,kolscan_json)
            VALUES(?,?,?,?,?,?,?,?)""", (wallet, label, t, t - W, priority, t, t, json.dumps(kolscan)))
    elif not cur["anchor_end"] or (t - cur["anchor_end"]) > ANCHOR_ROLL_AGE_S:
        # Roll trailing 7-day window forward cleanly; already-decoded sig_log rows in the overlap remain cached.
        c.execute("""UPDATE wallet_history SET label=?, anchor_end=?, window_start=?, priority=?,
            pages=0, sigs_total=0, sigs_in_window=0, failed_sigs=0, oldest_ts=NULL, newest_ts=NULL,
            before_cursor=NULL, paging_complete=0, stop_reason=NULL, last_error=NULL,
            updated_at=?, kolscan_json=? WHERE wallet=?""",
            (label, t, t - W, priority, t, json.dumps(kolscan), wallet))
    else:
        c.execute("UPDATE wallet_history SET priority=?, label=?, kolscan_json=? WHERE wallet=?",
                  (priority, label, json.dumps(kolscan), wallet))

def _log_sigs(c, wallet, page, source):
    """Log non-failed signatures durably in sig_log. Failed spam txs are counted, not stored
    individually, to prevent multi-GB sig_log bloat from sniper/copy-bot spam."""
    n = 0
    with db.tx(c):
        for s in page:
            if s.get("err") is not None:
                continue
            n += c.execute("""INSERT OR IGNORE INTO sig_log(wallet,signature,source,block_time,slot,sig_err,status,fetched_at)
                VALUES(?,?,?,?,?,?,?,?)""", (wallet, s["signature"], source, s.get("blockTime"), s.get("slot"), 0,
                                             "PENDING", now())).rowcount
    return n

def decode_sig(c, rpc, wallet, sig):
    """Decode one logged signature; returns trades. Errors are recorded, never silently skipped."""
    try:
        tx = rpc.transaction(sig)
        if tx is None: raise RuntimeError("tx_not_found: RPC returned null; decode retained for retry")
        trs, why = parse_swaps(tx, wallet)
    except Exception as e:
        c.execute("UPDATE sig_log SET status='DECODE_ERROR', reason=?, decoded_at=? WHERE wallet=? AND signature=?",
                  (sanitize_secret(e)[:200], now(), wallet, sig)); raise
    trs = [x for x in trs if x["mint"] not in config.QUOTE_MINTS]
    c.execute("UPDATE sig_log SET status='DECODED', reason=?, n_trades=?, sides=?, trades_json=?, decoded_at=? WHERE wallet=? AND signature=?",
              (why, len(trs), ",".join(x["side"] for x in trs), json.dumps(trs) if trs else None, now(), wallet, sig))
    return trs, why

def decode_batch_enhanced(c, rpc, wallet, sigs):
    """Batch decode up to 100 signatures via Helius Enhanced Transactions API."""
    txs = rpc.enhanced_transactions(sigs)
    by_sig = {tx.get("signature"): tx for tx in txs if isinstance(tx, dict) and tx.get("signature")}
    n = 0; t = now()
    with db.tx(c):
        for sig in sigs:
            tx = by_sig.get(sig)
            if tx is None:
                c.execute("UPDATE sig_log SET status='DECODE_ERROR', reason=?, decoded_at=? WHERE wallet=? AND signature=?",
                          ("tx_not_found: enhanced API omitted signature", t, wallet, sig))
                continue
            trs, why = parse_helius_swaps(tx, wallet)
            trs = [x for x in trs if x["mint"] not in config.QUOTE_MINTS]
            c.execute("UPDATE sig_log SET status='DECODED', reason=?, n_trades=?, sides=?, trades_json=?, decoded_at=? WHERE wallet=? AND signature=?",
                      (why, len(trs), ",".join(x["side"] for x in trs), json.dumps(trs) if trs else None, t, wallet, sig))
            n += 1
    return n

def history_step(c, rpc, decode_batch=10, log=None):
    """One bounded unit of backfill work for the highest-priority incomplete wallet.
    Phase 1: page signatures with `before` until the page reaches window_start, history ends,
    or the spam/volume safety cap is reached.
    Phase 2: decode every non-failed in-window signature (any source). Returns a short status string."""
    H = config.RULES["history"]
    max_pages = H.get("max_pages_per_wallet", 12)
    h = c.execute("""SELECT * FROM wallet_history WHERE priority IS NOT NULL
        AND COALESCE(stop_reason,'') != 'volume_cap_exceeded'
        AND (paging_complete=0 OR EXISTS(SELECT 1 FROM sig_log s
            WHERE s.wallet=wallet_history.wallet AND s.status IN ('PENDING','DECODE_ERROR')
              AND s.block_time>=wallet_history.window_start AND s.block_time<=wallet_history.anchor_end))
        ORDER BY updated_at, priority LIMIT 1""").fetchone()
    if not h: return "idle"
    w = h["wallet"]
    if not h["paging_complete"]:
        try:
            page = rpc.signatures(w, limit=H["page_limit"], before=h["before_cursor"])
        except Exception as e:
            msg = sanitize_secret(e)
            c.execute("UPDATE wallet_history SET last_error=?, stop_reason=?, updated_at=? WHERE wallet=?",
                      (msg[:300], "rpc_error_retrying:" + msg[:120], now(), w)); return "page_error"
        _log_sigs(c, w, page, "history")
        if not page:
            c.execute("UPDATE wallet_history SET paging_complete=1, stop_reason='end_of_history(empty page)', updated_at=? WHERE wallet=?", (now(), w))
            return "paged_end"
        oldest = page[-1].get("blockTime"); newest = page[0].get("blockTime")
        inwin = sum(1 for s in page if (s.get("blockTime") or 0) >= h["window_start"])
        failed_pg = sum(1 for s in page if s.get("err") is not None)
        new_pages = (h["pages"] or 0) + 1
        done = (oldest is not None and oldest < h["window_start"]) or len(page) < H["page_limit"]
        reason = ("reached_window_start" if oldest is not None and oldest < h["window_start"] else "end_of_history(short page)") if done else None
        # Guard against spam-attacked/MEV wallets (e.g. 99% failed txs covering <12h after 4 pages, or >max_pages)
        if not done:
            span_h = ((h["newest_ts"] or newest or 0) - (oldest or 0)) / 3600.0 if oldest else 0.0
            total_failed = (h["failed_sigs"] or 0) + failed_pg
            total_sigs = (h["sigs_total"] or 0) + len(page)
            if new_pages >= max_pages or (new_pages >= 4 and span_h < 12.0 and total_failed > 0.9 * total_sigs):
                reason = "volume_cap_exceeded"
        c.execute("""UPDATE wallet_history SET pages=?, sigs_total=sigs_total+?, sigs_in_window=sigs_in_window+?,
            failed_sigs=COALESCE(failed_sigs,0)+?, oldest_ts=?,
            newest_ts=COALESCE(newest_ts,?), before_cursor=?, paging_complete=?, stop_reason=?, last_error=NULL, updated_at=? WHERE wallet=?""",
                  (new_pages, len(page), inwin, failed_pg, oldest, newest, page[-1]["signature"], int(done), reason, now(), w))
        return "paged_cap" if reason == "volume_cap_exceeded" else "paged"
    batch_sz = 100 if getattr(rpc, "has_enhanced", False) else decode_batch
    rows = c.execute("""SELECT signature FROM sig_log WHERE wallet=? AND status IN ('PENDING','DECODE_ERROR')
        AND block_time>=? AND block_time<=? ORDER BY slot DESC LIMIT ?""",
                     (w, h["window_start"], h["anchor_end"], batch_sz)).fetchall()
    if not rows:
        c.execute("UPDATE wallet_history SET updated_at=? WHERE wallet=?", (now(), w))
        return "decoded:0"
    if getattr(rpc, "has_enhanced", False):
        try:
            n = decode_batch_enhanced(c, rpc, w, [r["signature"] for r in rows])
            c.execute("UPDATE wallet_history SET updated_at=?, last_error=NULL WHERE wallet=?", (now(), w))
            return f"decoded_enhanced:{n}"
        except Exception as e:
            msg = sanitize_secret(e)
            c.execute("UPDATE wallet_history SET last_error=?, updated_at=? WHERE wallet=?", (msg[:300], now(), w))
            if log: log.warning("history enhanced decode %s: %s", w[:8], msg)
            return "decode_error"
    n = 0
    for r in rows:
        try: decode_sig(c, rpc, w, r["signature"]); n += 1
        except Exception as e:
            c.execute("UPDATE wallet_history SET last_error=?, updated_at=? WHERE wallet=?", (sanitize_secret(e)[:300], now(), w))
            if log: log.warning("history decode %s %s: %s", w[:8], r["signature"][:10], sanitize_secret(e))
            break
    c.execute("UPDATE wallet_history SET updated_at=? WHERE wallet=?", (now(), w))
    return f"decoded:{n}"

def coverage(c, wallet):
    """Per-wallet signature/decode/swap/cursor accounting. Used on dashboard and in evidence exports."""
    h = c.execute("SELECT * FROM wallet_history WHERE wallet=?", (wallet,)).fetchone()
    out = {"wallet": wallet}
    for src in ("history", "live"):
        q = "SELECT status,reason,sides,COUNT(*) n,COALESCE(SUM(n_trades),0) trades FROM sig_log WHERE wallet=?"
        a = [wallet]
        if src == "history" and h:
            q += " AND block_time>=? AND block_time<=?"; a.extend([h["window_start"], h["anchor_end"]])
        else: q += " AND source=?"; a.append(src)
        st = {"fetched": 0, "failed_tx": 0, "pending": 0, "decode_errors": 0, "decoded": 0, "leader_signed": 0, "verified_swaps": 0,
              "buys": 0, "sells": 0, "rejected": {}}
        q += " GROUP BY status,reason,sides"
        for r in c.execute(q, a):
            st["fetched"] += r["n"]
            if r["status"] == "SKIPPED_FAILED_TX": st["failed_tx"] += r["n"]
            elif r["status"] == "PENDING": st["pending"] += r["n"]
            elif r["status"] == "DECODE_ERROR": st["decode_errors"] += r["n"]
            elif r["status"] == "DECODED":
                st["decoded"] += r["n"]
                if r["reason"] not in NOT_SIGNED: st["leader_signed"] += r["n"]
                if r["trades"]:
                    st["verified_swaps"] += r["trades"]; sd = (r["sides"] or "").split(",")
                    st["buys"] += sd.count("BUY") * r["n"]; st["sells"] += sd.count("SELL") * r["n"]
                else: st["rejected"][r["reason"]] = st["rejected"].get(r["reason"], 0) + r["n"]
        if src == "history" and h and (h["failed_sigs"] or 0):
            st["failed_tx"] += h["failed_sigs"]
            st["fetched"] += h["failed_sigs"]
        need = st["fetched"] - st["failed_tx"]
        st["decode_coverage_pct"] = round(100 * st["decoded"] / need, 2) if need else None
        out[src] = st
    if h:
        out["history_window"] = {"start": h["window_start"], "end": h["anchor_end"], "pages": h["pages"], "sigs_paged": h["sigs_total"],
                                 "oldest_covered": h["oldest_ts"], "paging_complete": bool(h["paging_complete"]), "stop_reason": h["stop_reason"],
                                 "last_error": h["last_error"], "priority": h["priority"]}
    wc = c.execute("SELECT * FROM watch_cursor WHERE wallet=?", (wallet,)).fetchone()
    if wc: out["cursor"] = {k: wc[k] for k in wc.keys() if k != "wallet"}
    return out

    if wc: out["cursor"] = {k: wc[k] for k in wc.keys() if k != "wallet"}
    return out

def _fetch_mark_prices(c, jup, wallet, start_ts, end_ts):
    """Fetch Jupiter USD mark prices for all tokens traded in-window by wallet."""
    mints = set()
    for r in c.execute("SELECT trades_json FROM sig_log WHERE wallet=? AND n_trades>0 AND block_time>=? AND block_time<=?",
                       (wallet, start_ts, end_ts)):
        for x in json.loads(r["trades_json"]):
            if x.get("mint"): mints.add(x["mint"])
    if not mints: return {}
    mp = {}; ml = sorted(mints)
    for i in range(0, len(ml), 50):
        try:
            pr = jup.prices(ml[i:i+50])
            for m, v in (pr or {}).items():
                if isinstance(v, dict):
                    p = v.get("usdPrice") if v.get("usdPrice") is not None else v.get("usd")
                    if p is not None: mp[m] = float(p)
                elif isinstance(v, (int, float)): mp[m] = float(v)
        except Exception:
            pass
    return mp

def resolve_unmatched_sell_origin(c, rpc, wallet, mint, sell_sigs, sol_usd, window_start=0):
    """v4: Inspect full history of the wallet's token account for mint to classify an unmatched sell:
      - BUY: earlier buy found -> real cost basis (win or loss)
      - TRANSFER_OR_AIRDROP: arrived via transfer/airdrop -> exclude from wins/PnL/count, display explicitly, block if >1% of total sell proceeds
      - UNCLEAR: origin still unclear -> UNKNOWN (blocks)."""
    row = c.execute("SELECT * FROM token_origin_cache WHERE wallet=? AND mint=?", (wallet, mint)).fetchone()
    if row and row["origin_type"] in ("BUY", "TRANSFER_OR_AIRDROP"):
        return dict(row)

    # 1. Check sig_log for any earlier BUY before window_start
    for r in c.execute("SELECT signature, block_time, trades_json FROM sig_log WHERE wallet=? AND n_trades>0 AND block_time<? ORDER BY block_time ASC",
                       (wallet, window_start or now())):
        for tr in json.loads(r["trades_json"] or "[]"):
            if tr.get("mint") == mint and tr.get("side") == "BUY":
                bu = tr["quote_amount"] * (sol_usd if tr["quote_asset"] == "SOL" else 1.0)
                rec = {"wallet": wallet, "mint": mint, "origin_type": "BUY", "origin_sig": tr.get("signature") or r["signature"],
                       "buy_block_time": tr.get("block_time") or r["block_time"], "buy_qty": tr["token_qty"],
                       "buy_usd": bu, "buy_quote_asset": tr["quote_asset"], "buy_quote_amount": tr["quote_amount"],
                       "token_account": None, "detail_json": json.dumps({"source": "sig_log_pre_window"}), "checked_at": now()}
                c.execute("""INSERT OR REPLACE INTO token_origin_cache VALUES(:wallet,:mint,:origin_type,:origin_sig,
                    :buy_block_time,:buy_qty,:buy_usd,:buy_quote_asset,:buy_quote_amount,:token_account,:detail_json,:checked_at)""", rec)
                return rec

    if rpc is None:
        return {"origin_type": "UNCLEAR", "detail_json": json.dumps({"reason": "no_rpc_for_origin_lookup"})}

    # Respect daily Helius credit throttle
    hu = db.helius_usage_summary(c)
    if hu.get("throttle_scout"):
        return {"origin_type": "UNCLEAR", "detail_json": json.dumps({"reason": "helius_credit_throttled"})}

    # 2. Find exact token account (ATA) from the sell tx or getTokenAccountsByOwner
    token_acct = None
    try:
        if sell_sigs:
            stx = rpc.transaction(sell_sigs[0])
            token_acct = find_token_account_in_tx(stx, wallet, mint)
        if not token_acct and hasattr(rpc, "token_accounts_by_owner"):
            accts = rpc.token_accounts_by_owner(wallet, mint)
            if accts: token_acct = accts[0]
    except Exception as e:
        return {"origin_type": "UNCLEAR", "detail_json": json.dumps({"reason": "ata_lookup_error", "error": sanitize_secret(e)[:120]})}

    if not token_acct:
        return {"origin_type": "UNCLEAR", "detail_json": json.dumps({"reason": "token_account_not_found"})}

    # 3. Page full history of that token account (up to 5 pages = 500 sigs)
    all_sigs = []
    before = None
    complete = False
    try:
        for _ in range(5):
            pg = rpc.signatures(token_acct, limit=100, before=before)
            if not pg:
                complete = True; break
            all_sigs.extend(pg)
            if len(pg) < 100:
                complete = True; break
            before = pg[-1]["signature"]
    except Exception as e:
        return {"origin_type": "UNCLEAR", "token_account": token_acct,
                "detail_json": json.dumps({"reason": "ata_paging_error", "error": sanitize_secret(e)[:120]})}

    if not complete:
        return {"origin_type": "UNCLEAR", "token_account": token_acct,
                "detail_json": json.dumps({"reason": "ata_history_truncated_gt_500", "sigs": len(all_sigs)})}

    # 4. Inspect non-failed txs from oldest forward to find inbound origin(s)
    non_failed = [s for s in reversed(all_sigs) if s.get("err") is None]
    buys_found = []
    transfers_found = []
    sell_sig_set = set(sell_sigs or [])
    checked = 0
    for s in non_failed:
        sig = s.get("signature")
        if not sig or sig in sell_sig_set:
            continue
        if checked >= 30:
            break
        checked += 1
        try:
            tx = rpc.transaction(sig)
            inb = parse_token_inbound(tx, wallet, mint)
        except Exception:
            continue
        if not inb:
            continue
        if inb["origin_type"] == "BUY":
            buys_found.append(inb)
        elif inb["origin_type"] == "TRANSFER_OR_AIRDROP":
            transfers_found.append(inb)

    if buys_found:
        tot_qty = sum(b["buy_qty"] for b in buys_found)
        tot_usd = sum(b["buy_quote_amount"] * (sol_usd if b["buy_quote_asset"] == "SOL" else 1.0) for b in buys_found)
        first = buys_found[0]
        rec = {"wallet": wallet, "mint": mint, "origin_type": "BUY", "origin_sig": first["origin_sig"],
               "buy_block_time": first["buy_block_time"], "buy_qty": tot_qty, "buy_usd": tot_usd,
               "buy_quote_asset": first["buy_quote_asset"], "buy_quote_amount": sum(b["buy_quote_amount"] for b in buys_found),
               "token_account": token_acct, "detail_json": json.dumps({"n_buys": len(buys_found), "sigs": [b["origin_sig"] for b in buys_found]}),
               "checked_at": now()}
        c.execute("""INSERT OR REPLACE INTO token_origin_cache VALUES(:wallet,:mint,:origin_type,:origin_sig,
            :buy_block_time,:buy_qty,:buy_usd,:buy_quote_asset,:buy_quote_amount,:token_account,:detail_json,:checked_at)""", rec)
        return rec

    if transfers_found:
        first = transfers_found[0]
        rec = {"wallet": wallet, "mint": mint, "origin_type": "TRANSFER_OR_AIRDROP", "origin_sig": first["origin_sig"],
               "buy_block_time": first["buy_block_time"], "buy_qty": sum(t["buy_qty"] for t in transfers_found),
               "buy_usd": 0.0, "buy_quote_asset": None, "buy_quote_amount": 0.0,
               "token_account": token_acct, "detail_json": json.dumps({"n_transfers": len(transfers_found), "sigs": [t["origin_sig"] for t in transfers_found]}),
               "checked_at": now()}
        c.execute("""INSERT OR REPLACE INTO token_origin_cache VALUES(:wallet,:mint,:origin_type,:origin_sig,
            :buy_block_time,:buy_qty,:buy_usd,:buy_quote_asset,:buy_quote_amount,:token_account,:detail_json,:checked_at)""", rec)
        return rec

    return {"origin_type": "UNCLEAR", "token_account": token_acct,
            "detail_json": json.dumps({"reason": "no_inbound_found_in_ata_history", "sigs_checked": checked})}

def _resolve_open_token_routes(jup, trades, mark_prices):
    """For bought open tokens missing a Jupiter /price/v3 mark, probe Jupiter /swap/v1/quote with retry."""
    if jup is None:
        return {}
    by = {}
    for tr in trades:
        m = by.setdefault(tr["mint"], {"bq": 0.0, "sq": 0.0, "has_buy": False})
        if tr["side"] == "BUY":
            m["bq"] += tr["token_qty"]; m["has_buy"] = True
        else:
            m["sq"] += tr["token_qty"]
    route_status = {}
    for mint, m in by.items():
        if not m["has_buy"]:
            continue
        rem = m["bq"] - m["sq"]
        if rem > 1e-9 and m["sq"] < 0.9 * m["bq"] and mint not in mark_prices:
            st, val = confirm_no_sell_route(jup, mint, qty=rem, decimals=6, retries=3)
            if st == "HAS_ROUTE" and isinstance(val, (int, float)) and val > 0:
                mark_prices[mint] = float(val)
                route_status[mint] = "HAS_ROUTE"
            else:
                route_status[mint] = st  # "NO_ROUTE" or "API_ERROR"
    return route_status

def qualify(c, wallet, sol_usd, mark_prices=None, R=None, rpc=None, jup=None):
    """Returns (status, stats, reasons, missing). status: QUALIFIED | REJECTED | BLOCKED_UNKNOWN."""
    T = (R or config.RULES)["trader"]; missing = []
    cov = coverage(c, wallet); h = cov.get("history_window"); hs = cov["history"]
    if not h: return "BLOCKED_UNKNOWN", {"coverage": cov}, [], ["history_not_started"]
    if now() - h["end"] > 86400:
        missing.append("historical_anchor_stale: retained window ends more than 24h ago; current trailing window not verified")
    if not h["paging_complete"]:
        missing.append(f"signature_paging_incomplete: {h['pages']} pages / {h['sigs_paged']} sigs, oldest covered "
                       f"{iso(h['oldest_covered']) if h['oldest_covered'] else 'none'}, window starts {iso(h['start'])}"
                       + (f", stop={h['stop_reason']}" if h.get("stop_reason") else "")
                       + (f", last error {h['last_error'][:80]}" if h["last_error"] else ""))
    if hs["pending"] or hs["decode_errors"]:
        missing.append(f"decode_incomplete: {hs['decoded']}/{hs['fetched'] - hs['failed_tx']} in-window non-failed txs decoded "
                       f"({hs['pending']} pending, {hs['decode_errors']} errors)")
    if missing: return "BLOCKED_UNKNOWN", {"coverage": cov}, [], missing
    trades = []
    for r in c.execute("SELECT trades_json FROM sig_log WHERE wallet=? AND n_trades>0 AND block_time>=? AND block_time<=?",
                       (wallet, h["start"], h["end"])):
        for x in json.loads(r["trades_json"]):
            x["usd"] = x["quote_amount"] * (sol_usd if x["quote_asset"] == "SOL" else 1.0); trades.append(x)

    mp = dict(mark_prices or {})
    # v4: resolve unmatched sells via full token-account history
    origin_map = {}
    by_m = {}
    for tr in sorted(trades, key=lambda x: x["block_time"] or 0):
        by_m.setdefault(tr["mint"], {"buys": [], "sells": []})["buys" if tr["side"] == "BUY" else "sells"].append(tr)
    for mint, m in by_m.items():
        if m["sells"] and (not m["buys"] or m["sells"][0]["block_time"] < m["buys"][0]["block_time"]):
            origin_map[mint] = resolve_unmatched_sell_origin(
                c, rpc, wallet, mint, [s.get("signature") for s in m["sells"] if s.get("signature")], sol_usd, h["start"]
            )
    # v4: resolve open bought tokens without a Jupiter price
    route_status = _resolve_open_token_routes(jup, trades, mp)

    s, reasons = compute_stats(trades, 0.0, sol_usd, mp, h["end"] - h["start"], hs["leader_signed"], h["end"], R,
                               origin_map=origin_map, route_status_map=route_status)
    s["coverage"] = cov; s["evidence"] = "on-chain 7d, 100% decoded (v4)"
    if T["require_verified_leader_swap"] and not trades: reasons.append("no_verified_leader_swap")
    missing += s.get("missing_evidence", [])
    if s["top_coin_share"] is None: missing.append("top_coin_share_UNKNOWN(no profitable token in window)")
    if reasons: return "REJECTED", s, reasons, missing
    if missing: return "BLOCKED_UNKNOWN", s, [], missing
    return "QUALIFIED", s, [], []

def compute_stats(trades, fees_sol, sol_usd, mark_prices, coverage_s, n_sigs, t_now, R=None, origin_map=None, route_status_map=None):
    T = (R or config.RULES)["trader"]
    origin_map = origin_map or {}
    route_status_map = route_status_map or {}
    by = {}
    for tr in sorted(trades, key=lambda x: x["block_time"] or 0):
        m = by.setdefault(tr["mint"], {"buys": [], "sells": []})
        m["buys" if tr["side"] == "BUY" else "sells"].append(tr)
    closed = wins = open_losers = 0
    pnls = {}; holds = []; buy_sizes = []; unknown = []
    pre_window_sells = []; unmatched_sells = []; airdrop_transfer_sells = []
    resolved_prior_buys = []; no_route_full_losses = []
    total_sell_usd = sum(tr.get("usd", 0.0) for tr in trades if tr.get("side") == "SELL")
    airdrop_sell_usd = 0.0

    for mint, m in by.items():
        is_unmatched = bool(m["sells"] and (not m["buys"] or m["sells"][0]["block_time"] < m["buys"][0]["block_time"]))
        if is_unmatched:
            orig = origin_map.get(mint)
            su_all = sum(s.get("usd", 0.0) for s in m["sells"])
            if orig and orig.get("origin_type") == "BUY":
                # Buy found in token-account history -> count real win or loss
                prior_bu = float(orig.get("buy_usd") or 0.0)
                prior_bq = float(orig.get("buy_qty") or 0.0)
                prior_bt = orig.get("buy_block_time")
                bq = prior_bq + sum(b["token_qty"] for b in m["buys"])
                bu = prior_bu + sum(b["usd"] for b in m["buys"])
                sq = sum(s["token_qty"] for s in m["sells"])
                pnl = su_all - bu
                closed += 1; wins += pnl > 0
                if prior_bt and m["sells"][-1].get("block_time"):
                    holds.append(max(0.0, m["sells"][-1]["block_time"] - prior_bt))
                pnls[mint] = pnl
                resolved_prior_buys.append({"mint": mint, "origin_sig": orig.get("origin_sig"), "buy_usd": round(prior_bu, 2), "sell_usd": round(su_all, 2), "pnl_usd": round(pnl, 2)})
                continue
            elif orig and orig.get("origin_type") == "TRANSFER_OR_AIRDROP":
                # Exclude from wins, PnL, and trade count, but display explicitly!
                airdrop_sell_usd += su_all
                airdrop_transfer_sells.append({
                    "mint": mint, "origin_type": "TRANSFER_OR_AIRDROP", "origin_sig": orig.get("origin_sig"),
                    "sell_sigs": [s.get("signature") for s in m["sells"]], "sell_usd": round(su_all, 2),
                })
                continue
            else:
                pre_window_sells.append(mint)
                unmatched_sells.append({"mint": mint, "reason": "origin_unclear" if orig else "no_buy_in_window",
                                        "sell_sigs": [s.get("signature") for s in m["sells"]],
                                        "sell_usd": round(su_all, 2)})
                unknown.append("unmatched_sell_no_buy:" + mint)
                continue

        if not m["buys"]:
            # Never bought & never sold (shouldn't appear in trades, or airdrop-only) -> value 0, ignore
            continue

        assets = {tr.get("quote_asset") for tr in m["buys"] + m["sells"]}
        if "SOL" in assets and len(assets) > 1: unknown.append("historical_fx_missing_for_mixed_quotes:" + mint)
        bq = sum(b["token_qty"] for b in m["buys"]); bu = sum(b["usd"] for b in m["buys"])
        sq = sum(s["token_qty"] for s in m["sells"]); su = sum(s["usd"] for s in m["sells"])
        buy_sizes += [b["usd"] for b in m["buys"]]
        if sq >= 0.9 * bq:
            closed += 1; pnl = su - bu; wins += pnl > 0
            holds.append(m["sells"][-1]["block_time"] - m["buys"][0]["block_time"])
        else:
            px = mark_prices.get(mint)
            if px is None:
                rst = route_status_map.get(mint)
                if rst == "NO_ROUTE" and T.get("open_token_no_route_is_full_loss", True):
                    # Bought & Jupiter confirmed no sell route -> full loss
                    pnl = su - bu
                    open_losers += 1
                    no_route_full_losses.append({"mint": mint, "cost_usd": round(bu, 2), "sell_usd": round(su, 2), "loss_usd": round(pnl, 2)})
                else:
                    unknown.append("open_token_mark_missing:" + mint)
                    pnl = su - bu
            else:
                pnl = su + max(bq - sq, 0) * px - bu
                if t_now - m["buys"][0]["block_time"] > 86400 and pnl < 0: open_losers += 1
        pnls[mint] = pnl

    pos = sorted([p for p in pnls.values() if p > 0], reverse=True)
    denom = closed + open_losers
    airdrop_share = (airdrop_sell_usd / total_sell_usd) if total_sell_usd > 0 else 0.0
    med_hold_min = round(statistics.median(holds) / 60, 1) if holds else None
    s = {"n_signatures": n_sigs, "coverage_hours": round(coverage_s / 3600, 1),
         "tx_per_day": round(n_sigs / max(coverage_s / 86400, 1e-9), 1),
         "missing_evidence": unknown, "excluded_pre_window_sells": len(pre_window_sells),
         "unmatched_sells_count": len(unmatched_sells), "unmatched_sells": unmatched_sells,
         "airdrop_transfer_sells": airdrop_transfer_sells,
         "airdrop_transfer_sell_usd": round(airdrop_sell_usd, 2),
         "total_sell_usd": round(total_sell_usd, 2),
         "airdrop_transfer_sell_share": round(airdrop_share, 6),
         "resolved_prior_buys": resolved_prior_buys,
         "no_route_full_losses": no_route_full_losses,
         "n_trades": len(trades), "n_tokens": len(pnls), "closed_trades": closed, "wins": wins,
         "open_losers_counted": open_losers, "win_rate": round(wins / denom, 4) if denom else 0.0,
         "window_pnl_usd": round(sum(pnls.values()) - fees_sol * sol_usd, 2),
         "top_coin_share": round(pos[0] / sum(pos), 4) if pos else None,
         "top3_profit_share": round(sum(pos[:3]) / sum(pos), 4) if pos else None,
         "median_hold_min": med_hold_min,
         "median_hold_hours": round(med_hold_min / 60.0, 2) if med_hold_min is not None else None,
         "median_buy_usd": round(statistics.median(buy_sizes), 2) if buy_sizes else None,
         "sol_usd_used": sol_usd, "usd_basis": "SOL legs converted at refresh-time SOL/USD (approximation)"}
    reasons = []
    if s["coverage_hours"] < T.get("min_coverage_hours", 0): reasons.append("coverage_insufficient")
    if s["tx_per_day"] > T["max_tx_per_day"]: reasons.append("too_active_bot_like")
    if closed < T["min_closed_trades"]: reasons.append(f"closed<{T['min_closed_trades']}")
    if s["win_rate"] < T["min_win_rate"]: reasons.append(f"win_rate<{T['min_win_rate']}")
    if s["top_coin_share"] is not None and s["top_coin_share"] > T["max_top_coin_share"]: reasons.append("one_coin_dependence")
    if s["window_pnl_usd"] <= T["min_window_pnl_usd"]: reasons.append("pnl<=0")
    max_ad = T.get("max_airdrop_transfer_sell_share", 0.01)
    if airdrop_transfer_sells and airdrop_share > max_ad:
        reasons.append(f"airdrop_transfer_sells>{int(max_ad*100)}%")
    return s, reasons

def rank(eligible):
    return sorted(eligible, key=lambda e: (-e["stats"]["window_pnl_usd"], -e["stats"]["win_rate"], e["wallet"]))

def publish(c, refresh_id, ranked, R=None, annotations=None, watch=None, expires_at=None):
    S = (R or config.RULES)["selection"]; t = now()
    leaders = [{"wallet": e["wallet"], "label": e["label"], "stats": e["stats"]} for e in ranked[:S["max_leaders"]]]
    watch = watch or []
    ver = "sel-" + time.strftime("%Y%m%d%H%M%S", time.localtime(t)) + "-" + sha([leaders, watch])[:6]
    c.execute("""INSERT INTO selections(version,refresh_id,published_at,expires_at,status,leaders_json,rules_version,annotations_json,classification,watch_json,source)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
              (ver, refresh_id, t, expires_at or t + S["expiry_hours"] * 3600, "OK" if leaders else "EMPTY", json.dumps(leaders),
               config.RULES_VERSION, json.dumps(annotations or {}), "ORIGINAL", json.dumps(watch), S["source"]))
    return ver, leaders

def active_selection(c, t=None):
    t = t or now()
    r = c.execute("SELECT * FROM selections WHERE published_at<=? AND expires_at>? ORDER BY published_at DESC LIMIT 1", (t, t)).fetchone()
    if not r: return None
    d = dict(r); d["leaders"] = json.loads(d["leaders_json"]); d["watch"] = json.loads(d.get("watch_json") or "[]")
    d["classification"] = d.get("classification") or "ORIGINAL"; return d

def evaluate_all(c, jup, rid, log=None, rpc=None):
    """Evaluate every tracked candidate wallet against the strict v4 on-chain trader rules."""
    sol_usd = jup.sol_usd(); q = []; watch = []; smap = {}
    rows = c.execute("SELECT * FROM wallet_history WHERE priority IS NOT NULL ORDER BY priority").fetchall()
    for h in rows:
        mp = _fetch_mark_prices(c, jup, h["wallet"], h["window_start"], h["anchor_end"]) if h["paging_complete"] else {}
        st, s, rs, ms = qualify(c, h["wallet"], sol_usd, mp, rpc=rpc, jup=jup)
        s["kolscan"] = json.loads(h["kolscan_json"] or "{}")
        s["status"] = st
        c.execute("INSERT INTO leader_stats VALUES(NULL,?,?,?,?,?,?,?,?)",
                  (rid, h["wallet"], h["label"], "kolscan_leaderboard", int(st == "QUALIFIED"), json.dumps(rs + ms), json.dumps(s), now()))
        smap[h["wallet"]] = st
        if st == "QUALIFIED":
            q.append({"wallet": h["wallet"], "label": h["label"], "stats": s})
        else:
            watch.append({"wallet": h["wallet"], "label": h["label"], "qualification": st, "reasons": rs, "missing": ms})
    return rank(q), watch, smap

def refresh(c, rpc, jup, grok=None, fetch=http_text, log=None):
    """Snapshot Kolscan candidates (weekly/monthly/daily), register top N for on-chain backfill,
    and publish the current selection (EMPTY until >=1 candidate is 100% decoded and passes)."""
    H = config.RULES["history"]; S = config.RULES["selection"]; t = now()
    rid = c.execute("INSERT INTO selection_refreshes(started_at,status) VALUES(?,'RUNNING')", (t,)).lastrowid
    try:
        snap_id, rows = snapshot_candidates(c, fetch)
        cands = prescreen(rows, S["max_candidates"])
        c.execute("UPDATE selection_refreshes SET snapshot_id=?, n_candidates=? WHERE id=?", (snap_id, len(cands), rid))
        keep = {cd["wallet"] for cd in cands[:H["max_wallets"]]}
        if keep:
            c.execute("UPDATE wallet_history SET priority=NULL WHERE wallet NOT IN (%s)" % ",".join("?" * len(keep)), tuple(keep))
            for i, cd in enumerate(cands[:H["max_wallets"]]):
                ensure_history(c, cd["wallet"], cd["label"], i, {k: cd.get(k) for k in ("kolscan_wins", "kolscan_losses", "kolscan_pnl_sol", "timeframe")})
        q, watch, smap = evaluate_all(c, jup, rid, log, rpc=rpc)
        ver, ls = publish(c, rid, q, annotations={"qualification": smap}, watch=watch)
        c.execute("UPDATE selection_refreshes SET finished_at=?,status='OK',selection_version=? WHERE id=?", (now(), ver, rid))
        return ver, ls
    except Exception as e:
        c.execute("UPDATE selection_refreshes SET finished_at=?,status='FAILED',error=? WHERE id=?", (now(), str(e)[:500], rid))
        db.fault(c, "selection", f"refresh failed: {e}", "ERROR"); raise

def requalify(c, jup, log=None, rpc=None):
    """Re-run strict v4 qualification on current decoded history; republishes if the qualified set changed."""
    cur = active_selection(c)
    if not cur: return None
    cur_ws = [l["wallet"] for l in cur["leaders"]]
    rid = c.execute("INSERT INTO selection_refreshes(started_at,status,n_candidates) VALUES(?,'RUNNING',?)",
                    (now(), c.execute("SELECT COUNT(*) FROM wallet_history WHERE priority IS NOT NULL").fetchone()[0])).lastrowid
    try:
        q, watch, smap = evaluate_all(c, jup, rid, log, rpc=rpc)
        chosen = select_with_stability(c, cur, q)
        new_ws = [l["wallet"] for l in chosen]
        if new_ws != cur_ws or cur["status"] != ("OK" if new_ws else "EMPTY"):
            ver, ls = publish(c, rid, chosen, annotations={"qualification": smap, "trigger": "history_requalify"}, watch=watch)
            c.execute("UPDATE selection_refreshes SET finished_at=?,status='OK',selection_version=? WHERE id=?", (now(), ver, rid))
            if log: log.info("requalify published %s leaders=%s", ver, [l["label"] for l in ls])
            return ver
        c.execute("UPDATE selection_refreshes SET finished_at=?,status='OK',selection_version=? WHERE id=?", (now(), cur["version"], rid))
        return None
    except Exception as e:
        c.execute("UPDATE selection_refreshes SET finished_at=?,status='FAILED',error=? WHERE id=?", (now(), str(e)[:500], rid))
        return None

def test_lane_wallets(c, n=None):
    """Return up to n most active watch-only wallets (not in MAIN active leaders) for the isolated TEST lane."""
    TL = config.RULES.get("test_lane", {})
    if not TL.get("enabled", False):
        return []
    n = n or TL.get("max_wallets", 3)
    sel = active_selection(c)
    main_ws = {l["wallet"] for l in (sel["leaders"] if sel else [])}
    rows = c.execute("""SELECT wh.wallet, wh.label,
        (SELECT COUNT(*) FROM sig_log s WHERE s.wallet=wh.wallet AND s.n_trades>0 AND s.block_time>=wh.window_start) trades_7d,
        wh.sigs_in_window
        FROM wallet_history wh WHERE wh.priority IS NOT NULL
        ORDER BY trades_7d DESC, wh.sigs_in_window DESC, wh.priority ASC""").fetchall()
    out = []
    for r in rows:
        if r["wallet"] in main_ws: continue
        out.append({"wallet": r["wallet"], "label": r["label"], "trades_7d": r["trades_7d"] or 0})
        if len(out) >= n: break
    return out

def test_lane_status(c):
    TL = config.RULES.get("test_lane", {})
    closed = c.execute("SELECT COUNT(*) FROM positions WHERE strategy=? AND state='CLOSED' AND COALESCE(archived,0)=0",
                       (config.TEST_STRATEGY,)).fetchone()[0]
    open_n = c.execute("SELECT COUNT(*) FROM positions WHERE strategy=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0",
                       (config.TEST_STRATEGY,)).fetchone()[0]
    cap = TL.get("stop_after_closed_trades", 3)
    return {
        "enabled": bool(TL.get("enabled", False)),
        "active": bool(TL.get("enabled", False)) and closed < cap,
        "closed_trades": closed, "open_positions": open_n, "stop_after_closed_trades": cap,
        "wallets": test_lane_wallets(c) if TL.get("enabled", False) else [],
    }

# ---------------- Continuous Leader Scout (Kolscan + copy.top all sorts + fomoapi.io) ----------------
COPYTOP_BASE = "https://copy.top/v1/traders"
COPYTOP_SORTS = ("total", "realized", "roi", "winrate", "copiers")
FOMOAPI_BASE = "https://api.fomoapi.io/v2"

def fetch_copytop_fomo(window="7d", sort="total", limit=20, fetch=http_text):
    url = f"{COPYTOP_BASE}?platform=fomo&window={window}&sort={sort}&limit={limit}"
    raw = fetch(url)
    data = json.loads(raw)
    return data.get("traders") or [], data, url

def fetch_copytop_fomo_all_sorts(windows=("7d", "30d"), sorts=COPYTOP_SORTS, limit=20, fetch=http_text, save_dir=None, delay_s=0.0):
    """Query copy.top/v1/traders across every sort option & window, save raw responses if save_dir given, merge unique handles."""
    by_handle = {}
    meta = {}
    for w in windows:
        for s in sorts:
            key = f"{w}:{s}"
            try:
                if delay_s > 0:
                    time.sleep(delay_s)
                traders, raw_obj, url = fetch_copytop_fomo(w, sort=s, limit=limit, fetch=fetch)
                meta[key] = {"count": len(traders), "sort_echo": raw_obj.get("sort"), "status": "ok"}
                if save_dir:
                    os.makedirs(save_dir, exist_ok=True)
                    with open(os.path.join(save_dir, f"copytop_fomo_{w}_{s}.json"), "w") as f:
                        json.dump(raw_obj, f, indent=2)
                for tr in traders:
                    h = tr.get("handle")
                    if not h: continue
                    tr_copy = dict(tr); tr_copy["_window"] = w; tr_copy["_sort"] = s
                    if h not in by_handle or (tr.get("pnl") or 0) > (by_handle[h].get("pnl") or 0):
                        by_handle[h] = tr_copy
            except Exception as e:
                meta[key] = {"error": str(e)[:160], "status": "error"}
    return list(by_handle.values()), meta

def scout_cheap_filter_copytop(traders, R=None):
    """Cheap leaderboard pre-filter before spending any Helius credits or handle lookups."""
    T = (R or config.RULES)["trader"]
    passed = []; rejected = {}
    for tr in traders:
        h = tr.get("handle") or tr.get("name") or "?"
        if "solana" not in [ch.lower() for ch in (tr.get("chains") or [])]:
            rejected["copytop_not_solana"] = rejected.get("copytop_not_solana", 0) + 1; continue
        if tr.get("fairPlay") == "flagged":
            rejected["copytop_fairplay_flagged"] = rejected.get("copytop_fairplay_flagged", 0) + 1; continue
        if (tr.get("closed") or 0) < T["min_closed_trades"]:
            rejected["copytop_closed<min"] = rejected.get("copytop_closed<min", 0) + 1; continue
        if (tr.get("winRate") or 0) < T["min_win_rate"]:
            rejected["copytop_win_rate<min"] = rejected.get("copytop_win_rate<min", 0) + 1; continue
        if tr.get("pnl") is not None and (tr.get("pnl") or 0) <= T["min_window_pnl_usd"]:
            rejected["copytop_pnl<=0"] = rejected.get("copytop_pnl<=0", 0) + 1; continue
        passed.append(tr)
    return passed, rejected

FOMOAPI_CACHE_PATH = os.path.join(config.DATA_DIR, "fomoapi_handle_cache.json")

def resolve_fomo_handle(handle, fetch=http_text):
    """Map a fomo handle to a Solana wallet via fomoapi.io (with persistent local cache). Returns (wallet_or_None, reason)."""
    hkey = str(handle or "").strip().lower()
    if not hkey:
        return None, "fomoapi_wallet_not_found"
    cache = {}
    if os.path.exists(FOMOAPI_CACHE_PATH):
        try:
            cache = json.load(open(FOMOAPI_CACHE_PATH))
        except Exception:
            cache = {}
    if hkey in cache:
        ent = cache[hkey]
        return ent.get("wallet"), ent.get("reason", "ok")
    key = (os.environ.get("FOMOAPI_KEY") or "").strip()
    if not key:
        return None, "fomoapi_key_missing"
    try:
        from .util import http_json
        _, d = http_json(f"{FOMOAPI_BASE}/users/{handle}", headers={"Authorization": f"Bearer {key}"}, timeout=30)
        w = ((d or {}).get("wallets") or {}).get("solana") or (d or {}).get("wallet") or (d or {}).get("address") or ((d or {}).get("data") or {}).get("wallet")
        if w and len(str(w)) >= 32:
            cache[hkey] = {"wallet": str(w), "reason": "ok"}
            json.dump(cache, open(FOMOAPI_CACHE_PATH, "w"), indent=2)
            return str(w), "ok"
        cache[hkey] = {"wallet": None, "reason": "fomoapi_wallet_not_found"}
        json.dump(cache, open(FOMOAPI_CACHE_PATH, "w"), indent=2)
        return None, "fomoapi_wallet_not_found"
    except Exception as e:
        return None, f"fomoapi_error:{sanitize_secret(e)[:80]}"

def _wallet_main_reason(wrow):
    """Pick ONE deterministic main rejection reason per wallet (hard rule failures before UNKNOWN)."""
    rs = wrow.get("reasons") or []
    ms = wrow.get("missing") or []
    if rs:
        return rs[0]
    if ms:
        return "UNKNOWN:" + ms[0].split(":")[0]
    return "unknown_rejected"

def _wallet_unique_rule_failures(wrow):
    """Deduplicated set of distinct rule/unknown categories failed by a wallet."""
    cats = set()
    for r in (wrow.get("reasons") or []):
        cats.add(r)
    for m in (wrow.get("missing") or []):
        cats.add("UNKNOWN:" + m.split(":")[0])
    return sorted(cats)

def select_with_stability(c, prev_sel, qualified, force_weekly_rerank=False, R=None):
    """Keep active leaders who STILL qualify; fill empty slots up to max_leaders immediately;
    do NOT replace a qualifying active leader with a higher-ranked candidate except during weekly review."""
    S = (R or config.RULES)["selection"]
    max_l = S["max_leaders"]
    q_by_w = {e["wallet"]: e for e in qualified}
    if force_weekly_rerank or not prev_sel:
        return rank(qualified)[:max_l]
    kept = []
    for old in (prev_sel.get("leaders") or []):
        w = old.get("wallet")
        if w in q_by_w:
            kept.append(q_by_w[w])
    kept_ws = {e["wallet"] for e in kept}
    for cand in rank(qualified):
        if len(kept) >= max_l: break
        if cand["wallet"] not in kept_ws:
            kept.append(cand); kept_ws.add(cand["wallet"])
    return kept[:max_l]

def scout_due(c, t=None):
    """Return (is_due, reason, cadence_hours). 6h while <3 active slots filled, 24h when full."""
    t = t or now(); S = config.RULES["selection"]
    sel = active_selection(c, t)
    n_active = len(sel["leaders"]) if sel else 0
    interval_h = S["scout_interval_open_slots_hours"] if n_active < S["max_leaders"] else S["scout_interval_full_hours"]
    last = c.execute("SELECT MAX(finished_at) m FROM scout_runs WHERE status='OK'").fetchone()["m"]
    if not last:
        return True, "initial_scout_scan", interval_h
    if t - last >= interval_h * 3600:
        return True, f"scheduled_{interval_h}h_cadence", interval_h
    if sel is None:
        return True, "selection_expired", interval_h
    return False, "not_due", interval_h

def scout_scan(c, rpc, jup, grok=None, trigger="scheduled", fetch=http_text, log=None):
    """Continuous Leader Scout: Kolscan + copy.top (all sort options, 7d & 30d) + fomoapi.io mapping.
    Cheap leaderboard filter first; Helius credits spent only on plausible candidates within daily limit.
    Reports ONE main rejection reason per wallet + count of wallets failing on only one rule."""
    H = config.RULES["history"]; S = config.RULES["selection"]; t = now()
    run_id = c.execute("INSERT INTO scout_runs(started_at,trigger,sources_json,candidates_scanned,cheap_passed,helius_checked,qualified,rejected_json,status) VALUES(?,?,?,0,0,0,0,'{}','RUNNING')",
                       (t, trigger, "{}")).lastrowid
    rejected_per_wallet = {}
    failed_only_one_rule_count = 0
    failed_only_one_rule_by_reason = {}
    sources_meta = {}
    scanned = 0; cheap_passed = 0; helius_checked = 0
    try:
        # 1. Kolscan snapshot (cheap)
        snap_id, kol_rows = snapshot_candidates(c, fetch)
        scanned += len(kol_rows)
        kol_pass = prescreen(kol_rows, S["max_candidates"])
        kol_rej = len(kol_rows) - len(kol_pass)
        if kol_rej:
            rejected_per_wallet["kolscan_pnl<=0"] = rejected_per_wallet.get("kolscan_pnl<=0", 0) + kol_rej
        cheap_passed += len(kol_pass)
        sources_meta["kolscan"] = {"scanned": len(kol_rows), "cheap_passed": len(kol_pass)}

        # 2. copy.top fomo leaderboard across ALL sort options (7d & 30d)
        save_dir = os.path.join(config.ROOT, "research")
        delay_s = 3.2 if fetch is http_text else 0.0
        ct_all, ct_meta = fetch_copytop_fomo_all_sorts(
            windows=("7d", "30d"), sorts=COPYTOP_SORTS, limit=20, fetch=fetch, save_dir=save_dir, delay_s=delay_s
        )
        scanned += len(ct_all)
        ct_pass, ct_rej = scout_cheap_filter_copytop(ct_all)
        for k, v in ct_rej.items():
            rejected_per_wallet[k] = rejected_per_wallet.get(k, 0) + v
        cheap_passed += len(ct_pass)
        ct_wallets = []
        for tr in ct_pass:
            w, why = resolve_fomo_handle(tr.get("handle", ""), fetch=fetch)
            if w:
                ct_wallets.append({"wallet": w, "label": f"fomo:{tr.get('handle')}", "kolscan_pnl_sol": tr.get("pnl") or 0,
                                   "kolscan_wins": tr.get("closed") or 0, "kolscan_losses": 0, "timeframe": f"copytop_{tr.get('_window','7d')}"})
            else:
                rejected_per_wallet[why] = rejected_per_wallet.get(why, 0) + 1
        sources_meta["copytop_fomo"] = {"scanned": len(ct_all), "cheap_passed": len(ct_pass), "wallets_resolved": len(ct_wallets), "queries": ct_meta}

        # 3. Merge active leaders + cheap-passed candidates into wallet_history (up to max_candidates=50)
        prev_sel = active_selection(c, t)
        combined = []
        seen_w = set()
        for old in (prev_sel["leaders"] if prev_sel else []):
            w = old["wallet"]
            if w not in seen_w:
                seen_w.add(w); combined.append({"wallet": w, "label": old["label"], "timeframe": "active_recheck"})
        for cd in kol_pass + ct_wallets:
            if cd["wallet"] not in seen_w:
                seen_w.add(cd["wallet"]); combined.append(cd)
        keep_list = combined[:S["max_candidates"]]
        keep = {cd["wallet"] for cd in keep_list}
        if keep:
            c.execute("UPDATE wallet_history SET priority=NULL WHERE wallet NOT IN (%s)" % ",".join("?" * len(keep)), tuple(keep))
            for i, cd in enumerate(keep_list):
                ensure_history(c, cd["wallet"], cd["label"], i, {k: cd.get(k) for k in ("kolscan_wins", "kolscan_losses", "kolscan_pnl_sol", "timeframe")})
        helius_checked = len(keep_list)

        # 4. Evaluate on-chain history (v4) + publish with slot stability
        rid = c.execute("INSERT INTO selection_refreshes(started_at,status,snapshot_id,n_candidates) VALUES(?,?,?,?)",
                        (t, "RUNNING", snap_id, len(keep_list))).lastrowid
        q, watch, smap = evaluate_all(c, jup, rid, log, rpc=rpc)
        for wrow in watch:
            main_r = _wallet_main_reason(wrow)
            rejected_per_wallet[main_r] = rejected_per_wallet.get(main_r, 0) + 1
            uniq_fails = _wallet_unique_rule_failures(wrow)
            if len(uniq_fails) == 1:
                failed_only_one_rule_count += 1
                only_r = uniq_fails[0]
                failed_only_one_rule_by_reason[only_r] = failed_only_one_rule_by_reason.get(only_r, 0) + 1

        last_wk = float(db.get_control(c, "last_weekly_rank_review") or 0)
        weekly_due = (t - last_wk) >= S["weekly_rank_review_days"] * 86400
        chosen = select_with_stability(c, prev_sel, q, force_weekly_rerank=weekly_due)
        if weekly_due:
            db.set_control(c, "last_weekly_rank_review", t, "scout")

        ver, leaders_pub = publish(c, rid, chosen, annotations={"qualification": smap, "scout_run_id": run_id}, watch=watch)
        c.execute("UPDATE selection_refreshes SET finished_at=?,status='OK',selection_version=? WHERE id=?", (now(), ver, rid))
        sources_meta["per_wallet_summary"] = {
            "failed_only_one_rule_count": failed_only_one_rule_count,
            "failed_only_one_rule_by_reason": failed_only_one_rule_by_reason,
        }
        c.execute("""UPDATE scout_runs SET finished_at=?, sources_json=?, candidates_scanned=?, cheap_passed=?,
            helius_checked=?, qualified=?, rejected_json=?, status='OK' WHERE id=?""",
            (now(), json.dumps(sources_meta), scanned, cheap_passed, helius_checked, len(q), json.dumps(rejected_per_wallet), run_id))
        if log: log.info("scout run=%s scanned=%d cheap=%d qualified=%d active=%s", run_id, scanned, cheap_passed, len(q), [l["label"] for l in leaders_pub])
        return ver, leaders_pub, run_id
    except Exception as e:
        c.execute("UPDATE scout_runs SET finished_at=?, status='FAILED', error=? WHERE id=?", (now(), sanitize_secret(e)[:500], run_id))
        db.fault(c, "scout", f"scout_scan failed: {sanitize_secret(e)}", "ERROR")
        raise

def latest_scout_summary(c):
    r = c.execute("SELECT * FROM scout_runs ORDER BY id DESC LIMIT 1").fetchone()
    due, reason, interval_h = scout_due(c)
    last_wk = float(db.get_control(c, "last_weekly_rank_review") or 0)
    if not r:
        return {"last_scan_at": None, "status": "NEVER_RUN", "cadence_hours": interval_h, "next_due_reason": reason,
                "candidates_scanned": 0, "cheap_passed": 0, "helius_checked": 0, "qualified": 0,
                "rejected_by_reason": {}, "failed_only_one_rule_count": 0, "failed_only_one_rule_by_reason": {},
                "sources": {}, "last_weekly_rank_review": last_wk or None}
    srcs = json.loads(r["sources_json"] or "{}")
    pws = srcs.get("per_wallet_summary") or {}
    return {
        "id": r["id"], "last_scan_at": r["finished_at"] or r["started_at"], "started_at": r["started_at"],
        "trigger": r["trigger"], "status": r["status"], "error": r["error"],
        "cadence_hours": interval_h, "next_due_reason": reason,
        "candidates_scanned": r["candidates_scanned"], "cheap_passed": r["cheap_passed"],
        "helius_checked": r["helius_checked"], "qualified": r["qualified"],
        "rejected_by_reason": json.loads(r["rejected_json"] or "{}"),
        "failed_only_one_rule_count": pws.get("failed_only_one_rule_count", 0),
        "failed_only_one_rule_by_reason": pws.get("failed_only_one_rule_by_reason", {}),
        "sources": srcs,
        "last_weekly_rank_review": last_wk or None,
    }
