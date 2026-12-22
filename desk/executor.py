"""Unified execution abstraction for PAPER and LIVE (Jupiter direct).
Same signals, checks, limits, and exit logic for both; ONLY the executor differs.
LIVE uses Jupiter Swap API with its own Solana wallet (never Copyfomo).
NO private keys are ever stored, printed, or logged."""
import os
from . import config, db, live_gate
from .jupiter import JupiterClient, buy_quote, sell_quote, QuoteError
from .util import http_json, HttpError, Timeout, now

# Verified against official Jupiter docs (https://dev.jup.ag/docs/swap & https://dev.jup.ag/docs/ultra/fees)
JUPITER_DOCS_VERIFIED = {
    "verified_date": "2026-12-22",
    "docs_urls": [
        "https://dev.jup.ag/docs/swap",
        "https://dev.jup.ag/api-reference/swap/quote",
        "https://dev.jup.ag/api-reference/swap/swap",
        "https://dev.jup.ag/docs/ultra/fees",
    ],
    "swap_v2_order_url": "https://api.jup.ag/swap/v2/order",
    "swap_v2_execute_url": "https://api.jup.ag/swap/v2/execute",
    "swap_v2_build_url": "https://api.jup.ag/swap/v2/build",
    "swap_v1_quote_url": "https://lite-api.jup.ag/swap/v1/quote",
    "swap_v1_swap_url": "https://api.jup.ag/swap/v1/swap",
    "auth": "Quotes on /swap/v2/order (without taker) and lite-api.jup.ag/swap/v1/quote are keyless; api.jup.ag production endpoints use header x-api-key.",
    "fees": {
        "meta_aggregator_order_bps": {
            "sol_stable": 2,
            "lst_stable": 5,
            "standard_tokens": 10,
            "new_tokens_lt_24h": 50,
        },
        "router_build_bps": 0,
        "solana_base_fee_lamports": 5000,
        "priority_fee_lamports_est": 100000,
    },
    "paper_comparison_fee_pct_per_side": 0.10,  # 10 bps (standard token Meta-Aggregator fee; 0% on Router /build)
}


class LiveExecutionLockedError(RuntimeError):
    pass


class BaseExecutor:
    name = "base"
    ledger = "paper"

    def quote_entry(self, jup, mint, ticket_usd, decimals):
        raise NotImplementedError

    def quote_exit(self, jup, mint, qty, decimals):
        raise NotImplementedError


class PaperExecutor(BaseExecutor):
    name = "paper"
    ledger = "paper"

    def quote_entry(self, jup, mint, ticket_usd, decimals):
        fee = config.RULES["costs"]["copyfomo_fee_pct_per_side"] / 100.0
        swap_usd = ticket_usd * (1.0 - fee)
        return buy_quote(jup, mint, swap_usd, decimals)

    def quote_exit(self, jup, mint, qty, decimals):
        return sell_quote(jup, mint, qty, decimals)


class JupiterLiveExecutor(BaseExecutor):
    """Live executor using Jupiter direct with its own Solana wallet (not Copyfomo).
    Strictly locked behind live_gate. Simulation-only when not unlocked on user's server."""
    name = "jupiter_live"
    ledger = "live"

    def __init__(self, jup=None, rpc=None):
        self.jup = jup or JupiterClient()
        self.rpc = rpc

    def wallet_pubkey(self):
        """Return configured public key only (NEVER reads/logs private key)."""
        return (os.environ.get("SOLANA_WALLET_PUBKEY") or "").strip() or None

    def assert_unlocked(self, c):
        mode = live_gate.get_mode(c)
        if mode != "LIVE":
            raise LiveExecutionLockedError(f"JupiterLiveExecutor blocked: mode={mode} (must be LIVE)")
        on_srv, det = live_gate._is_user_server()
        if not on_srv:
            raise LiveExecutionLockedError(f"JupiterLiveExecutor blocked: not on user server ({det})")

    def quote_entry(self, jup, mint, ticket_usd, decimals):
        fee = JUPITER_DOCS_VERIFIED["paper_comparison_fee_pct_per_side"] / 100.0
        swap_usd = ticket_usd * (1.0 - fee)
        return buy_quote(jup or self.jup, mint, swap_usd, decimals)

    def quote_exit(self, jup, mint, qty, decimals):
        return sell_quote(jup or self.jup, mint, qty, decimals)

    def simulate_swap(self, in_mint, out_mint, amount_raw, slippage_bps=500):
        """Simulation-only verification: fetches a real Jupiter quote (and Swap V2 /order quote)
        without signing or sending ANY transaction on-chain."""
        t0 = now()
        v1_q = self.jup.quote(in_mint, out_mint, amount_raw, slippage_bps=slippage_bps)
        v2_order = None
        v2_err = None
        try:
            url = (f"{JUPITER_DOCS_VERIFIED['swap_v2_order_url']}"
                   f"?inputMint={in_mint}&outputMint={out_mint}&amount={int(amount_raw)}")
            headers = {}
            api_key = (os.environ.get("JUPITER_API_KEY") or "").strip()
            if api_key:
                headers["x-api-key"] = api_key
            st, body = http_json(url, headers=headers or None, timeout=10)
            if isinstance(body, dict) and "outAmount" in body:
                v2_order = {
                    "status": st,
                    "router": body.get("router"),
                    "inAmount": body.get("inAmount"),
                    "outAmount": body.get("outAmount"),
                    "feeBps": body.get("feeBps"),
                    "has_tx": body.get("transaction") is not None,
                }
            else:
                v2_err = str(body)[:160]
        except (HttpError, Timeout, OSError) as e:
            v2_err = str(e)[:160]

        rpc_sim = None
        if self.rpc is not None:
            # Verify RPC connectivity with getLatestBlockhash (read-only, zero on-chain send)
            try:
                bh = self.rpc.call("getLatestBlockhash", [{"commitment": "processed"}])
                rpc_sim = {"ok": True, "slot": (bh.get("context") or {}).get("slot")}
            except Exception as e:
                rpc_sim = {"ok": False, "error": str(e)[:120]}

        return {
            "simulated_only": True,
            "sent_on_chain": False,
            "elapsed_ms": round((now() - t0) * 1000, 1),
            "v1_quote": {
                "in_amount": v1_q["in_amount"],
                "out_amount": v1_q["out_amount"],
                "price_impact_pct": round(v1_q["price_impact_pct"], 4),
                "route": v1_q["route"],
                "context_slot": v1_q["context_slot"],
            },
            "v2_order_quote": v2_order,
            "v2_order_error": v2_err,
            "rpc_readiness": rpc_sim,
        }


