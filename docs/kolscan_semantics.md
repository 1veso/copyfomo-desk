# Kolscan longer windows and semantics

Verified public retrieval: GET https://kolscan.io/leaderboard includes Next.js RSC flight payload with **150 rows: 50 each timeframe 1, 7, 30**. The ordinary SSR visible table defaults to Daily; changing a query parameter without parsing the embedded payload previously returned the same visible daily rows. That was a parsing error, NOT evidence that weekly/monthly were unavailable.

Saved evidence: evidence/kolscan-leaderboard.html, kolscan-timeframes.json, kolscan-leaderboard-client.js. Public client filters `e.timeframe===S`; tabs label 1 Daily, 7 Weekly, 30 Monthly. Fields include wallet, name, wins, losses, profit; ranking is profit descending. These are genuinely different time windows.

Public account client (evidence/kolscan-account-client.js) computes wins/losses over grouped token P&L rows (`t.total_profit>0`), not one win per closed execution. Account summaries contain separate realized_profit and unrealized_profit and use precomputed timeframe summaries when present. The leaderboard client only displays server `profit`, `wins`, `losses`; server accounting methodology, fee inclusion, inventory boundary treatment and whether leaderboard profit equals realized-only are NOT documented/verified. Therefore none of these fields is accepted as closed-trade or original-strategy qualification evidence. Weekly is used only to order candidate research.

The saved research/kolscan_api/account_zeropnl_7.json contains Forbidden, not usable evidence. No internal API substitute or browser session was used.
