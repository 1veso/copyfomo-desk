"""Rugcheck v1 client + normalisation. Field semantics verified against captured
fixtures (fixtures/fx_*.json, see docs/rugcheck_semantics.md):
 * full report has NO top-level lpLockedPct -> use /report/summary lpLockedPct (aggregate)
   and markets[].lp.lpLockedPct as cross-check.
 * report.token.mintAuthority / freezeAuthority: pubkey string or null (revoked).
 * topHolders[].pct is PERCENT units (9.48 == 9.48%), sorted desc, max 20 rows; liquidity pools,
   bonding curves, lockers, and burn addresses are excluded using knownAccounts, report.markets[],
   and known Solana burn addresses. Exchange (CEX) and unknown wallets still count.
 * token_extensions null for SPL; for Token-2022 a dict with ALL extension keys, value null = inactive.
 * detectedAt = first detection time, NOT report freshness -> freshness is our fetch time.
 * unknown mint -> HTTP 400 {"error":"invalid token mint"}; summary 400 "unable to generate report".
Missing or contradictory facts are failures, never passes."""
from . import config
from .util import http_json, HttpError, Timeout, now

BASE = "https://api.rugcheck.xyz/v1"

EXCLUDED_KNOWN_TYPES = {"AMM", "LOCKER", "BONDING_CURVE", "LP", "POOL", "BURN", "LAUNCHPAD"}
KEEP_KNOWN_TYPES = {"EXCHANGE", "CEX", "CREATOR", "DEV", "INSIDER"}
EXCLUDED_NAME_SUBSTRS = (
    "bonding curve", "liquidity pool", "amm", "locker", "token lock",
    "burn", "incinerator", "pump fun", "pump.fun", "launchlab",
    "raydium", "orca", "meteora", "streamflow", "unicrypt", "pinklock",
)
EXCHANGE_NAME_SUBSTRS = (
    "binance", "coinbase", "okx", "bybit", "kraken", "gate.io", "mexc",
    "kucoin", "bitget", "htx", "huobi", "upbit", "robinhood", "crypto.com",
)
BURN_ADDRESSES = {
    "11111111111111111111111111111111",
    "1nc1nerator11111111111111111111111111111111",
    "dead111111111111111111111111111111111111111",
}


def _collect_market_accounts(rep):
    """Collect pool/LP/vault/bonding-curve account addresses from report.markets[]."""
    accts = set()
    for m in (rep.get("markets") or []):
        if not isinstance(m, dict):
            continue
        for k in ("pubkey", "liquidityA", "liquidityB"):
            v = m.get(k)
            if isinstance(v, str) and v:
                accts.add(v)
        lp = m.get("lp") or {}
        if isinstance(lp, dict):
            for k in ("base", "quote", "lpMint"):
                v = lp.get(k)
                if isinstance(v, str) and v:
                    accts.add(v)
    return accts


def _is_burn_address(addr):
    if not isinstance(addr, str) or not addr:
        return False
    if addr in BURN_ADDRESSES:
        return True
    lo = addr.lower()
    return lo.startswith("1nc1nerator") or lo.startswith("dead11111")


def classify_holder_exclusion(h, known, market_accounts):
    """Return exclusion reason string if holder should be excluded from top-10, else None.
    Excludes liquidity pools, bonding curves, lockers, and burn addresses.
    Exchange wallets and unknown wallets MUST still count (return None)."""
    own = h.get("owner") or ""
    addr = h.get("address") or ""

    # 1. Known Solana burn addresses
    if _is_burn_address(own) or _is_burn_address(addr):
        return "BURN_ADDRESS"

    # 2. Check RugCheck knownAccounts (owner and token account address)
    for role, key in (("owner", own), ("address", addr)):
        ka = known.get(key)
        if not isinstance(ka, dict):
            continue
        ktype = str(ka.get("type") or "").upper()
        kname = str(ka.get("name") or "")
        kname_lo = kname.lower()
        # Explicitly keep exchanges / CEX / creator wallets
        if ktype in KEEP_KNOWN_TYPES or any(ex in kname_lo for ex in EXCHANGE_NAME_SUBSTRS):
            return None
        if ktype in EXCLUDED_KNOWN_TYPES:
            return f"knownAccount:{ktype}({kname})" if kname else f"knownAccount:{ktype}"
        if any(sub in kname_lo for sub in EXCLUDED_NAME_SUBSTRS):
            return f"knownAccount_name:{kname}"

    # 3. Token's market accounts (LP vaults, pool PDAs, bonding curves from report.markets[])
    if own in market_accounts or addr in market_accounts:
        return "MARKET_ACCOUNT"

    return None