def get_executor(c, jup=None, rpc=None):
    mode = live_gate.get_mode(c)
    if mode == "LIVE":
        return JupiterLiveExecutor(jup=jup, rpc=rpc)
    return PaperExecutor()


def compute_dual_cost_trade(entry_cost_usd, ticket_usd, exit_proceeds_usd, entry_fills, exit_fills):
    """Compare Copyfomo (2% per side + gas) vs Jupiter direct (0.10% Swap V2 Meta-Aggregator + gas)
    on the same paper trade, keeping the exact same adverse slippage and Solana gas."""
    cf_entry_fee = sum(float(f["venue_fee_usd"] or 0) for f in entry_fills)
    cf_exit_fee = sum(float(f["venue_fee_usd"] or 0) for f in exit_fills)
    cf_gas = sum(float(f["network_fee_usd"] or 0) for f in entry_fills) + sum(float(f["network_fee_usd"] or 0) for f in exit_fills)
    cf_adverse = sum(float(f["adverse_usd"] or 0) for f in entry_fills) + sum(float(f["adverse_usd"] or 0) for f in exit_fills)
    cf_pnl = float(exit_proceeds_usd or 0) - float(entry_cost_usd or 0)

    # Jupiter direct model: 0.10% (10 bps) per side instead of 2.0% per side, same gas & adverse slippage
    jup_fee_rate = JUPITER_DOCS_VERIFIED["paper_comparison_fee_pct_per_side"] / 100.0
    jup_entry_fee = float(ticket_usd or 0) * jup_fee_rate
    # Under Jupiter direct, more USDC enters the swap: (1 - 0.001) / (1 - 0.02) = 1.019388x tokens
    cf_fee_rate = config.RULES["costs"]["copyfomo_fee_pct_per_side"] / 100.0
    qty_scale = (1.0 - jup_fee_rate) / (1.0 - cf_fee_rate) if cf_fee_rate < 1.0 else 1.0
    exit_gross_cf = sum(float(f["gross_usd"] or 0) for f in exit_fills)
    jup_exit_gross = exit_gross_cf * qty_scale
    jup_exit_fee = jup_exit_gross * jup_fee_rate
    exit_gas = sum(float(f["network_fee_usd"] or 0) for f in exit_fills)
    jup_exit_net = jup_exit_gross - jup_exit_fee - exit_gas
    jup_pnl = jup_exit_net - float(entry_cost_usd or 0)

    return {
        "copyfomo": {
            "fee_pct_per_side": config.RULES["costs"]["copyfomo_fee_pct_per_side"],
            "venue_fees_usd": round(cf_entry_fee + cf_exit_fee, 4),
            "gas_usd": round(cf_gas, 4),
            "adverse_usd": round(cf_adverse, 4),
            "proceeds_usd": round(float(exit_proceeds_usd or 0), 4),
            "pnl_usd": round(cf_pnl, 4),
            "pnl_pct": round((cf_pnl / entry_cost_usd * 100) if entry_cost_usd else 0.0, 2),
        },
        "jupiter_direct": {
            "fee_pct_per_side": JUPITER_DOCS_VERIFIED["paper_comparison_fee_pct_per_side"],
            "note": "Swap V2 Meta-Aggregator 10 bps/side (0 bps on Router /build)",
            "venue_fees_usd": round(jup_entry_fee + jup_exit_fee, 4),
            "gas_usd": round(cf_gas, 4),
            "adverse_usd": round(cf_adverse * qty_scale, 4),
            "proceeds_usd": round(jup_exit_net, 4),
            "pnl_usd": round(jup_pnl, 4),
            "pnl_pct": round((jup_pnl / entry_cost_usd * 100) if entry_cost_usd else 0.0, 2),
        },
        "fee_savings_usd": round(jup_pnl - cf_pnl, 4),
    }
