import json, re, sqlite3, threading, contextlib, os, time
from . import config
from .util import now

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS rules_versions(version TEXT PRIMARY KEY, rules_json TEXT, first_seen REAL);
CREATE TABLE IF NOT EXISTS control(key TEXT PRIMARY KEY, value TEXT, updated_at REAL, actor TEXT);
CREATE TABLE IF NOT EXISTS accounts(strategy TEXT PRIMARY KEY, starting_cash REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS cash_ledger(id INTEGER PRIMARY KEY, strategy TEXT, ts REAL, delta REAL, kind TEXT, ref TEXT,
    archived INTEGER DEFAULT 0, archive_note TEXT);
CREATE TABLE IF NOT EXISTS source_snapshots(id INTEGER PRIMARY KEY, source TEXT, url TEXT, fetched_at REAL, sha256 TEXT, path TEXT, n_items INTEGER);
CREATE TABLE IF NOT EXISTS selection_refreshes(id INTEGER PRIMARY KEY, started_at REAL, finished_at REAL, status TEXT, error TEXT, snapshot_id INTEGER, n_candidates INTEGER, selection_version TEXT);
CREATE TABLE IF NOT EXISTS leader_stats(id INTEGER PRIMARY KEY, refresh_id INTEGER, wallet TEXT, label TEXT, label_source TEXT, eligible INTEGER, reasons TEXT, stats_json TEXT, computed_at REAL);
CREATE TABLE IF NOT EXISTS selections(version TEXT PRIMARY KEY, refresh_id INTEGER, published_at REAL, expires_at REAL, status TEXT, leaders_json TEXT, rules_version TEXT, annotations_json TEXT,
    classification TEXT, watch_json TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS watch_cursor(wallet TEXT PRIMARY KEY, last_signature TEXT, last_slot INTEGER, last_poll_ok REAL, last_error TEXT,
    page_before TEXT, session_head TEXT, session_head_slot INTEGER, catchup_status TEXT, backlog_pages INTEGER);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, chain TEXT, leader_wallet TEXT, signature TEXT, mint TEXT, side TEXT,
    token_qty REAL, leader_pre_qty REAL, leader_post_qty REAL, quote_asset TEXT, quote_amount REAL, usd_value REAL, leader_price_usd REAL,
    block_time REAL, slot INTEGER, received_at REAL, source TEXT, selection_version TEXT, processed INTEGER DEFAULT 0,
    UNIQUE(chain, leader_wallet, signature, mint, side));
CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY, event_id INTEGER, kind TEXT, fetched_at REAL, ok INTEGER, path TEXT, sha256 TEXT, summary_json TEXT);
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, event_id INTEGER, strategy TEXT, verdict TEXT, stage TEXT, reason TEXT,
    rules_version TEXT, selection_version TEXT, evidence_ids TEXT, grok_call_id INTEGER, detail_json TEXT,
    event_to_decision_ms REAL, created_at REAL, archived INTEGER DEFAULT 0, archive_note TEXT, UNIQUE(event_id, strategy));
CREATE TABLE IF NOT EXISTS grok_calls(id INTEGER PRIMARY KEY, event_id INTEGER, purpose TEXT, model_requested TEXT, model_reported TEXT,
    started_at REAL, latency_ms REAL, status TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, cost_status TEXT,
    raw_text TEXT, validated_json TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS reservations(id INTEGER PRIMARY KEY, strategy TEXT, event_id INTEGER, mint TEXT, amount_usd REAL, state TEXT,
    created_at REAL, closed_at REAL, reason TEXT, archived INTEGER DEFAULT 0, archive_note TEXT, UNIQUE(strategy, event_id));
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, idem_key TEXT UNIQUE, strategy TEXT, kind TEXT, exit_reason TEXT, event_id INTEGER,
    position_id INTEGER, reservation_id INTEGER, mint TEXT, leader_wallet TEXT, requested_usd REAL, requested_qty REAL, state TEXT,
    created_at REAL, resolved_at REAL, error TEXT, pre_quote_json TEXT, fill_quote_json TEXT, attempt INTEGER DEFAULT 1,
    archived INTEGER DEFAULT 0, archive_note TEXT);
CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY, order_id INTEGER, qty REAL, gross_usd REAL, price_usd REAL, venue_fee_usd REAL,
    network_fee_usd REAL, adverse_usd REAL, net_usd REAL, cost_status TEXT, quote_time REAL, filled_at REAL,
    swap_price_usd REAL, basis_price_usd REAL, price_semantics TEXT, archived INTEGER DEFAULT 0, archive_note TEXT);
CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY, strategy TEXT, mint TEXT, symbol TEXT, leader_wallet TEXT, entry_event_id INTEGER,
    entry_order_id INTEGER, opened_at REAL, entry_qty REAL, remaining_qty REAL, ticket_usd REAL, entry_cost_usd REAL, entry_price_usd REAL,
    leader_price_usd REAL, tp_done INTEGER DEFAULT 0, stop_price_usd REAL, state TEXT, closed_at REAL, close_reason TEXT,
    realized_proceeds_usd REAL DEFAULT 0, last_mark_usd REAL, last_mark_at REAL, mark_status TEXT, route_fail_since REAL,
    next_retry_at REAL, fail_count INTEGER DEFAULT 0, decimals_hint INTEGER, archived INTEGER DEFAULT 0, archive_note TEXT);
CREATE TABLE IF NOT EXISTS exit_events_applied(position_id INTEGER, event_id INTEGER, reason TEXT, applied_at REAL, PRIMARY KEY(position_id, event_id));
CREATE TABLE IF NOT EXISTS health(component TEXT PRIMARY KEY, status TEXT, detail TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS faults(id INTEGER PRIMARY KEY, ts REAL, component TEXT, severity TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS coverage(minute INTEGER, strategy TEXT, functional INTEGER, missing TEXT, rules_version TEXT, PRIMARY KEY(minute, strategy));
CREATE TABLE IF NOT EXISTS eval_windows(id INTEGER PRIMARY KEY, strategy TEXT, kind TEXT, rules_version TEXT, started_at REAL, ended_at REAL, note TEXT,
    classification TEXT, original_kind TEXT);
CREATE TABLE IF NOT EXISTS equity_snapshots(ts REAL, strategy TEXT, cash REAL, reserved REAL, open_ticket REAL, open_mark REAL, unpriceable INTEGER, equity REAL, PRIMARY KEY(ts, strategy));
CREATE TABLE IF NOT EXISTS wallet_history(wallet TEXT PRIMARY KEY, label TEXT, anchor_end REAL, window_start REAL,
    pages INTEGER DEFAULT 0, sigs_total INTEGER DEFAULT 0, sigs_in_window INTEGER DEFAULT 0, oldest_ts REAL, newest_ts REAL,
    before_cursor TEXT, paging_complete INTEGER DEFAULT 0, stop_reason TEXT, last_error TEXT, priority INTEGER,
    started_at REAL, updated_at REAL, kolscan_json TEXT, failed_sigs INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS sig_log(wallet TEXT, signature TEXT, source TEXT, block_time REAL, slot INTEGER, sig_err TEXT,
    status TEXT, reason TEXT, n_trades INTEGER DEFAULT 0, sides TEXT, trades_json TEXT, fetched_at REAL, decoded_at REAL,
    PRIMARY KEY(wallet, signature));
CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY, applied_at REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS helius_usage(id INTEGER PRIMARY KEY, ts REAL, day TEXT, method TEXT, credits INTEGER, caller TEXT);
CREATE TABLE IF NOT EXISTS scout_runs(id INTEGER PRIMARY KEY, started_at REAL, finished_at REAL, trigger TEXT, sources_json TEXT,
    candidates_scanned INTEGER, cheap_passed INTEGER, helius_checked INTEGER, qualified INTEGER, rejected_json TEXT, status TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS idx_events_proc ON events(processed, id);
CREATE INDEX IF NOT EXISTS idx_events_leader ON events(leader_wallet, mint, side, block_time);
CREATE INDEX IF NOT EXISTS idx_pos_state ON positions(strategy, state);
CREATE INDEX IF NOT EXISTS idx_sig_log_status ON sig_log(wallet, source, status, slot);
CREATE INDEX IF NOT EXISTS idx_sig_log_time ON sig_log(wallet, block_time);
CREATE TABLE IF NOT EXISTS token_origin_cache(
    wallet TEXT, mint TEXT, origin_type TEXT, origin_sig TEXT,
    buy_block_time REAL, buy_qty REAL, buy_usd REAL, buy_quote_asset TEXT, buy_quote_amount REAL,
    token_account TEXT, detail_json TEXT, checked_at REAL,
    PRIMARY KEY(wallet, mint)
);
CREATE INDEX IF NOT EXISTS idx_helius_day ON helius_usage(day);
"""

def connect(path=None):
    path = path or config.DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    D = config.RULES.get("db", {})
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(f"PRAGMA wal_autocheckpoint={int(D.get('wal_autocheckpoint', 1000))}")
    c.execute(f"PRAGMA journal_size_limit={int(D.get('journal_size_limit_bytes', 67108864))}")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA foreign_keys=ON")
    return c

ADD_COLUMNS = {
    "accounts": [("ledger", "TEXT DEFAULT 'paper'")],
    "selections": [("classification", "TEXT"), ("watch_json", "TEXT"), ("source", "TEXT")],
    "eval_windows": [("classification", "TEXT"), ("original_kind", "TEXT")],
    "fills": [("swap_price_usd", "REAL"), ("basis_price_usd", "REAL"), ("price_semantics", "TEXT"),
              ("archived", "INTEGER DEFAULT 0"), ("archive_note", "TEXT")],
    "watch_cursor": [("page_before", "TEXT"), ("session_head", "TEXT"), ("session_head_slot", "INTEGER"), ("catchup_status", "TEXT"),
                     ("backlog_pages", "INTEGER")],
    "wallet_history": [("failed_sigs", "INTEGER")],
    "cash_ledger": [("archived", "INTEGER DEFAULT 0"), ("archive_note", "TEXT"), ("ledger", "TEXT DEFAULT 'paper'")],
    "positions": [("archived", "INTEGER DEFAULT 0"), ("archive_note", "TEXT"), ("ledger", "TEXT DEFAULT 'paper'")],
    "orders": [("archived", "INTEGER DEFAULT 0"), ("archive_note", "TEXT"), ("ledger", "TEXT DEFAULT 'paper'")],
    "reservations": [("archived", "INTEGER DEFAULT 0"), ("archive_note", "TEXT"), ("ledger", "TEXT DEFAULT 'paper'")],
    "decisions": [("archived", "INTEGER DEFAULT 0"), ("archive_note", "TEXT")],
}

def migrate(c):
    """Additive, idempotent. Never deletes rows. Reclassifies first-build (Kolscan-1d, LP>=80) records as EXPLORATORY."""
    for t, cols in ADD_COLUMNS.items():
        have = {r[1] for r in c.execute(f"PRAGMA table_info({t})")}
        for name, typ in cols:
            if name not in have: c.execute(f"ALTER TABLE {t} ADD COLUMN {name} {typ}")
    if c.execute("SELECT 1 FROM migrations WHERE name='t1u_reclassify'").fetchone(): return
    old = tuple(config.EXPLORATORY_RULES_VERSIONS)
    q = ",".join("?" * len(old))
    n1 = c.execute(f"UPDATE selections SET classification='EXPLORATORY_KOLSCAN_1D', source=COALESCE(source,'kolscan_leaderboard_daily') "
                   f"WHERE rules_version IN ({q}) AND classification IS NULL", old).rowcount
    n2 = c.execute(f"UPDATE eval_windows SET original_kind=kind, classification='EXPLORATORY_KOLSCAN_1D', kind='EXPLORATORY_COMMISSIONING', "
                   f"note=COALESCE(note,'')||' | reclassified t1u: Kolscan-1d selection + LP>=80 deviated from the original strategy; does NOT count toward the original trial' "
                   f"WHERE rules_version IN ({q}) AND classification IS NULL", old).rowcount
    n3 = c.execute("UPDATE fills SET price_semantics='LEGACY_TICKET_OVER_QTY', swap_price_usd=gross_usd/qty, basis_price_usd=-net_usd/qty "
                   "WHERE price_semantics IS NULL AND net_usd<0").rowcount
    n4 = c.execute("UPDATE fills SET price_semantics='SWAP_GROSS_OVER_QTY', swap_price_usd=gross_usd/qty WHERE price_semantics IS NULL").rowcount
    c.execute("INSERT INTO migrations VALUES('t1u_reclassify',?,?)", (now(), json.dumps({"selections": n1, "eval_windows": n2, "entry_fills": n3, "exit_fills": n4})))

def init(c):
    c.executescript(SCHEMA)
    migrate(c)
    t = now()
    c.execute("INSERT OR IGNORE INTO rules_versions VALUES(?,?,?)", (config.RULES_VERSION, json.dumps(config.RULES, sort_keys=True), t))
    for s in config.ALL_STRATEGIES:
        start = config.RULES["test_lane"]["starting_cash_usd"] if s == config.TEST_STRATEGY else config.RULES["paper_starting_cash_usd"]
        c.execute("INSERT OR IGNORE INTO accounts(strategy,starting_cash,created_at,ledger) VALUES(?,?,?,'paper')", (s, start, t))
    c.execute("INSERT OR IGNORE INTO accounts(strategy,starting_cash,created_at,ledger) VALUES('live',0.0,?,'live')", (t,))
    c.execute("INSERT OR IGNORE INTO control VALUES('desk_mode','PAPER',?,'init')", (t,))
    c.execute("INSERT OR IGNORE INTO control VALUES('entries_paused','0',?,'init')", (t,))
    c.execute("INSERT OR IGNORE INTO control VALUES('grok_entries_approved','0',?,'init')", (t,))
    c.execute("INSERT OR IGNORE INTO control VALUES('grok_hard_cap_usd',?,?,'init')",
              (str(config.RULES["grok"]["hard_spending_cap_usd"]), t))
    c.execute("INSERT OR IGNORE INTO meta VALUES('created_at',?)", (str(t),))
    c.execute("INSERT OR IGNORE INTO meta VALUES('mode',?)", (config.MODE,))

@contextlib.contextmanager
def tx(c):
    """BEGIN IMMEDIATE: serialises writers so limit checks + reservation are atomic."""
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK"); raise

def fault(c, component, message, severity="WARN"):
    c.execute("INSERT INTO faults(ts,component,severity,message) VALUES(?,?,?,?)", (now(), component, severity, str(message)[:1000]))

def set_health(c, component, status, detail=""):
    c.execute("INSERT INTO health VALUES(?,?,?,?) ON CONFLICT(component) DO UPDATE SET status=excluded.status, detail=excluded.detail, updated_at=excluded.updated_at",
              (component, status, str(detail)[:500], now()))

def get_control(c, key, default=None):
    r = c.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default

def set_control(c, key, value, actor="cli"):
    c.execute("INSERT INTO control VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, actor=excluded.actor",
              (key, str(value), now(), actor))

def cash(c, strategy):
    a = c.execute("SELECT starting_cash FROM accounts WHERE strategy=?", (strategy,)).fetchone()
    d = c.execute("SELECT COALESCE(SUM(delta),0) s FROM cash_ledger WHERE strategy=? AND COALESCE(archived,0)=0", (strategy,)).fetchone()["s"]
    return a["starting_cash"] + d

def archive_strategy_history(c, strategies=("baseline", "grok"), note="archived_restart"):
    """Preserve all historical rows in SQLite while tagging them archived=1 so active cash/metrics restart cleanly."""
    q = ",".join("?" * len(strategies))
    open_n = c.execute(f"SELECT COUNT(*) FROM positions WHERE strategy IN ({q}) AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0",
                       tuple(strategies)).fetchone()[0]
    if open_n > 0:
        raise RuntimeError(f"cannot archive while {open_n} open positions exist")
    counts = {}
    with tx(c):
        for tbl in ("cash_ledger", "positions", "orders", "reservations", "decisions"):
            counts[tbl] = c.execute(
                f"UPDATE {tbl} SET archived=1, archive_note=? WHERE strategy IN ({q}) AND COALESCE(archived,0)=0",
                (note, *strategies)
            ).rowcount
        counts["fills"] = c.execute(
            f"UPDATE fills SET archived=1, archive_note=? WHERE order_id IN (SELECT id FROM orders WHERE strategy IN ({q})) AND COALESCE(archived,0)=0",
            (note, *strategies)
        ).rowcount
        c.execute(f"UPDATE eval_windows SET ended_at=COALESCE(ended_at, ?), note=COALESCE(note,'')||' | archived: '||? WHERE strategy IN ({q}) AND ended_at IS NULL",
                  (now(), note, *strategies))
    return counts

def log_helius_usage(c, method, credits, caller="rpc"):
    t = now()
    day = time.strftime("%Y-%m-%d", time.localtime(t))
    c.execute("INSERT INTO helius_usage(ts,day,method,credits,caller) VALUES(?,?,?,?,?)",
              (t, day, method, float(credits), caller))

def helius_usage_summary(c, watched_count=None, monitoring_mode=None):
    H = config.RULES["helius"]
    M = H.get("monitoring", {})
    t = now()
    day = time.strftime("%Y-%m-%d", time.localtime(t))
    rows = c.execute("SELECT method, COUNT(*) calls, COALESCE(SUM(credits),0) creds FROM helius_usage WHERE day=? GROUP BY method", (day,)).fetchall()
    by_method = {r["method"]: {"calls": r["calls"], "credits": round(float(r["creds"]), 3)} for r in rows}
    crows = c.execute("SELECT caller, COUNT(*) calls, COALESCE(SUM(credits),0) creds FROM helius_usage WHERE day=? GROUP BY caller", (day,)).fetchall()
    by_caller = {r["caller"]: {"calls": r["calls"], "credits": round(float(r["creds"]), 3)} for r in crows}
    credits_today = round(sum(v["credits"] for v in by_method.values()), 2)
    calls_today = sum(v["calls"] for v in by_method.values())
    r_first = c.execute("SELECT MIN(ts) m FROM helius_usage WHERE day=?", (day,)).fetchone()
    elapsed_h = max((t - r_first["m"]) / 3600.0, 1.0 / 60.0) if (r_first and r_first["m"]) else 1.0
    if watched_count is None:
        r_sel = c.execute("SELECT leaders_json, watch_json FROM selections ORDER BY published_at DESC LIMIT 1").fetchone()
        ws = set()
        if r_sel:
            for l in json.loads(r_sel["leaders_json"] or "[]"):
                if l.get("wallet"): ws.add(l["wallet"])
        test_on = config.RULES.get("test_lane", {}).get("enabled", False)
        if test_on:
            tc = c.execute("SELECT COUNT(*) FROM positions WHERE strategy=? AND state='CLOSED' AND COALESCE(archived,0)=0", (config.TEST_STRATEGY,)).fetchone()[0]
            if tc < config.RULES["test_lane"]["stop_after_closed_trades"]:
                watched_count = max(len(ws) + 3, 3)
            else:
                watched_count = max(len(ws), 3)
        else:
            watched_count = max(len(ws), 3)
    steady_wallets = max(int(watched_count), 1)
    if monitoring_mode is None:
        monitoring_mode = get_control(c, "monitoring_mode", "websocket+60s_backup")
    if monitoring_mode == "websocket+60s_backup":
        backup_poll_s = M.get("ws_backup_poll_s", 60)
        poll_credits_per_day = int(steady_wallets * (86400 / backup_poll_s))
        ws_stream_credits_per_day = int(steady_wallets * 4)
        live_decode_credits_per_day = int(steady_wallets * 30)
    else:
        poll_s = M.get("fallback_poll_gt3_s", 20) if steady_wallets > 3 else M.get("fallback_poll_le3_s", 10)
        poll_credits_per_day = int(steady_wallets * (86400 / poll_s))
        ws_stream_credits_per_day = 0
        live_decode_credits_per_day = int(steady_wallets * 30)
    scout_credits_per_day = 2500
    steady_daily = poll_credits_per_day + ws_stream_credits_per_day + live_decode_credits_per_day + scout_credits_per_day
    observed_daily = int(credits_today / elapsed_h * 24) if credits_today else steady_daily
    projected_monthly_steady = steady_daily * 30
    projected_monthly_observed = observed_daily * 30
    daily_limit = H["daily_credit_limit"]
    monthly_limit = H["monthly_credit_limit"]
    daily_pct = round(100.0 * credits_today / daily_limit, 2) if daily_limit else 0.0
    warn = daily_pct >= H["warn_pct"] or projected_monthly_steady >= monthly_limit * (H["warn_pct"] / 100.0)
    throttle_scout = daily_pct >= H["scout_throttle_pct"]
    warn_msg = None
    if throttle_scout:
        warn_msg = f"THROTTLED: daily Helius credits {credits_today:,.1f}/{daily_limit:,} ({daily_pct:.1f}%) >= {H['scout_throttle_pct']}% — scout/history paused"
    elif daily_pct >= H["warn_pct"]:
        warn_msg = f"WARNING: daily Helius credits {credits_today:,.1f}/{daily_limit:,} ({daily_pct:.1f}%) >= {H['warn_pct']}%"
    elif projected_monthly_steady >= monthly_limit * (H["warn_pct"] / 100.0):
        warn_msg = f"WARNING: projected monthly steady usage {projected_monthly_steady:,} >= {H['warn_pct']}% of {monthly_limit:,} limit"
    return {
        "plan": H["plan_assumed"],
        "ws_pricing": H.get("ws_pricing_source"),
        "monitoring_mode": monitoring_mode,
        "day": day,
        "credits_today": credits_today,
        "calls_today": calls_today,
        "by_method_today": by_method,
        "by_caller_today": by_caller,
        "daily_limit": daily_limit,
        "daily_pct": daily_pct,
        "monthly_limit": monthly_limit,
        "steady_wallets_assumed": steady_wallets,
        "poll_credits_per_day_est": poll_credits_per_day,
        "ws_stream_credits_per_day_est": ws_stream_credits_per_day,
        "live_decode_credits_per_day_est": live_decode_credits_per_day,
        "scout_credits_per_day_est": scout_credits_per_day,
        "projected_monthly_steady": projected_monthly_steady,
        "projected_monthly_steady_pct": round(100.0 * projected_monthly_steady / monthly_limit, 2) if monthly_limit else 0.0,
        "projected_monthly_observed": projected_monthly_observed,
        "warning": warn,
        "warning_message": warn_msg,
        "throttle_scout": throttle_scout,
    }

def db_size_summary(path=None):
    path = path or config.DB_PATH
    D = config.RULES.get("db", {})
    limit_b = int(D.get("alert_size_bytes", 1073741824))
    db_b = os.path.getsize(path) if os.path.exists(path) else 0
    wal_b = os.path.getsize(path + "-wal") if os.path.exists(path + "-wal") else 0
    shm_b = os.path.getsize(path + "-shm") if os.path.exists(path + "-shm") else 0
    tot = db_b + wal_b + shm_b
    return {
        "db_bytes": db_b, "wal_bytes": wal_b, "shm_bytes": shm_b,
        "total_bytes": tot, "total_mb": round(tot / (1024 * 1024), 2),
        "wal_mb": round(wal_b / (1024 * 1024), 2),
        "alert_limit_bytes": limit_b, "alert_over_1gb": tot >= limit_b,
    }

def checkpoint_wal(c):
    """Run TRUNCATE checkpoint so WAL stays bounded by journal_size_limit."""
    row = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    return {"busy": row[0], "log_pages": row[1], "checkpointed_pages": row[2]} if row else {}

def verified_backup(c, label="manual", backup_dir=None):
    """Create an online SQLite backup, compress to .db.gz, decompress to temp file, and verify PRAGMA integrity_check == 'ok'."""
    import gzip, shutil, tempfile
    bdir = backup_dir or os.path.join(config.DATA_DIR, "backups")
    os.makedirs(bdir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(now()))
    tmp_db = os.path.join(bdir, f"{label}_{ts}.db.tmp")
    gz_path = os.path.join(bdir, f"{label}_{ts}.db.gz")
    tmp_gz = gz_path + ".tmp"
    b = sqlite3.connect(tmp_db)
    try:
        c.backup(b)
    finally:
        b.close()
    try:
        with open(tmp_db, "rb") as fi, gzip.open(tmp_gz, "wb", compresslevel=6) as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
        os.replace(tmp_gz, gz_path)
    finally:
        if os.path.exists(tmp_db): os.unlink(tmp_db)
        if os.path.exists(tmp_gz): os.unlink(tmp_gz)
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        verify_path = tf.name
    try:
        with gzip.open(gz_path, "rb") as fi, open(verify_path, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1024 * 1024)
        vc = sqlite3.connect(verify_path)
        try:
            chk = vc.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            vc.close()
        if chk != "ok":
            raise RuntimeError(f"verified_backup integrity_check failed: {chk}")
    finally:
        if os.path.exists(verify_path): os.unlink(verify_path)
    return {"path": gz_path, "bytes": os.path.getsize(gz_path), "integrity": "ok"}

def safe_delete_rows(c, table, where_sql, params=(), reason="cleanup", backup_dir=None):
    """Enforce verified backup BEFORE any row deletion. Aborts if backup verification fails."""
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", table):
        raise ValueError(f"invalid table name: {table}")
    bak = verified_backup(c, label=f"pre_delete_{table}_{reason}", backup_dir=backup_dir)
    with tx(c):
        n = c.execute(f"DELETE FROM {table} WHERE {where_sql}", tuple(params)).rowcount
    return {"deleted": n, "backup": bak}


def ledger_summary(c, ledger="paper"):
    """Separate summary for paper vs live ledger (never mixed)."""
    accts = c.execute("SELECT strategy, starting_cash FROM accounts WHERE COALESCE(ledger,'paper')=?", (ledger,)).fetchall()
    out = {"ledger": ledger, "accounts": {}, "open_positions": 0, "closed_positions": 0, "realized_pnl_usd": 0.0}
    for a in accts:
        st = a["strategy"]
        delta = c.execute("SELECT COALESCE(SUM(delta),0) FROM cash_ledger WHERE strategy=? AND COALESCE(ledger,'paper')=? AND COALESCE(archived,0)=0",
                          (st, ledger)).fetchone()[0]
        op = c.execute("SELECT COUNT(*) FROM positions WHERE strategy=? AND COALESCE(ledger,'paper')=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0",
                       (st, ledger)).fetchone()[0]
        cl = c.execute("SELECT COUNT(*) n, COALESCE(SUM(realized_proceeds_usd - entry_cost_usd),0) pnl FROM positions WHERE strategy=? AND COALESCE(ledger,'paper')=? AND state='CLOSED' AND COALESCE(archived,0)=0",
                       (st, ledger)).fetchone()
        out["accounts"][st] = {
            "starting_cash": round(float(a["starting_cash"] or 0), 4),
            "cash": round(float(a["starting_cash"] or 0) + float(delta or 0), 4),
            "open_positions": int(op),
            "closed_positions": int(cl["n"]),
            "realized_pnl_usd": round(float(cl["pnl"] or 0), 4),
        }
        out["open_positions"] += int(op)
        out["closed_positions"] += int(cl["n"])
        out["realized_pnl_usd"] = round(out["realized_pnl_usd"] + float(cl["pnl"] or 0), 4)
    return out