class RugcheckClient:
    def fetch(self, mint):
        t = now(); out = {"fetched_at": t, "mint": mint}
        for k, path in (("report", f"/tokens/{mint}/report"), ("summary", f"/tokens/{mint}/report/summary")):
            try:
                st, body = http_json(BASE + path, timeout=20); out[k] = body; out[k + "_status"] = st
            except HttpError as e:
                out[k] = None; out[k + "_status"] = e.status; out[k + "_error"] = str(e.body)[:300]
            except (Timeout, OSError) as e:
                out[k] = None; out[k + "_status"] = None; out[k + "_error"] = "timeout/net: " + str(e)[:200]
        return out


def normalize(raw):
    """Return (facts, missing). facts only contain fields we could verify."""
    rep, summ = raw.get("report"), raw.get("summary")
    missing = []
    if not isinstance(rep, dict): missing.append("report")
    if not isinstance(summ, dict): missing.append("summary")
    f = {"fetched_at": raw.get("fetched_at"), "mint": raw.get("mint")}
    if isinstance(rep, dict):
        tok = rep.get("token")
        if not isinstance(tok, dict) or "mintAuthority" not in tok or "freezeAuthority" not in tok:
            missing.append("token.authorities")
        else:
            f["mint_authority"] = tok["mintAuthority"]; f["freeze_authority"] = tok["freezeAuthority"]
            f["supply"] = tok.get("supply"); f["decimals"] = tok.get("decimals")
        f["token_program"] = rep.get("tokenProgram")
        if not f["token_program"]: missing.append("tokenProgram")
        ext = rep.get("token_extensions", "MISSING")
        if ext == "MISSING": missing.append("token_extensions")
        else:  # keys are always present for Token-2022; an extension is ACTIVE only when its value is non-null
            f["extensions"] = sorted(k for k, v in (ext or {}).items() if v not in (None, False, {}, [])) if isinstance(ext, dict) else []
        tf = rep.get("transferFee") or {}
        f["transfer_fee_pct"] = tf.get("pct", 0) or 0
        known = rep.get("knownAccounts") or {}
        market_accounts = _collect_market_accounts(rep)
        th = rep.get("topHolders")
        if not isinstance(th, list): missing.append("topHolders")
        else:
            hs = []
            excluded = []
            for h in th:
                ex_reason = classify_holder_exclusion(h, known, market_accounts)
                if ex_reason:
                    excluded.append({
                        "owner": h.get("owner"), "address": h.get("address"),
                        "pct": round(float(h.get("pct") or 0), 4), "reason": ex_reason,
                    })
                else:
                    hs.append(h)
            pcts = [float(h["pct"]) for h in hs if isinstance(h.get("pct"), (int, float))]
            if len(pcts) != len(hs): missing.append("topHolders.pct")
            if not th: missing.append("topHolders.empty")
            f["top10_pct"] = round(sum(sorted(pcts, reverse=True)[:10]), 4)
            f["max_holder_pct"] = round(max(pcts), 4) if pcts else 0.0
            f["holders_excluded_amm_locker"] = len(excluded)
            f["holders_excluded"] = excluded
            f["insider_holders"] = sum(1 for h in th if h.get("insider"))
        liq = rep.get("totalMarketLiquidity")
        if not isinstance(liq, (int, float)): missing.append("totalMarketLiquidity")
        else: f["liquidity_usd"] = float(liq)
        f["rugged"] = bool(rep.get("rugged"))
        f["insider_networks"] = len(rep.get("insiderNetworks") or [])
        f["graph_insiders"] = bool(rep.get("graphInsidersDetected"))
        f["risks"] = [{"name": r.get("name"), "level": r.get("level"), "score": r.get("score")} for r in (rep.get("risks") or [])]
        f["score_normalised"] = rep.get("score_normalised")
        if not isinstance(f["score_normalised"], (int, float)): missing.append("score_normalised")
        f["symbol"] = (rep.get("tokenMeta") or {}).get("symbol")
        f["market_lp_locked_pct"] = [round(float((m.get("lp") or {}).get("lpLockedPct") or 0), 3) for m in (rep.get("markets") or [])]
        f["launchpad"] = (rep.get("launchpad") or {}).get("name") if isinstance(rep.get("launchpad"), dict) else rep.get("launchpad")
    if isinstance(summ, dict):
        lp = summ.get("lpLockedPct")
        if not isinstance(lp, (int, float)): missing.append("summary.lpLockedPct")
        else: f["lp_locked_pct"] = float(lp)
        if f.get("token_program") and summ.get("tokenProgram") and summ["tokenProgram"] != f["token_program"]:
            missing.append("contradiction:tokenProgram")
    return f, missing


