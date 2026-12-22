"""Save a real timestamped Jupiter BUY ($50 ticket) + reverse SELL quote via desk/jupiter.py and a
full accounting reconciliation. Read-only: quotes only, nothing is signed or sent."""
import json, os, sys, time, sqlite3
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from desk import config, entries
from desk.jupiter import JupiterClient, buy_quote, sell_quote, QUOTE, PRICE
from desk.util import iso

R = config.RULES; C = R["costs"]; E = R["execution"]
jup = JupiterClient()
targets = [("BONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", 5)]
db = sqlite3.connect(config.DB_PATH); db.row_factory = sqlite3.Row
p = db.execute("SELECT mint,symbol,decimals_hint FROM positions WHERE id=1").fetchone()
if p: targets.append((p["symbol"] or "pos1", p["mint"], p["decimals_hint"]))
sol = jup.sol_usd(); out = {"generated_at": time.time(), "generated_at_cet": iso(time.time()), "mode": "PAPER - quotes only",
                            "endpoints": {"quote": QUOTE, "price": PRICE}, "sol_usd": sol, "rules_version": config.RULES_VERSION, "quotes": []}
start_cash = R["paper_starting_cash_usd"]
for sym, mint, dec in targets:
    swap_usd = R["ticket_usd"] * (1 - C["copyfomo_fee_pct_per_side"] / 100)
    try:
        b = buy_quote(jup, mint, swap_usd, dec); s = sell_quote(jup, mint, b["qty"], dec)
    except Exception as e:
        out["quotes"].append({"symbol": sym, "mint": mint, "error": str(e)}); continue
    nf = C["network_fee_lamports"] / 1e9 * sol
    em = entries.entry_fill_math(R["ticket_usd"], C["copyfomo_fee_pct_per_side"], E["adverse_execution_bps"], b["qty"], nf)
    # exit the filled qty at the reverse quote scaled to filled qty (same route snapshot)
    xm = entries.exit_fill_math(em["filled_qty"], s["usd_out"] * em["filled_qty"] / b["qty"], C["copyfomo_fee_pct_per_side"], E["adverse_execution_bps"], nf)
    out["quotes"].append({
        "symbol": sym, "mint": mint, "decimals": dec,
        "buy": {"quoted_at_cet": iso(b["quoted_at"]), "in": "USDC (6 dp)", "in_amount_raw": b["in_amount"], "in_usd": b["in_amount"] / 1e6,
                "out_amount_raw": b["out_amount"], "out_tokens": b["qty"], "price_impact_pct": b["price_impact_pct"], "route": b["route"],
                "context_slot": b["context_slot"], "quoted_price_usd": b["price_usd"]},
        "sell_reverse": {"quoted_at_cet": iso(s["quoted_at"]), "in_amount_raw": s["in_amount"], "in_tokens": s["in_amount"] / 10 ** dec,
                         "out_amount_raw": s["out_amount"], "out_usdc": s["usd_out"], "price_impact_pct": s["price_impact_pct"], "route": s["route"],
                         "context_slot": s["context_slot"], "round_trip_loss_pct_on_swap_input": (1 - s["usd_out"] / swap_usd) * 100},
        "reconciliation": {
            "starting_cash": start_cash, "ticket": em["ticket_usd"], "venue_fee_1pct_PROVISIONAL": em["venue_fee_usd"],
            "gross_swap_input": em["swap_input_usd"], "quoted_tokens": em["quoted_qty"], "adverse_50bps_embedded_usd": em["adverse_embedded_usd"],
            "filled_tokens": em["filled_qty"], "effective_swap_fill_price": em["swap_fill_price_usd"], "ticket_over_qty_price": em["ticket_over_qty_usd"],
            "network_fee_usd": nf, "fee_inclusive_basis_per_token": em["basis_price_usd"], "cash_debit": em["cash_debit_usd"],
            "cash_after_entry": start_cash - em["cash_debit_usd"],
            "check_adverse_not_double_charged": abs((start_cash - em["cash_debit_usd"]) - (start_cash - R["ticket_usd"] - nf)) < 1e-12,
            "exit_now": xm, "ending_cash_after_round_trip": start_cash - em["cash_debit_usd"] + xm["cash_credit_usd"],
            "round_trip_pnl": xm["cash_credit_usd"] - em["cash_debit_usd"]}})
# fixture explanation (kept separate from forward records)
fx = entries.entry_fill_math(50, 1.0, 50, 49252.5, 0.00962)
out["fixture_explanation"] = {"source": "unit-test FakeJup price 0.001, impact 0.5% - FIXTURE, not a forward record",
    "quoted_tokens": fx["quoted_qty"], "filled_tokens_49006": fx["filled_qty"], "swap_input_49_50": fx["swap_input_usd"],
    "price_0_00102_is_ticket_over_filled_qty": fx["ticket_over_qty_usd"], "effective_swap_price": fx["swap_fill_price_usd"],
    "why": "49.50 = $50 ticket minus 1% venue fee (Jupiter input); 49,006 = quoted 49,252.5 tokens minus the 50 bps adverse haircut; "
           "0.00102 = $50 / 49,006 (includes venue fee and adverse, excludes network fee). The effective swap fill price is 49.5/49,006 = 0.0010101."}
# legacy live fill
f = db.execute("SELECT * FROM fills WHERE order_id=(SELECT entry_order_id FROM positions WHERE id=1)").fetchone()
if f:
    led = db.execute("SELECT SUM(delta) FROM cash_ledger WHERE strategy='baseline'").fetchone()[0]
    out["live_position_1_fill"] = {k: f[k] for k in f.keys()} | {
        "baseline_cash_ledger_sum": led, "cash_debit_equals_ticket_plus_network": abs(-f["net_usd"] - 50 - f["network_fee_usd"]) < 1e-9,
        "note": "price_usd here is LEGACY ticket/qty (fee-inclusive); swap_price_usd = gross/qty was back-filled by migration; row not overwritten"}
ts = time.strftime("%Y%m%d_%H%M%S")
path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evidence", f"jupiter_quotes_{ts}.json")
json.dump(out, open(path, "w"), indent=1, default=str); print(path)
print(json.dumps(out, indent=1, default=str)[:6000])
