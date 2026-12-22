"""Solana RPC + Helius Enhanced Transactions reads + leader swap parsing.
Read-only; no wallet keys, no signing. HELIUS_API_KEY is read from env at runtime and
NEVER written to logs, DB, or exception text."""
import os, re, threading, time
from . import config
from .util import http_json, HttpError, Timeout

RPC_URL = "https://api.mainnet-beta.solana.com"
HELIUS_RPC_BASE = "https://mainnet.helius-rpc.com/"
HELIUS_ENHANCED_BASE = "https://api-mainnet.helius-rpc.com/v0/transactions"
_KEY_RE = re.compile(r'(api-key=)[^&\s"\' ]+', re.I)

def sanitize_secret(text):
    return _KEY_RE.sub(r"\1[REDACTED]", str(text))

class RPC:
    def __init__(self, url=None, min_interval=None, use_env_helius=True, usage_cb=None, caller="rpc"):
        self._helius_key = (os.environ.get("HELIUS_API_KEY") or "").strip() if (use_env_helius and url is None) else ""
        if url is not None:
            self.url = url
        elif self._helius_key:
            self.url = f"{HELIUS_RPC_BASE}?api-key={self._helius_key}"
        else:
            self.url = RPC_URL
        if min_interval is None:
            self.min_interval = 0.12 if self._helius_key else 0.35
        else:
            self.min_interval = min_interval
        self._lock = threading.Lock(); self._last = 0.0; self._id = 0
        self._enh_lock = threading.Lock(); self._enh_last = 0.0
        self._usage_cb = usage_cb; self._caller = caller

    @property
    def has_enhanced(self):
        return bool(self._helius_key)

    @property
    def provider(self):
        return "helius" if self._helius_key else "public_solana_rpc"

    def _record_usage(self, method):
        if not self._helius_key:
            return
        w = config.RULES.get("helius", {}).get("weights", {})
        credits = int(w.get(method, w.get("default", 1)))
        if self._usage_cb is not None:
            try: self._usage_cb(method, credits, self._caller)
            except Exception: pass
            return
        try:
            from . import db as _db
            c = _db.connect()
            try: _db.log_helius_usage(c, method, credits, self._caller)
            finally: c.close()
        except Exception:
            pass

    def call(self, method, params, retries=4):
        for i in range(retries):
            with self._lock:
                w = self._last + self.min_interval - time.time()
                if w > 0: time.sleep(w)
                self._last = time.time(); self._id += 1; rid = self._id
            try:
                _, r = http_json(self.url, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, timeout=20)
                self._record_usage(method)
            except HttpError as e:
                if e.status in (429, 502, 503, 504) and i < retries - 1:
                    time.sleep(1.5 * (i + 1)); continue
                raise HttpError(e.status, sanitize_secret(e.body)) from None
            except Timeout:
                if i < retries - 1: time.sleep(1 + i); continue
                raise Timeout(f"rpc {method} timeout") from None
            except Exception as e:
                raise RuntimeError(sanitize_secret(e)) from None
            if "error" in r:
                if r["error"].get("code") in (-32005, 429) and i < retries - 1:
                    time.sleep(1.5 * (i + 1)); continue
                raise RuntimeError(sanitize_secret(f"rpc {method}: {r['error']}"))
            return r["result"]

    def signatures(self, wallet, limit=100, before=None, until=None):
        p = {"limit": limit}
        if before: p["before"] = before
        if until: p["until"] = until
        return self.call("getSignaturesForAddress", [wallet, p])

    def transaction(self, sig):
        return self.call("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])

    def enhanced_transactions(self, sigs, retries=4):
        """Batch decode up to 100 signatures via Helius Enhanced Transactions API."""
        if not self._helius_key or not sigs:
            return []
        url = f"{HELIUS_ENHANCED_BASE}?api-key={self._helius_key}"
        for i in range(retries):
            with self._enh_lock:
                w = self._enh_last + 0.45 - time.time()
                if w > 0: time.sleep(w)
                self._enh_last = time.time()
            try:
                _, r = http_json(url, {"transactions": list(sigs)}, timeout=25)
                self._record_usage("enhanced_transactions")
                return r if isinstance(r, list) else []
            except HttpError as e:
                if e.status in (429, 502, 503, 504) and i < retries - 1:
                    time.sleep(1.5 * (i + 1)); continue
                raise HttpError(e.status, sanitize_secret(e.body)) from None
            except Timeout:
                if i < retries - 1: time.sleep(1 + i); continue
                raise Timeout("helius enhanced_transactions timeout") from None
            except Exception as e:
                raise RuntimeError(sanitize_secret(e)) from None

    def token_accounts_by_owner(self, wallet, mint):
        """Return list of token account pubkeys owned by wallet for mint (metered 1 credit)."""
        res = self.call("getTokenAccountsByOwner", [wallet, {"mint": mint}, {"encoding": "jsonParsed"}])
        return [x.get("pubkey") for x in (res or {}).get("value", []) if x.get("pubkey")]

def _amt(b):
    u = b["uiTokenAmount"]
    return int(u["amount"]) / (10 ** int(u["decimals"]))

def parse_swaps(tx, wallet):
    """Return (trades, reason). A trade is counted only when the leader signed, the token
    delta is on leader-owned token accounts and a quote asset moved the opposite way.
    Airdrops/transfers/token-to-token are excluded with an explicit reason."""
    if tx is None: return [], "tx_not_found"
    meta = tx.get("meta") or {}
    if meta.get("err") is not None: return [], "tx_failed"
    msg = tx["transaction"]["message"]; keys = msg["accountKeys"]
    idx = next((i for i, k in enumerate(keys) if k["pubkey"] == wallet), None)
    if idx is None: return [], "wallet_not_in_keys"
    if not keys[idx].get("signer"): return [], "leader_not_signer"
    deltas = {}
    for b in meta.get("preTokenBalances") or []:
        if b.get("owner") == wallet: deltas[b["mint"]] = deltas.get(b["mint"], 0) - _amt(b)
    pre_qty = {m: -v for m, v in deltas.items()}
    for b in meta.get("postTokenBalances") or []:
        if b.get("owner") == wallet: deltas[b["mint"]] = deltas.get(b["mint"], 0) + _amt(b)
    sol = (meta["postBalances"][idx] - meta["preBalances"][idx]) / 1e9
    if idx == 0: sol += meta.get("fee", 0) / 1e9   # network fee is not swap value
    quote = {"SOL": sol + deltas.pop(config.SOL_MINT, 0.0)}
    pre_qty.pop(config.SOL_MINT, None)
    for m, n in ((config.USDC_MINT, "USDC"), (config.USDT_MINT, "USDT")):
        quote[n] = deltas.pop(m, 0.0); pre_qty.pop(m, None)
    moved = {m: d for m, d in deltas.items() if abs(d) > 0}
    if not moved: return [], "no_token_delta"
    if len(moved) > 1: return [], "multi_token_delta"
    mint, d = next(iter(moved.items()))
    # dominant quote leg
    qn, qv = max(quote.items(), key=lambda kv: abs(kv[1]) * (1 if kv[0] != "SOL" else 150))
    side = None
    if d > 0 and qv < 0: side = "BUY"
    elif d < 0 and qv > 0: side = "SELL"
    if side is None: return [], "no_opposite_quote_flow"
    if qn == "SOL" and abs(qv) < 0.0005: return [], "dust_quote"
    pre = pre_qty.get(mint, 0.0)
    return [{"signature": tx["transaction"]["signatures"][0], "slot": tx.get("slot"), "block_time": tx.get("blockTime"),
             "mint": mint, "side": side, "token_qty": abs(d), "leader_pre_qty": pre, "leader_post_qty": max(pre + d, 0.0),
             "quote_asset": qn, "quote_amount": abs(qv)}], "ok"

def parse_helius_swaps(tx, wallet):
    """Parse one Helius Enhanced Transaction into the same (trades, reason) shape as parse_swaps."""
    if tx is None: return [], "tx_not_found"
    if tx.get("transactionError") is not None: return [], "tx_failed"
    if tx.get("feePayer") != wallet: return [], "leader_not_signer"
    deltas = {}; sol = 0.0
    for ad in tx.get("accountData") or []:
        if ad.get("account") == wallet:
            sol += (ad.get("nativeBalanceChange") or 0) / 1e9
        for tb in ad.get("tokenBalanceChanges") or []:
            if tb.get("userAccount") == wallet:
                raw = tb.get("rawTokenAmount") or {}
                amt = int(raw.get("tokenAmount") or 0) / (10 ** int(raw.get("decimals") or 0))
                m = tb.get("mint")
                if m: deltas[m] = deltas.get(m, 0.0) + amt
    sol += (tx.get("fee") or 0) / 1e9
    quote = {"SOL": sol + deltas.pop(config.SOL_MINT, 0.0)}
    for m, n in ((config.USDC_MINT, "USDC"), (config.USDT_MINT, "USDT")):
        quote[n] = deltas.pop(m, 0.0)
    moved = {m: d for m, d in deltas.items() if abs(d) > 0}
    if not moved: return [], "no_token_delta"
    if len(moved) > 1: return [], "multi_token_delta"
    mint, d = next(iter(moved.items()))
    qn, qv = max(quote.items(), key=lambda kv: abs(kv[1]) * (1 if kv[0] != "SOL" else 150))
    side = "BUY" if (d > 0 and qv < 0) else ("SELL" if (d < 0 and qv > 0) else None)
    if side is None: return [], "no_opposite_quote_flow"
    if qn == "SOL" and abs(qv) < 0.0005: return [], "dust_quote"
    return [{"signature": tx["signature"], "slot": tx.get("slot"), "block_time": tx.get("timestamp"),
             "mint": mint, "side": side, "token_qty": abs(d), "leader_pre_qty": None, "leader_post_qty": None,
             "quote_asset": qn, "quote_amount": abs(qv)}], "ok"


def record_helius_ws_usage(c, n_bytes, caller="watcher_ws"):
    """Meter uncompressed WebSocket bytes at Helius official rate: 2 credits per 0.1 MB (100,000 bytes)."""
    if n_bytes <= 0:
        return 0.0
    rate = float(config.RULES.get("helius", {}).get("ws_credits_per_0_1mb", 2.0))
    credits = (float(n_bytes) / 100000.0) * rate
    try:
        from . import db as _db
        _db.log_helius_usage(c, "ws_logsSubscribe", credits, caller)
    except Exception:
        pass
    return credits

def find_token_account_in_tx(tx, wallet, mint):
    """Extract the exact SPL/Token-2022 account pubkey for (wallet, mint) from a parsed tx's token balances."""
    if not tx:
        return None
    meta = tx.get("meta") or {}
    keys = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
    for lst in (meta.get("preTokenBalances") or [], meta.get("postTokenBalances") or []):
        for b in lst:
            if b.get("owner") == wallet and b.get("mint") == mint:
                ai = b.get("accountIndex")
                if ai is not None and 0 <= ai < len(keys):
                    k = keys[ai]
                    return k.get("pubkey") if isinstance(k, dict) else k
    return None

def parse_token_inbound(tx, wallet, mint):
    """Inspect a parsed transaction to see if wallet received mint via BUY (swap) or TRANSFER_OR_AIRDROP.
    Returns dict or None if this tx did not increase wallet's balance of mint."""
    if tx is None:
        return None
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return None
    pre_amt = 0.0
    post_amt = 0.0
    for b in meta.get("preTokenBalances") or []:
        if b.get("owner") == wallet and b.get("mint") == mint:
            pre_amt += _amt(b)
    for b in meta.get("postTokenBalances") or []:
        if b.get("owner") == wallet and b.get("mint") == mint:
            post_amt += _amt(b)
    delta = post_amt - pre_amt
    if delta <= 1e-12:
        return None
    sig = ((tx.get("transaction") or {}).get("signatures") or [None])[0]
    bt = tx.get("blockTime")
    trs, why = parse_swaps(tx, wallet)
    for tr in trs:
        if tr.get("mint") == mint and tr.get("side") == "BUY":
            return {
                "origin_type": "BUY",
                "origin_sig": sig,
                "buy_block_time": bt,
                "buy_qty": tr["token_qty"],
                "buy_quote_asset": tr["quote_asset"],
                "buy_quote_amount": tr["quote_amount"],
                "detail": {"parse_reason": why},
            }
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = msg.get("accountKeys") or []
    idx = next((i for i, k in enumerate(keys) if (k.get("pubkey") if isinstance(k, dict) else k) == wallet), None)
    signer = bool(idx is not None and isinstance(keys[idx], dict) and keys[idx].get("signer"))
    if signer:
        sol_d = (meta["postBalances"][idx] - meta["preBalances"][idx]) / 1e9
        if idx == 0:
            sol_d += meta.get("fee", 0) / 1e9
        q_deltas = {"SOL": sol_d}
        for b in meta.get("preTokenBalances") or []:
            if b.get("owner") == wallet and b.get("mint") in config.QUOTE_MINTS:
                qn = config.QUOTE_MINTS[b["mint"]]; q_deltas[qn] = q_deltas.get(qn, 0.0) - _amt(b)
        for b in meta.get("postTokenBalances") or []:
            if b.get("owner") == wallet and b.get("mint") in config.QUOTE_MINTS:
                qn = config.QUOTE_MINTS[b["mint"]]; q_deltas[qn] = q_deltas.get(qn, 0.0) + _amt(b)
        qn, qv = min(q_deltas.items(), key=lambda kv: kv[1] * (150 if kv[0] == "SOL" else 1))
        if (qn == "SOL" and qv <= -0.0005) or (qn != "SOL" and qv <= -0.05):
            return {
                "origin_type": "BUY",
                "origin_sig": sig,
                "buy_block_time": bt,
                "buy_qty": delta,
                "buy_quote_asset": qn,
                "buy_quote_amount": abs(qv),
                "detail": {"parse_reason": why, "fallback_quote_match": True},
            }
    return {
        "origin_type": "TRANSFER_OR_AIRDROP",
        "origin_sig": sig,
        "buy_block_time": bt,
        "buy_qty": delta,
        "buy_quote_asset": None,
        "buy_quote_amount": 0.0,
        "detail": {"parse_reason": why, "leader_signer": signer},
    }
