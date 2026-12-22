# Copyfomo Trading Desk (PAPER ONLY)

A paper copy-trading desk for Solana with two strategies, `baseline` (rules only) and `grok`
(rules + Grok token review). Each starts with $3,000. Real-money execution is not implemented (LIVE_EXECUTION_UNVERIFIED).

Run:   bash bin/start.sh | bin/stop.sh | bin/restart.sh   (supervisor restarts the daemon; touch data/STOP to halt)
Dashboard: http://127.0.0.1:8797/   (POST /api/pause, /api/resume pause ENTRIES only; exits keep running)
CLI:   python3 -m desk.cli status|pause|resume|refresh|trace EVENT_ID|export DIR
Tests: cd tests && python3 -m unittest test_desk
State: data/desk.db (SQLite WAL, source of truth); hourly backup to the bot store copyfomo-desk/desk.db
Docs:  docs/integration_assessment.md, docs/rugcheck_semantics.md; rules in desk/config.py (versioned hash)


## Correction pass / operating notes
Original qualification requires complete decoded 7d historical evidence and known <=50% profit concentration. LP lock is >=90%. Missing evidence blocks entries; watch-only collection and existing-position exits continue. The original measured trial remains blocked; old Kolscan-1d records are exploratory, not original trial results.
Read docs/config_diff.md, docs/kolscan_semantics.md and evidence/CORRECTION_REPORT.md. The local dashboard is the current operational view, not the old Page snapshot.
