"""Jupiter lite-api (public, keyless) executable quotes and USD prices.
Verified live 2026-11-02: priceImpactPct is a FRACTION string (0.164 == 16.4%)."""
import threading, time
from . import config
from .util import http_json, HttpError, Timeout, now

QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
PRICE = "https://lite-api.jup.ag/price/v3"

class QuoteError(Exception):
    def __init__(self, kind, msg):
        super().__init__(f"{kind}: {msg}"); self.kind = kind

class JupiterClient:
    def __init__(self, min_interval=1.1):
        self._lock = threading.Lock(); self._last = 0.0; self.min_interval = min_interval
        self._px = {}

    def _throttle(self):
        with self._lock:
            w = self._last + self.min_interval - time.time()
            if w > 0: time.sleep(w)
            self._last = time.time()

    def quote(self, in_mint, out_mint, amount_raw, slippage_bps=500):
        self._throttle(); t = now()
        url = f"{QUOTE}?inputMint={in_mint}&outputMint={out_mint}&amount={int(amount_raw)}&slippageBps={slippage_bps}"
        try:
            _, d = http_json(url, timeout=10)
        except HttpError as e:
            b = e.body if isinstance(e.body, dict) else {}
            raise QuoteError(b.get("errorCode") or f"http_{e.status}", str(e.body)[:200])
        except (Timeout, OSError) as e:
            raise QuoteError("timeout", str(e))
        if not isinstance(d, dict) or "outAmount" not in d:
            raise QuoteError((d or {}).get("errorCode", "no_route"), str(d)[:200])
        return {"in_mint": in_mint, "out_mint": out_mint, "in_amount": int(d["inAmount"]), "out_amount": int(d["outAmount"]),
                "price_impact_pct": float(d.get("priceImpactPct") or 0) * 100.0, "swap_usd_value": float(d.get("swapUsdValue") or 0),
                "route": [r["swapInfo"]["label"] for r in d.get("routePlan", [])], "context_slot": d.get("contextSlot"),
                "quoted_at": t, "response_at": now(), "endpoint": QUOTE, "request_url": url, "raw_response": d}

    def prices(self, mints):
        self._throttle()
        try:
            _, d = http_json(f"{PRICE}?ids={','.join(mints)}", timeout=10)
        except (HttpError, Timeout, OSError) as e:
            raise QuoteError("price_unavailable", str(e))
        out = {}
        for m in mints:
            v = (d or {}).get(m)
            if v and v.get("usdPrice"):
                out[m] = {"usd": float(v["usdPrice"]), "decimals": v.get("decimals"), "liquidity": v.get("liquidity"), "at": now()}
        self._px.update(out)
        return out

    def sol_usd(self):
        c = self._px.get(config.SOL_MINT)
        if c and now() - c["at"] < 60: return c["usd"]
        return self.prices([config.SOL_MINT])[config.SOL_MINT]["usd"]

def buy_quote(jup, mint, usd_in, decimals):
    q = jup.quote(config.USDC_MINT, mint, round(usd_in * 1e6), config.RULES["execution"]["slippage_bps"])
    q["qty"] = q["out_amount"] / 10 ** decimals
    q["price_usd"] = usd_in / q["qty"] if q["qty"] else None
    return q

def sell_quote(jup, mint, qty, decimals):
    q = jup.quote(mint, config.USDC_MINT, int(qty * 10 ** decimals), config.RULES["execution"]["slippage_bps"])
    q["usd_out"] = q["out_amount"] / 1e6
    q["price_usd"] = q["usd_out"] / qty if qty else None
    return q


NO_ROUTE_CODES = {
    "COULD_NOT_FIND_ANY_ROUTE", "NO_ROUTES_FOUND", "TOKEN_NOT_TRADABLE",
    "ROUTE_PLAN_DOES_NOT_CONSUME_ALL_THE_AMOUNT", "no_route",
}

def confirm_no_sell_route(jup, mint, qty=1.0, decimals=6, retries=3):
    """Probe Jupiter /swap/v1/quote to distinguish explicit NO_ROUTE from transient API_ERROR/timeout.
    Returns ('NO_ROUTE', detail) | ('HAS_ROUTE', implied_usd_price) | ('API_ERROR', detail)."""
    raw_amt = max(int(qty * (10 ** int(decimals or 6))), 1000)
    last_err = None
    for attempt in range(retries):
        try:
            q = jup.quote(mint, config.USDC_MINT, raw_amt, config.RULES["execution"]["slippage_bps"])
            usd_out = q["out_amount"] / 1e6
            used_qty = raw_amt / (10 ** int(decimals or 6))
            return "HAS_ROUTE", (usd_out / used_qty if used_qty > 0 else None)
        except QuoteError as e:
            kind = str(e.kind or "")
            msg = str(e)
            if kind in NO_ROUTE_CODES or "Could not find any route" in msg or "not tradable" in msg.lower():
                return "NO_ROUTE", kind or msg[:120]
            last_err = msg[:160]
            if attempt < retries - 1:
                time.sleep(0.8 * (attempt + 1))
        except Exception as e:
            last_err = str(e)[:160]
            if attempt < retries - 1:
                time.sleep(0.8 * (attempt + 1))
    return "API_ERROR", last_err or "unknown_quote_error"
