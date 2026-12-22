#!/usr/bin/env python3
"""Send-only Telegram alerter for the Copyfomo desk. Only calls sendMessage."""
import json, os, sqlite3, time, urllib.request, urllib.parse
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "desk.db")
STATE = os.path.join(ROOT, "data", "tg_alert_state.json")
LOG = os.path.join(ROOT, "logs", "tg_monitor.log")
API = "http://127.0.0.1:8797/api/state"
POLL, GRACE, HB_SILENT = 10, 45, 300

def log(msg):
    try:
        with open(LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S %Z ") + str(msg) + "\n")
    except Exception:
        pass

def chat_id():
    v = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not v:
        try:
            v = open(os.path.join(ROOT, "data", "telegram_chat_id.txt")).read().strip()
        except Exception:
            v = ""
    return v

def send(text):
    if not text.startswith("[COPYFOMO]"):
        text = "[COPYFOMO] " + text
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    cid = chat_id()
    if not tok or not cid:
        log("send skipped: token or chat id missing"); return None
    data = urllib.parse.urlencode({"chat_id": cid, "text": text, "disable_web_page_preview": "true"}).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request("https://api.telegram.org/bot" + tok + "/sendMessage", data=data)
            with urllib.request.urlopen(req, timeout=15) as r:
                body = json.loads(r.read().decode())
                log("sendMessage status=%s ok=%s message_id=%s" % (r.status, body.get("ok"), (body.get("result") or {}).get("message_id")))
                return body
        except Exception as e:
            log("sendMessage error attempt=%d type=%s code=%s" % (attempt + 1, type(e).__name__, getattr(e, "code", "")))
            time.sleep(3)
    return None

def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return None

def save_state(s):
    tmp = STATE + ".tmp"
    json.dump(s, open(tmp, "w")); os.replace(tmp, STATE)

def positions():
    c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=5)
    try:
        rows = c.execute("select id,strategy,mint,symbol,leader_wallet,entry_cost_usd,state,close_reason,realized_proceeds_usd from positions where coalesce(archived,0)=0").fetchall()
        cash = dict(c.execute("select strategy,sum(delta) from cash_ledger where coalesce(archived,0)=0 group by strategy").fetchall())
    finally:
        c.close()
    return rows, cash

def pid_alive():
    try:
        pid = int(open(os.path.join(ROOT, "data", "desk.pid")).read().strip())
        os.kill(pid, 0); return True
    except Exception:
        return False

def api_state():
    try:
        with urllib.request.urlopen(API, timeout=5) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None

def hb_age():
    try:
        return time.time() - float(json.load(open(os.path.join(ROOT, "data", "heartbeat.json")))["ts"])
    except Exception:
        return None

def lane(strategy):
    return "TEST" if str(strategy).lower().startswith("test") else "MAIN:%s" % strategy

def leaders_text(st):
    try:
        sel = st.get("selection") or {}
        ls = sel.get("leaders") or sel.get("active") or []
        names = [ (x.get("name") or x.get("label") or x.get("wallet", "")[:6]) if isinstance(x, dict) else str(x)[:10] for x in ls ]
        return ", ".join(names) or "none"
    except Exception:
        return "n/a"

def main():
    log("tg_monitor start pid=%d" % os.getpid())
    s = load_state()
    if s is None:
        rows, _ = positions()
        s = {"open": [r[0] for r in rows if r[6] != "CLOSED"], "closed": [r[0] for r in rows if r[6] == "CLOSED"],
             "seen": [r[0] for r in rows], "down": False, "down_since": None, "bad_since": None}
        save_state(s); log("state initialized seen=%d" % len(s["seen"]))
    while True:
        try:
            try:
                rows, cash = positions()
                for (pid, strat, mint, sym, leader, cost, state, reason, proceeds) in rows:
                    if pid not in s["seen"]:
                        s["seen"].append(pid)
                        send("[COPYFOMO] Trade opened (PAPER)\nLane: %s\nToken: %s (%s)\nEntry: $%.2f\nLeader: %s" % (lane(strat), sym or "?", mint, cost or 0, leader))
                        if state != "CLOSED": s["open"].append(pid)
                    if state == "CLOSED" and pid not in s["closed"]:
                        s["closed"].append(pid)
                        if pid in s["open"]: s["open"].remove(pid)
                        pnl = (proceeds or 0) - (cost or 0)
                        pct = pnl / cost * 100 if cost else 0
                        send("[COPYFOMO] Trade closed (PAPER)\nLane: %s\nToken: %s (%s)\nReason: %s\nPnL: $%+.2f (%+.1f%%)\nLane cash (ledger): $%.2f" % (lane(strat), sym or "?", mint, reason, pnl, pct, cash.get(strat) or 0))
                save_state(s)
            except Exception as e:
                log("db read error %s: %s" % (type(e).__name__, e))
            now = time.time()
            st = api_state(); alive = pid_alive(); age = hb_age()
            problem = None
            if not alive: problem = "daemon not running"
            elif st is None: problem = ":8797/api/state unreachable"
            if age is not None and age > HB_SILENT: problem = "heartbeat silent %.0fs" % age
            if problem:
                if s.get("bad_since") is None: s["bad_since"] = now
                grace = 0 if problem.startswith("heartbeat") else GRACE
                if not s["down"] and now - s["bad_since"] >= grace:
                    s["down"] = True; s["down_since"] = s["bad_since"]
                    send("[COPYFOMO] DESK DOWN: %s (since %s CET)." % (problem, time.strftime("%H:%M:%S", time.localtime(s["bad_since"]))))
            else:
                if s["down"]:
                    dur = now - (s["down_since"] or now)
                    send("[COPYFOMO] Desk back up after %dm%02ds. Mode=%s, leaders: %s" % (dur // 60, dur % 60, st.get("mode"), leaders_text(st)))
                s["down"] = False; s["down_since"] = None; s["bad_since"] = None
            save_state(s)
        except Exception as e:
            log("loop error %s: %s" % (type(e).__name__, e))
        time.sleep(POLL)

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--send":
        b = send(sys.argv[2]); print(json.dumps({"ok": (b or {}).get("ok"), "message_id": ((b or {}).get("result") or {}).get("message_id")}))
    else:
        main()
