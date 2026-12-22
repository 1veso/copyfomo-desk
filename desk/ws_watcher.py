"""Helius WebSocket logsSubscribe live watcher with reconnect, ping keepalive,
uncompressed-byte credit metering (2 credits / 0.1 MB), and latency tracking."""
import json, os, threading, time
from . import config, db, watcher
from .solana import sanitize_secret, record_helius_ws_usage
from .leaders import decode_sig
from .util import now

try:
    import websocket
except ImportError:
    websocket = None

HELIUS_WS_BASE = "wss://mainnet.helius-rpc.com/"

class HeliusWSWatcher:
    def __init__(self, rpc, jup, log=None):
        self.rpc = rpc
        self.jup = jup
        self.log = log
        self._key = (os.environ.get("HELIUS_API_KEY") or "").strip()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._ws = None
        self._thread = None
        self._connected = False
        self._connected_at = 0.0
        self._last_msg_at = 0.0
        self._last_error = None
        self._reconnects = 0
        self._msgs_received = 0
        self._notifs_received = 0
        self._bytes_received = 0
        self._credits_est = 0.0
        self._sub_id_to_wallet = {}
        self._req_id_to_wallet = {}
        self._wallet_to_sub_id = {}
        self._next_req_id = 1
        self._watched = set()
        self._latencies = []

    @property
    def available(self):
        return bool(websocket is not None and self._key and config.RULES.get("helius", {}).get("monitoring", {}).get("ws_enabled", True))

    @property
    def is_healthy(self):
        with self._lock:
            return bool(self._connected and self._wallet_to_sub_id)

    def status(self):
        with self._lock:
            lats = list(self._latencies[-20:])
            det_vals = [x["detect_delay_s"] for x in lats if x.get("detect_delay_s") is not None]
            return {
                "available": self.available,
                "connected": self._connected,
                "connected_at": self._connected_at or None,
                "last_msg_at": self._last_msg_at or None,
                "subscriptions": len(self._wallet_to_sub_id),
                "watched_wallets": sorted(self._watched),
                "reconnects": self._reconnects,
                "messages_received": self._msgs_received,
                "notifications_received": self._notifs_received,
                "bytes_received": self._bytes_received,
                "ws_credits_est": round(self._credits_est, 4),
                "last_error": self._last_error,
                "recent_latencies": lats[-5:],
                "median_detect_delay_s": round(sorted(det_vals)[len(det_vals)//2], 2) if det_vals else None,
            }

    def start(self):
        if not self.available:
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._thread = threading.Thread(target=self._run_loop, name="helius-ws", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        with self._lock:
            ws = self._ws
        if ws is not None:
            try: ws.close()
            except Exception: pass

    def sync_wallets(self, wallets):
        desired = set(wallets)
        with self._lock:
            self._watched = desired
            ws = self._ws
            connected = self._connected
            current = dict(self._wallet_to_sub_id)
        if not (ws and connected):
            return
        for w, sid in current.items():
            if w not in desired:
                self._send_unsubscribe(ws, w, sid)
        for w in desired:
            if w not in current:
                self._send_subscribe(ws, w)

    def _send_subscribe(self, ws, wallet):
        with self._lock:
            rid = self._next_req_id; self._next_req_id += 1
            self._req_id_to_wallet[rid] = wallet
        payload = json.dumps({
            "jsonrpc": "2.0", "id": rid, "method": "logsSubscribe",
            "params": [{"mentions": [wallet]}, {"commitment": "confirmed"}],
        })
        try:
            ws.send(payload)
        except Exception as e:
            with self._lock: self._last_error = sanitize_secret(e)[:200]

    def _send_unsubscribe(self, ws, wallet, sub_id):
        with self._lock:
            rid = self._next_req_id; self._next_req_id += 1
            self._wallet_to_sub_id.pop(wallet, None)
            self._sub_id_to_wallet.pop(sub_id, None)
        try:
            ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": "logsUnsubscribe", "params": [sub_id]}))
        except Exception:
            pass

    def _handle_notification(self, c, wallet, val, det_ts):
        sig = val.get("signature")
        if not sig or val.get("err") is not None:
            return
        ex = c.execute("SELECT status FROM sig_log WHERE wallet=? AND signature=?", (wallet, sig)).fetchone()
        if ex and ex["status"] == "DECODED":
            return
        c.execute("""INSERT OR IGNORE INTO sig_log(wallet,signature,source,block_time,slot,sig_err,status,fetched_at)
                     VALUES(?,?,'live',NULL,?,0,'PENDING',?)""", (wallet, sig, None, det_ts))
        try:
            trs, why = decode_sig(c, self.rpc, wallet, sig)
            dec_ts = now()
            bt = None
            row = c.execute("SELECT block_time FROM sig_log WHERE wallet=? AND signature=?", (wallet, sig)).fetchone()
            if trs:
                bt = trs[0].get("block_time")
                sol_usd = self.jup.sol_usd()
                sel = c.execute("SELECT version FROM selections ORDER BY published_at DESC LIMIT 1").fetchone()
                sel_ver = sel["version"] if sel else None
                for tr in trs:
                    if watcher.ingest_trade(c, wallet, tr, sol_usd, sel_ver, source="helius_ws", detected_at=det_ts):
                        if self.log:
                            self.log.info("ws_event %s %s %s $%.0f detect_delay=%.2fs", wallet[:6], tr["side"], tr["mint"][:6],
                                          tr["quote_amount"] * (sol_usd if tr["quote_asset"] == "SOL" else 1.0),
                                          (det_ts - bt) if bt else -1)
            elif row and row["block_time"]:
                bt = row["block_time"]
            entry = {
                "sig": sig, "wallet": wallet, "block_time": bt,
                "detected_at": det_ts, "decoded_at": dec_ts,
                "detect_delay_s": round(det_ts - bt, 2) if bt else None,
                "decode_delay_s": round(dec_ts - det_ts, 2),
                "n_trades": len(trs),
            }
            with self._lock:
                self._latencies.append(entry)
                if len(self._latencies) > 50:
                    self._latencies = self._latencies[-50:]
        except Exception as e:
            if self.log:
                self.log.warning("ws decode %s %s: %s", wallet[:6], sig[:10], sanitize_secret(e))

    def _run_loop(self):
        backoff = 2.0
        ping_s = config.RULES.get("helius", {}).get("monitoring", {}).get("ws_ping_interval_s", 45)
        while not self._stop.is_set():
            c = db.connect()
            try:
                ws_list, _ = watcher.watched_wallets(c)
                with self._lock:
                    self._watched = set(ws_list)
                url = f"{HELIUS_WS_BASE}?api-key={self._key}"

                def on_open(ws):
                    with self._lock:
                        self._connected = True
                        self._connected_at = now()
                        self._last_error = None
                        self._sub_id_to_wallet.clear()
                        self._wallet_to_sub_id.clear()
                        self._req_id_to_wallet.clear()
                        targets = sorted(self._watched)
                    for w in targets:
                        self._send_subscribe(ws, w)
                    if self.log:
                        self.log.info("helius_ws connected; subscribing to %d wallets", len(targets))

                def on_message(ws, message):
                    det_ts = now()
                    n_bytes = len(message.encode("utf-8")) if isinstance(message, str) else len(message)
                    cr = record_helius_ws_usage(c, n_bytes, caller="watcher_ws")
                    with self._lock:
                        self._msgs_received += 1
                        self._bytes_received += n_bytes
                        self._credits_est += cr
                        self._last_msg_at = det_ts
                    try:
                        d = json.loads(message)
                    except Exception:
                        return
                    if "result" in d and "id" in d and isinstance(d["result"], int):
                        with self._lock:
                            w = self._req_id_to_wallet.pop(d["id"], None)
                            if w:
                                self._sub_id_to_wallet[d["result"]] = w
                                self._wallet_to_sub_id[w] = d["result"]
                        return
                    if d.get("method") == "logsNotification":
                        params = d.get("params") or {}
                        sid = params.get("subscription")
                        val = (params.get("result") or {}).get("value") or {}
                        with self._lock:
                            self._notifs_received += 1
                            w = self._sub_id_to_wallet.get(sid)
                        if w:
                            self._handle_notification(c, w, val, det_ts)

                def on_error(ws, err):
                    msg = sanitize_secret(err)[:200]
                    with self._lock:
                        self._last_error = msg
                    if self.log:
                        self.log.warning("helius_ws error: %s", msg)

                def on_close(ws, code, msg):
                    with self._lock:
                        self._connected = False
                        self._sub_id_to_wallet.clear()
                        self._wallet_to_sub_id.clear()

                app = websocket.WebSocketApp(url, on_open=on_open, on_message=on_message, on_error=on_error, on_close=on_close)
                with self._lock:
                    self._ws = app
                app.run_forever(ping_interval=ping_s, ping_timeout=15)
                backoff = 2.0 if (now() - self._connected_at > 30) else min(backoff * 2, 60.0)
            except Exception as e:
                with self._lock:
                    self._connected = False
                    self._last_error = sanitize_secret(e)[:200]
                backoff = min(backoff * 2, 60.0)
            finally:
                try: c.close()
                except Exception: pass
            if not self._stop.is_set():
                with self._lock:
                    self._reconnects += 1
                self._stop.wait(backoff)
