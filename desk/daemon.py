"""Desk daemon: independent threads, each with its own SQLite connection.
PAPER ONLY - there is no code path that signs or sends a transaction."""
import gzip, json, os, shutil, signal, sqlite3, threading, time, traceback
from . import config, db, entries, exits, reconcile, evaluation, leaders, watcher, dashboard, live_gate
from .solana import RPC, sanitize_secret
from .ws_watcher import HeliusWSWatcher
from .jupiter import JupiterClient
from .rugcheck import RugcheckClient
from .grok import GrokClient
from .util import log, now

L = log("daemon"); STOP = threading.Event()
WS_REF = {"ws": None}

def write_heartbeat(c):
    t = now()
    db.set_control(c, "heartbeat_at", t, "daemon")
    try:
        hp = os.path.join(config.DATA_DIR, "heartbeat.json")
        tmp = hp + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": t, "pid": os.getpid(), "mode": live_gate.get_mode(c), "rules_version": config.RULES_VERSION}, f)
        os.replace(tmp, hp)
    except Exception:
        pass

def loop(name, interval, fn):
    def run():
        c = db.connect()
        while not STOP.is_set():
            t0 = time.time()
            try:
                fn(c)
            except Exception as e:
                msg = sanitize_secret(e)
                L.error("%s: %s\n%s", name, msg, sanitize_secret(traceback.format_exc()))
                try: db.fault(c, name, msg, "ERROR"); db.set_health(c, name, "ERROR", msg)
                except Exception: pass
            STOP.wait(max(0.5, interval - (time.time() - t0)))
    th = threading.Thread(target=run, name=name, daemon=True); th.start(); return th

