"""python3 -m desk.cli {status|pause|resume|refresh|scout-now|grok-preview|grok-approve CAP|grok-revoke|archive-main|trace EVENT_ID|export DIR}"""
import csv, json, os, sys
from . import config, db, evaluation, leaders, grok as grokmod, trace
from .solana import RPC
from .jupiter import JupiterClient
from .util import iso

def main(a):
    c = db.connect(); db.init(c); cmd = a[0] if a else "status"
    if cmd in ("pause", "resume"):
        db.set_control(c, "entries_paused", "1" if cmd == "pause" else "0", "cli")
        print("entries_paused =", cmd == "pause", "(exits keep running)")
    elif cmd == "status":
        sel = leaders.active_selection(c)
        print(json.dumps({"mode": config.MODE, "live": config.LIVE_EXECUTION_STATUS, "rules": config.RULES_VERSION,
                          "entries_paused": db.get_control(c, "entries_paused") == "1",
                          "heartbeat_at": db.get_control(c, "heartbeat_at"),
                          "grok_gate": {"approved": grokmod.manual_approved(c), "hard_cap_usd": grokmod.hard_cap_usd(c)},
                          "selection": sel and {"version": sel["version"], "status": sel["status"], "expires": iso(sel["expires_at"]), "leaders": [l["label"] for l in sel["leaders"]]},
                          "test_lane": leaders.test_lane_status(c),
                          "funnels": {s: evaluation.funnel(c, s) for s in config.ALL_STRATEGIES},
                          "helius": db.helius_usage_summary(c),
                          "scout": leaders.latest_scout_summary(c),
                          "components": {k: v["status"] for k, v in evaluation.component_status(c).items()},
                          "metrics": {s: {k: v for k, v in evaluation.metrics(c, s).items() if k not in ("windows", "rejections")} for s in config.STRATEGIES}},
                         indent=1, default=str))
    elif cmd == "grok-preview":
        g = grokmod.GrokClient()
        res = grokmod.preview_call(c, g)
        print(json.dumps(res, indent=2, default=str))
        print("\nGrok entries remain DISABLED until you run: python3 -m desk.cli grok-approve <hard_cap_usd>")
    elif cmd == "grok-approve":
        cap = float(a[1]) if len(a) > 1 else float(config.RULES["grok"]["hard_spending_cap_usd"])
        ok_call = c.execute("SELECT id FROM grok_calls WHERE purpose IN ('preview','activation') AND status='OK' ORDER BY id DESC LIMIT 1").fetchone()
        if not ok_call:
            print("REFUSED: run 'python3 -m desk.cli grok-preview' first and verify one real schema-valid call.")
            sys.exit(1)
        db.set_control(c, "grok_hard_cap_usd", f"{cap:.2f}", "cli")
        db.set_control(c, "grok_entries_approved", "1", "cli")
        print(f"Grok entries APPROVED with hard spending cap = {cap:.2f} USD (preview call id={ok_call['id']})")
    elif cmd == "grok-revoke":
        db.set_control(c, "grok_entries_approved", "0", "cli")
        print("Grok entries REVOKED (disabled)")
    elif cmd == "scout-now":
        v, ls, rid = leaders.scout_scan(c, RPC(caller="scout_cli"), JupiterClient(), trigger="cli")
        print(json.dumps({"run_id": rid, "selection": v, "leaders": [l["label"] for l in ls]}, indent=2))
    elif cmd == "archive-main":
        note = a[1] if len(a) > 1 else f"archived_before_{config.RULES_VERSION}"
        counts = db.archive_strategy_history(c, config.STRATEGIES, note=note)
        print(json.dumps({"archived": counts, "note": note, "baseline_cash": db.cash(c, "baseline"), "grok_cash": db.cash(c, "grok")}, indent=2))
    elif cmd == "trace":
        print(json.dumps(trace.trace(c, int(a[1])), indent=1, default=str))
    elif cmd == "refresh":
        db.set_control(c, "force_refresh", "1")
        print("force_refresh requested; the daemon's selection thread starts a scout scan within 60s")
    elif cmd == "export":
        d = a[1] if len(a) > 1 else os.path.join(config.DATA_DIR, "export"); os.makedirs(d, exist_ok=True)
        for t in ("events", "decisions", "orders", "fills", "positions", "cash_ledger", "selections", "leader_stats", "grok_calls", "coverage", "eval_windows", "equity_snapshots", "helius_usage", "scout_runs"):
            rows = c.execute(f"SELECT * FROM {t}").fetchall()
            with open(os.path.join(d, t + ".csv"), "w", newline="") as f:
                w = csv.writer(f)
                if rows: w.writerow(rows[0].keys()); w.writerows(rows)
        print("exported to", d)
    else:
        print(__doc__)

if __name__ == "__main__":
    main(sys.argv[1:])