def check(facts, missing, R=None):
    """Deterministic token rules with real measured values in every rejection reason. Returns (ok, reasons)."""
    T = (R or config.RULES)["token"]; reasons = []
    if missing: return False, ["missing:" + ",".join(missing)]
    age = now() - (facts.get("fetched_at") or 0)
    if age > T["rugcheck_max_age_s"]:
        reasons.append(f"rugcheck_stale(age={age:.0f}s>{T['rugcheck_max_age_s']}s)")
    if T["require_mint_revoked"] and facts.get("mint_authority"):
        reasons.append(f"mint_authority_enabled({str(facts['mint_authority'])[:8]})")
    if T["require_freeze_revoked"] and facts.get("freeze_authority"):
        reasons.append(f"freeze_authority_enabled({str(facts['freeze_authority'])[:8]})")
    if facts.get("token_program") not in T["allowed_token_programs"]:
        reasons.append(f"token_program_unknown({facts.get('token_program')})")
    bad_ext = [e for e in facts.get("extensions", []) if e not in T["allowed_t22_extensions"]]
    if bad_ext:
        reasons.append("t22_extensions:" + ",".join(bad_ext))
    tf_pct = facts.get("transfer_fee_pct", 0)
    if tf_pct > 0:
        reasons.append(f"transfer_fee={tf_pct:.2f}%>0")
    score = facts.get("score_normalised", 1e9)
    if score > T["max_risk_score"]:
        reasons.append(f"risk_score={score:.1f}>{T['max_risk_score']}")
    lp = facts.get("lp_locked_pct", 0)
    if lp < T["min_lp_locked_pct"]:
        reasons.append(f"lp_locked={lp:.2f}%<{T['min_lp_locked_pct']}%")
    top10 = facts.get("top10_pct", 100)
    if top10 > T["max_top10_pct"]:
        reasons.append(f"top10={top10:.2f}%>{T['max_top10_pct']}%")
    max_h = facts.get("max_holder_pct", 100)
    if max_h > T["max_single_holder_pct"]:
        reasons.append(f"holder={max_h:.2f}%>{T['max_single_holder_pct']}%")
    liq = facts.get("liquidity_usd", 0)
    if liq < T["min_liquidity_usd"]:
        reasons.append(f"liquidity_low(usd={liq:.0f}<{T['min_liquidity_usd']})")
    if T["reject_rugged"] and facts.get("rugged"):
        reasons.append("rugged=true")
    danger = [r.get("name") for r in facts.get("risks", []) if r.get("level") == "danger"]
    if T["reject_danger_risks"] and danger:
        reasons.append(f"danger_risk({','.join(str(x) for x in danger[:3])})")
    if T["reject_insider_networks"] and (facts.get("insider_networks") or facts.get("graph_insiders")):
        reasons.append(f"insider_network(nets={facts.get('insider_networks',0)},graph={facts.get('graph_insiders',False)})")
    return (not reasons), reasons
