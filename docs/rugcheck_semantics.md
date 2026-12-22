# Rugcheck v1 field semantics (verified against captured fixtures in fixtures/)

| Rule | Field used | Semantics / correction |
|---|---|---|
| mint revoked | report.token.mintAuthority | pubkey string = active, null = revoked. Missing key -> FAIL (missing) |
| freeze revoked | report.token.freezeAuthority | same |
| LP locked >= 90% | **/report/summary lpLockedPct** | the full report has no top-level lpLockedPct; markets[].lp.lpLockedPct is kept as a cross-check. Missing summary -> FAIL |
| top10 <= 30%, single <= 15% | report.topHolders[].pct | percent units (9.48 = 9.48%), max 20 rows; AMM/LOCKER accounts (knownAccounts type) excluded; empty list -> FAIL |
| liquidity >= $10k | report.totalMarketLiquidity | USD |
| token program | report.tokenProgram | SPL or Token-2022 only; contradiction with summary -> FAIL |
| Token-2022 extensions | report.token_extensions | for T22 all keys are present; a key is ACTIVE only when its value is non-null. Only metadata/group extensions are allowed |
| rugged / danger / insiders | rugged, risks[].level=="danger", insiderNetworks, graphInsidersDetected | any -> FAIL |
| freshness | our fetch time | detectedAt is the first-detection time, not report freshness; max age 120 s |
| unknown mint | HTTP 400 "invalid token mint" / summary 400 | -> FAIL (missing) |

Principle: missing or contradictory facts fail. They never pass.
