"""Versioned rules. Every decision row stores RULES_VERSION. Changing any value
changes the hash and therefore starts a new evaluation window."""
import copy, hashlib, json, os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
LOG_DIR = os.path.join(ROOT, "logs")
EVIDENCE_DIR = os.path.join(DATA_DIR, "evidence")
DB_PATH = os.environ.get("CFD_DB", os.path.join(DATA_DIR, "desk.db"))
STORE_DIR = "/cursor/stores/store-96f047a1-62ee-4c78-a628-f44591dddb2d/copyfomo-desk"
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = int(os.environ.get("CFD_PORT", "8797"))

MODE = "PAPER"                     # hard-coded; no live execution path exists in code
LIVE_EXECUTION_STATUS = "LIVE_EXECUTION_UNVERIFIED"
STRATEGIES = ("baseline", "grok")  # MAIN lanes: rules-only vs rules + Grok token filter
TEST_STRATEGY = "test"             # isolated temporary TEST lane (never mixed into MAIN)
ALL_STRATEGIES = ("baseline", "grok", "test")

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
QUOTE_MINTS = {SOL_MINT: "SOL", USDC_MINT: "USDC", USDT_MINT: "USDT"}
SPL_TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

RULES = {
    "strategy_name": "copyfomo-paper",
    "chain": "solana",
    "paper_starting_cash_usd": 3000.0,
    "ticket_usd": 500.0,
    "max_positions": 5,
    "max_aggregate_entry_capital_usd": 2500.0,   # sum of tickets of open positions + active reservations
    "max_per_token_exposure_usd": 500.0,
    "max_pending_entry_orders": 2,
    "allow_additions": False,
    "cooldown": {"scope": "per_token", "seconds": 3600,
                 "note": "copyfomo default; with additions disabled it only matters after a close"},
    "no_rebuy_after_exit_seconds": 86400,       # copyfomo default 'no re-buy 24h'
    "same_token_multiple_leaders": "first_valid_event_wins; later events SKIP(already_held)",
    "min_leader_trade_usd": 20.0,
    "trader": {   # ORIGINAL article thresholds (0xNevsky TRADER block) — unchanged values
        "window_days": 7, "min_closed_trades": 20, "min_win_rate": 0.55,
        "max_top_coin_share": 0.5, "min_window_pnl_usd": 0.0,
        "max_tx_per_day": 250,          # ADDED rule (not in article): leader-SIGNED tx/day bot filter
        "evidence_source": "on-chain 7d history of the wallet (Helius RPC/Enhanced when HELIUS_API_KEY set, else public Solana RPC)",
        "kolscan_role": "candidate universe + context only. Kolscan wins/losses are per-TOKEN counts and profit can include "
                        "unrealized holdings (see docs/kolscan_semantics.md) -> never used as closed-trade evidence",
        "missing_evidence": "UNKNOWN -> BLOCKS qualification (watch-only); never a pass",
        "unmatched_sells_policy": "inspect full token-account history: buy found -> real win/loss; transfer/airdrop -> exclude from wins/PnL/count, display explicitly, block if >1% of total sell proceeds; origin unclear -> UNKNOWN (blocks)",
        "unmatched_sell_resolution": "token_account_history",
        "max_airdrop_transfer_sell_share": 0.01,
        "open_token_no_route_is_full_loss": True,
        "open_token_policy": "bought + Jupiter confirms no sell route -> full loss; never bought (airdrop) -> value 0, ignore; API error/timeout -> retry then UNKNOWN (blocks)",
        "top_coin_share_source": "on-chain 7d realized+marked P&L per token; UNKNOWN (no profitable token / incomplete history) BLOCKS",
        "require_verified_leader_swap": True,
        "tx_per_day_definition": "leader-SIGNED, non-failed transactions in the fully decoded 7d window / 7",
        "closed_definition": "token first bought inside the window and >=90% of bought qty sold inside the window",
        "require_complete_history": True,
    },
    "history": {"page_limit": 1000, "max_wallets": 24, "max_pages_per_wallet": 12,
                "decode_min_interval_s": 0.15,
                "order": "Kolscan Weekly/Monthly/Daily + copy.top fomo 7d/30d positive PnL (cheap pre-screen first)"},
    "selection": {"source": "kolscan_leaderboard_rsc+copytop_fomo", "candidate_timeframe_days": 7,
                  "candidate_timeframes": [7, 30, 1], "max_candidates": 50,
                  "max_leaders": 3, "refresh_hours": 24, "expiry_hours": 36,
                  "scout_interval_full_hours": 24, "scout_interval_open_slots_hours": 6,
                  "active_leader_recheck_hours": 24, "weekly_rank_review_days": 7,
                  "rank": "window_pnl_usd desc, then win_rate desc, then wallet asc"},
    "token": {   # article settings, with Rugcheck semantics corrected (see docs/rugcheck_semantics.md)
        "require_mint_revoked": True, "require_freeze_revoked": True,
        "min_lp_locked_pct": 90.0,     # ORIGINAL article value; from /report/summary lpLockedPct (best market)
        "max_risk_score": 50,          # ORIGINAL article value; Rugcheck report score_normalised (missing -> UNKNOWN -> reject)
        "max_top10_pct": 30.0,         # topHolders pct is percent units; AMM/locker accounts excluded
        "max_single_holder_pct": 15.0,
        "min_liquidity_usd": 10000.0,
        "reject_rugged": True, "reject_danger_risks": True,
        "reject_insider_networks": True,   # article max_insider_nets 0
        "allowed_token_programs": [SPL_TOKEN, TOKEN_2022],
        "allowed_t22_extensions": ["metadataPointer", "tokenMetadata", "groupPointer",
                                   "groupMemberPointer", "tokenGroup", "tokenGroupMember"],
        "rugcheck_max_age_s": 120,
    },
    "liquidity": {"max_buy_price_impact_pct": 3.0, "max_sell_price_impact_pct": 5.0,
                  "max_round_trip_loss_pct": 10.0},
    "execution": {"max_event_age_s": 90, "simulated_delay_s": 1.5, "max_quote_age_s": 5,
                  "max_quote_deterioration_pct": 5.0, "max_chase_vs_leader_pct": 25.0,
                  "slippage_bps": 500, "adverse_execution_bps": 50,
                  "unknown_order_timeout_s": 60},
    "costs": {"copyfomo_fee_pct_per_side": 2.0, "copyfomo_fee_status": "PROVISIONAL",
              "copyfomo_fee_note": "2% service fee per side + gas billed back, verified via defillama.com/protocol/copyfomo (api.llama.fi/summary/fees/copyfomo); labelled PROVISIONAL pending direct live-fill confirmation",
              "network_fee_lamports": 105000, "network_fee_status": "PROVISIONAL"},
    "exits": {"stop_loss_pct": -50.0, "tp_trigger_pct": 100.0, "tp_sell_fraction_of_original": 0.5,
              "after_tp_stop": "breakeven_on_entry_price", "max_hold_hours": 72,
              "mirror_full_if_leader_sold_fraction_ge": 0.9,
              "priority": ["STOP_LOSS", "MIRROR_FULL", "MAX_HOLD", "TAKE_PROFIT_HALF", "MIRROR_PARTIAL"],
              "tick_s": 20, "unsellable_after_hours": 24, "retry_backoff_s": [20, 60, 180, 600]},
    "grok": {"model": "grok-4", "model_status": "UNVERIFIED (team has no credits; /v1/models denied)",
             "temperature": 0, "timeout_s": 45, "min_confidence": 0.65,
             "role": "token APPROVE/REJECT on deterministic-pass candidates only; may not override hard rules",
             "trader_role": "annotate-only (does not change leader set, so baseline and grok share a universe)",
             "require_manual_approval": True,
             "monthly_budget_usd": 5.0, "hard_spending_cap_usd": 5.0,
             "price_in_per_mtok": 3.0, "price_out_per_mtok": 15.0,
             "price_status": "PROVISIONAL", "probe_interval_s": 900},
    "test_lane": {"enabled": True, "starting_cash_usd": 3000.0, "max_wallets": 3,
                  "stop_after_closed_trades": 3, "skip_leader_rules": True,
                  "keep_all_token_safety_checks": True,
                  "note": "Temporary isolated TEST lane; stops opening entries after 3 complete trades (buy to exit); never mixed into MAIN"},
    "helius": {"plan_assumed": "Free (1,000,000 credits/month; Helius exposes no plan/usage API — verify in dev.helius.xyz)",
               "monthly_credit_limit": 1000000,
               "daily_credit_limit": 25000,
               "warn_pct": 75,
               "scout_throttle_pct": 85,
               "weights": {"getSignaturesForAddress": 1, "getTransaction": 1, "getTokenAccountsByOwner": 1,
                           "enhanced_transactions": 100, "parsed_events": 10, "default": 1},
               "ws_credits_per_0_1mb": 2.0,
               "ws_pricing_source": "https://www.helius.dev/docs/billing/credits (LaserStream WSS standard Solana methods: 2 credits per 0.1 MB uncompressed streamed data, all plans)",
               "monitoring": {"ws_enabled": True, "ws_backup_poll_s": 60, "ws_ping_interval_s": 45,
                              "fallback_poll_gt3_s": 20, "fallback_poll_le3_s": 10}},
    "db": {"wal_autocheckpoint": 1000, "journal_size_limit_bytes": 67108864,
           "alert_size_bytes": 1073741824, "checkpoint_interval_s": 600},
    "evaluation": {"forward_requires": ["watcher", "selection", "rugcheck", "jupiter", "exits"],
                   "forward_requires_grok": ["grok"],
                   "forward_requires_selection_classification": "ORIGINAL",
                   "forward_requires_qualified_leaders": 1,
                   "zero_trades_policy": "zero trades is NOT a failure and never changes rules; rules change only by code edit (new RULES_VERSION)",
                   "review_after_functional_days": 7},
}

def rules_hash(r=None):
    return hashlib.sha256(json.dumps(r or RULES, sort_keys=True).encode()).hexdigest()[:12]

RULES_VERSION = "v4-" + rules_hash()
EXPLORATORY_RULES_VERSIONS = {"v1-27309febef37", "v1-b010638eabce"}   # first build (Kolscan 1d, LP>=80)

def rules():
    return copy.deepcopy(RULES)