def main():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    c = db.connect(); db.init(c)
    boot_mode = live_gate.enforce_safe_boot_mode(c)
    L.info("boot_mode=%s (restart never boots in LIVE)", boot_mode)
    with open(os.path.join(config.DATA_DIR, "desk.pid"), "w") as f: f.write(str(os.getpid()))
    n = reconcile.run(c, startup=True)
    c.execute("UPDATE selection_refreshes SET status='FAILED', error='interrupted_by_restart', finished_at=? WHERE status='RUNNING'", (now(),))
    c.execute("UPDATE scout_runs SET status='FAILED', error='interrupted_by_restart', finished_at=? WHERE status='RUNNING'", (now(),))
    db.set_control(c, "last_start", now(), "daemon")
    write_heartbeat(c)

    # Distinct RPC instances per caller so EVERY Helius call is metered & attributed accurately
    watch_rpc = RPC(caller="watcher")
    ws_decode_rpc = RPC(caller="watcher_ws")
    scout_rpc = RPC(caller="scout")
    hrpc = RPC(min_interval=config.RULES["history"]["decode_min_interval_s"], caller="history")
    jup, rug, grk = JupiterClient(), RugcheckClient(), GrokClient()
    L.info("start pid=%s rules=%s rpc=%s reconciled=%s", os.getpid(), config.RULES_VERSION, watch_rpc.provider, n)
    cl = entries.Clients(rug, jup, grk)

    # Helius WebSocket logsSubscribe live watcher (with 60s backup poll; 20s/10s fallback if WS fails)
    ws_watcher = HeliusWSWatcher(ws_decode_rpc, jup, log=L)
    WS_REF["ws"] = ws_watcher
    ws_started = ws_watcher.start()
    L.info("helius_ws started=%s available=%s", ws_started, ws_watcher.available)

    st = {"refreshing": False, "last_rug": 0, "last_backup": 0, "last_eq": 0, "last_poll": 0, "last_ckpt": 0}
    M = config.RULES.get("helius", {}).get("monitoring", {})

    def w_watch(c):
        wallets, _ = watcher.watched_wallets(c)
        ws_watcher.sync_wallets(wallets)
        nw = len(wallets)
        ws_ok = ws_watcher.is_healthy
        if ws_ok:
            mode = "websocket+60s_backup"
            poll_interval = M.get("ws_backup_poll_s", 60)
        else:
            poll_interval = M.get("fallback_poll_gt3_s", 20) if nw > 3 else M.get("fallback_poll_le3_s", 10)
            mode = f"fallback_poll_{poll_interval}s"
        db.set_control(c, "monitoring_mode", mode, "daemon")
        db.set_control(c, "ws_status_json", json.dumps(ws_watcher.status()), "daemon")
        write_heartbeat(c)
        if now() - st["last_poll"] < poll_interval:
            return
        st["last_poll"] = now()
        new, nw, errs = watcher.poll_once(c, watch_rpc, jup, L)
        db.set_health(c, "watcher", "OK" if not errs else "DEGRADED",
                      f"mode={mode} provider={watch_rpc.provider} wallets={nw} new_events={new} errors={len(errs)}")
        write_heartbeat(c)

    def w_entries(c):
        entries.process_pending(c, cl, L)

    def w_exits(c):
        reconcile.run(c); exits.tick(c, jup, L)

    def w_select(c):
        if st["refreshing"]: return
        due, reason, _ = leaders.scout_due(c)
        forced = db.get_control(c, "force_refresh") == "1"
        latest = c.execute("SELECT rules_version FROM selections ORDER BY published_at DESC LIMIT 1").fetchone()
        if latest and latest[0] != config.RULES_VERSION:
            due = True; reason = "rules_version_changed"
        if forced:
            db.set_control(c, "force_refresh", "0", actor="daemon"); due = True; reason = "manual_force_refresh"
        lastf = c.execute("SELECT MAX(started_at) t FROM scout_runs").fetchone()["t"]
        if due and (forced or not lastf or now() - lastf > 1800 or reason == "rules_version_changed"):
            st["refreshing"] = True
            try:
                v, ls, rid = leaders.scout_scan(c, scout_rpc, jup, grk, trigger=reason, log=L)
                L.info("scout published %s (run=%s) leaders=%s", v, rid, [l["label"] for l in ls])
            finally:
                st["refreshing"] = False

    def w_history(c):
        r = leaders.history_step(c, hrpc, log=L)
        db.set_health(c, "history", "OK" if r not in ("page_error", "throttled_credit_limit") else "DEGRADED", f"{hrpc.provider}:{r}")
        if r in ("idle", "throttled_credit_limit"): STOP.wait(30)

    def w_requalify(c):
        if not st["refreshing"]: leaders.requalify(c, jup, L, rpc=scout_rpc)

    def w_health(c):
        write_heartbeat(c)
        try:
            jup.prices([config.SOL_MINT]); db.set_health(c, "jupiter", "OK", "price probe")
        except Exception as e: db.set_health(c, "jupiter", "ERROR", sanitize_secret(e))
        if now() - st["last_rug"] > 600:
            raw = rug.fetch("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263")
            ok = isinstance(raw.get("summary"), dict)
            db.set_health(c, "rugcheck", "OK" if ok else "ERROR", "summary probe" if ok else str(raw.get("summary_error")))
            st["last_rug"] = now()
        if now() - grk.last_probe > config.RULES["grok"]["probe_interval_s"]:
            s = grk.probe(c)
            db.set_health(c, "grok", s, grk.detail)
        else:
            db.set_health(c, "grok", grk.status, grk.detail)
        # Helius credit usage & pre-limit warning
        hu = db.helius_usage_summary(c)
        if hu["throttle_scout"]:
            db.set_health(c, "helius_credits", "THROTTLED", hu["warning_message"] or "")
        elif hu["warning"]:
            db.set_health(c, "helius_credits", "WARN_CREDIT_LIMIT", hu["warning_message"] or "")
        else:
            db.set_health(c, "helius_credits", "OK", f"mode={hu['monitoring_mode']} today={hu['credits_today']:,}/{hu['daily_limit']:,} ({hu['daily_pct']}%) proj_mo={hu['projected_monthly_steady']:,}")
        # Periodic WAL TRUNCATE checkpoint & >1 GB DB size alert
        ckpt_s = config.RULES.get("db", {}).get("checkpoint_interval_s", 600)
        if now() - st["last_ckpt"] > ckpt_s:
            try: db.checkpoint_wal(c)
            except Exception: pass
            st["last_ckpt"] = now()
        ds = db.db_size_summary()
        if ds["alert_over_1gb"]:
            db.set_health(c, "db_size", "ALERT_OVER_1GB", f"DB+WAL={ds['total_mb']} MB (wal={ds['wal_mb']} MB) >= 1024 MB")
            db.fault(c, "db_size", f"Database size {ds['total_mb']} MB exceeds 1 GB alert threshold", "ERROR")
        else:
            db.set_health(c, "db_size", "OK", f"DB+WAL={ds['total_mb']} MB (wal={ds['wal_mb']} MB)")
        evaluation.coverage_tick(c)
        if now() - st["last_eq"] > 300:
            evaluation.snapshot_equity(c); st["last_eq"] = now()
        db.set_health(c, "health", "OK", "source probes, WAL check, and coverage tick complete")

    def w_backup(c):
        try:
            backup(c)
            db.set_health(c, "backup", "OK", "verified SQLite snapshot and store copy complete")
        except Exception as e:
            db.set_health(c, "backup", "DEGRADED", str(e)[:250])
            db.fault(c, "backup", str(e)[:250])

    loop("watcher", 5, w_watch); loop("entries", 1, w_entries)
    loop("exits", config.RULES["exits"]["tick_s"], w_exits); loop("selection", 60, w_select); loop("health", 60, w_health)
    loop("backup", 3600, w_backup)
    loop("history", 0.5, w_history); loop("requalify", 30, w_requalify)
    threading.Thread(target=dashboard.serve, daemon=True, name="dashboard").start()
    signal.signal(signal.SIGTERM, lambda *a: STOP.set()); signal.signal(signal.SIGINT, lambda *a: STOP.set())
    while not STOP.is_set(): STOP.wait(2)
    ws_watcher.stop()
    L.info("stop")

def backup(c):
    res = db.verified_backup(c, label="latest")
    os.makedirs(config.STORE_DIR, exist_ok=True)
    dest = os.path.join(config.STORE_DIR, "desk.db.gz")
    try:
        shutil.copyfile(res["path"], dest + ".tmp")
        os.replace(dest + ".tmp", dest)
    except OSError:
        if os.path.exists(dest + ".tmp"):
            try: os.unlink(dest + ".tmp")
            except OSError: pass
        shutil.copyfile(res["path"], dest)
    # Keep only latest 5 timestamped latest_*.db.gz backups locally
    bdir = os.path.dirname(res["path"])
    old = sorted(f for f in os.listdir(bdir) if f.startswith("latest_") and f.endswith(".db.gz"))
    for f in old[:-5]:
        try: os.unlink(os.path.join(bdir, f))
        except Exception: pass

if __name__ == "__main__":
    main()
