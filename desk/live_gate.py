"""Strict LIVE mode switch & 6-condition unlock gate.
Modes: PAPER, LIVE_LOCKED, LIVE, PAUSED.
Invariant: a restart NEVER boots in LIVE; open live positions always have exits managed."""
import json, os, socket
from . import config, db
from .util import now

VALID_MODES = ("PAPER", "LIVE_LOCKED", "LIVE", "PAUSED")
LIVE_UNLOCK_CONFIRM_TEXT = "LIVE"
SELL_ALL_CONFIRM_TEXT = "SELL_ALL"


def get_mode(c):
    m = db.get_control(c, "desk_mode", "PAPER")
    return m if m in VALID_MODES else "PAPER"


def enforce_safe_boot_mode(c, actor="daemon_startup"):
    """Startup safety invariant: a restart MUST NEVER come up in LIVE."""
    cur = get_mode(c)
    if cur == "LIVE":
        db.set_control(c, "desk_mode", "LIVE_LOCKED", actor)
        db.fault(c, "live_gate", "Startup detected persisted LIVE mode; downgraded to LIVE_LOCKED (open live exits remain managed)", "WARN")
        return "LIVE_LOCKED"
    if cur not in VALID_MODES:
        db.set_control(c, "desk_mode", "PAPER", actor)
        return "PAPER"
    return cur


def _is_user_server(hostname=None, env=None):
    env = os.environ if env is None else env
    host = hostname if hostname is not None else socket.gethostname()
    expected = (env.get("CFD_LIVE_SERVER_HOST") or "cbrmggr").strip()
    allow_flag = (env.get("CFD_ALLOW_LIVE_HOST") or "").strip() == "1"
    # Never true on this Grok Bot sandbox box unless explicitly on user's server host with flag
    ok = bool(allow_flag and expected and host == expected)
    detail = f"host={host} expected={expected} allow_flag={int(allow_flag)}"
    return ok, detail


def _check_trial_21d(c):
    approved = db.get_control(c, "live_trial_21d_approved", "0") == "1"
    try:
        days = float(db.get_control(c, "live_trial_days_verified", "0") or 0)
    except (TypeError, ValueError):
        days = 0.0
    ok = bool(approved and days >= 21.0)
    return ok, f"approved={int(approved)} verified_days={days:.1f}/21.0"


def _check_limits_configured(c):
    vals = {}
    for k in ("live_ticket_usd", "live_max_capital_usd", "live_daily_loss_limit_usd"):
        raw = db.get_control(c, k)
        try:
            vals[k] = float(raw) if raw is not None and str(raw).strip() != "" else None
        except (TypeError, ValueError):
            vals[k] = None
    t = vals["live_ticket_usd"]
    mc = vals["live_max_capital_usd"]
    dl = vals["live_daily_loss_limit_usd"]
    ok = (
        t is not None and mc is not None and dl is not None
        and t > 0 and mc > 0 and dl > 0
        and t <= mc and dl <= mc
    )
    return ok, f"ticket={t} max_capital={mc} daily_loss_limit={dl}", vals


def _check_health(c, env=None, health_override=None):
    if health_override is not None:
        return bool(health_override), "override=" + str(bool(health_override))
    env = os.environ if env is None else env
    issues = []
    ds = db.db_size_summary()
    if ds.get("alert_over_1gb"):
        issues.append(f"db_size={ds['total_mb']}MB>=1024MB")
    bad = c.execute("SELECT component, status FROM health WHERE status IN ('ERROR','ALERT_OVER_1GB')").fetchall()
    for r in bad:
        issues.append(f"{r['component']}={r['status']}")
    # Wallet public key or keypair path must be configured on server (never log private key)
    has_wallet = bool((env.get("SOLANA_WALLET_PUBKEY") or "").strip() or (env.get("SOLANA_WALLET_KEYPAIR_PATH") or "").strip())
    if not has_wallet:
        issues.append("live_wallet_not_configured")
    ok = len(issues) == 0
    return ok, "OK" if ok else "; ".join(issues)


def evaluate_live_gate(c, typed_text="", hostname=None, env=None, health_override=None, via_gate=True):
    """Evaluate all 6 mandatory conditions for unlocking LIVE mode.
    Every single condition MUST be True; if ANY single condition fails, LIVE stays locked."""
    c1_ok, c1_det = _is_user_server(hostname=hostname, env=env)
    c2_ok, c2_det = _check_trial_21d(c)
    c3_ok, c3_det, lim_vals = _check_limits_configured(c)
    c4_ok, c4_det = _check_health(c, env=env, health_override=health_override)
    c5_ok = (typed_text == LIVE_UNLOCK_CONFIRM_TEXT)
    c5_det = "matched 'LIVE'" if c5_ok else "missing exact 'LIVE' confirmation"
    c6_ok = bool(via_gate)
    c6_det = "gate_invoked" if c6_ok else "bypass_blocked"

    conditions = {
        "on_user_server": {"ok": c1_ok, "detail": c1_det},
        "trial_21d_approved": {"ok": c2_ok, "detail": c2_det},
        "limits_configured": {"ok": c3_ok, "detail": c3_det, "values": lim_vals},
        "health_ok": {"ok": c4_ok, "detail": c4_det},
        "typed_confirmation": {"ok": c5_ok, "detail": c5_det},
        "via_gate_only": {"ok": c6_ok, "detail": c6_det},
    }
    failed = [k for k, v in conditions.items() if not v["ok"]]
    return {
        "allowed": len(failed) == 0,
        "failed": failed,
        "conditions": conditions,
        "current_mode": get_mode(c),
    }


def unlock_live(c, typed_text="", actor="user", hostname=None, env=None, health_override=None):
    """The ONLY function permitted to set desk_mode='LIVE'."""
    res = evaluate_live_gate(c, typed_text=typed_text, hostname=hostname, env=env, health_override=health_override, via_gate=True)
    if not res["allowed"]:
        db.fault(c, "live_gate", f"LIVE unlock denied ({actor}): failed={','.join(res['failed'])}", "WARN")
        return False, res
    db.set_control(c, "desk_mode", "LIVE", actor)
    db.set_control(c, "entries_paused", "0", actor)
    db.set_control(c, "live_unlocked_at", str(now()), actor)
    res["current_mode"] = "LIVE"
    return True, res


def set_mode(c, target_mode, actor="dashboard"):
    """Transition to PAPER, LIVE_LOCKED, or PAUSED. Never permits direct transition to LIVE."""
    if target_mode not in VALID_MODES:
        raise ValueError(f"invalid mode: {target_mode}")
    if target_mode == "LIVE":
        return False, {"error": "LIVE can only be unlocked through unlock_live() with all 6 conditions satisfied",
                       "current_mode": get_mode(c)}
    prev = get_mode(c)
    db.set_control(c, "desk_mode", target_mode, actor)
    if target_mode == "PAUSED":
        db.set_control(c, "entries_paused", "1", actor)
    elif target_mode == "PAPER" and prev == "PAUSED":
        db.set_control(c, "entries_paused", "0", actor)
    if prev == "LIVE":
        db.fault(c, "live_gate", f"Left LIVE -> {target_mode} ({actor}): new entries stopped; open live exits still managed", "INFO")
    return True, {"previous_mode": prev, "current_mode": target_mode, "open_exits_managed": True}


def entries_allowed(c):
    """Return (allowed, reason). New entries are only allowed in PAPER or LIVE when not paused."""
    mode = get_mode(c)
    if mode in ("PAUSED", "LIVE_LOCKED"):
        return False, f"mode_blocks_entries(mode={mode})"
    if db.get_control(c, "entries_paused") == "1":
        return False, f"entries_paused(mode={mode})"
    return True, mode


def daily_loss_usd(c, ledger="live"):
    """Compute today's realized loss (positive number = loss in USD) on the specified ledger."""
    t = now()
    day_start = t - (t % 86400)
    # Closed positions today
    closed = c.execute("""
        SELECT COALESCE(SUM(realized_proceeds_usd - entry_cost_usd), 0) as pnl
        FROM positions
        WHERE COALESCE(ledger,'paper')=? AND state='CLOSED' AND COALESCE(archived,0)=0
          AND closed_at >= ?
    """, (ledger, day_start)).fetchone()["pnl"]
    # Open positions unrealized PnL (mark - entry_cost)
    open_pnl = c.execute("""
        SELECT COALESCE(SUM(CASE WHEN last_mark_usd IS NOT NULL THEN last_mark_usd - entry_cost_usd ELSE 0 END), 0) as upnl
        FROM positions
        WHERE COALESCE(ledger,'paper')=? AND state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0
    """, (ledger,)).fetchone()["upnl"]
    total_pnl = float(closed or 0) + float(open_pnl or 0)
    return max(0.0, -total_pnl), total_pnl


def check_daily_loss_limit(c, ledger="live"):
    """If in LIVE mode and daily loss >= live_daily_loss_limit_usd, automatically set PAUSED.
    Returns (triggered, loss_usd, limit_usd)."""
    if get_mode(c) != "LIVE":
        return False, 0.0, None
    raw = db.get_control(c, "live_daily_loss_limit_usd")
    try:
        limit_usd = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        limit_usd = None
    if not limit_usd or limit_usd <= 0:
        return False, 0.0, limit_usd
    loss, total_pnl = daily_loss_usd(c, ledger=ledger)
    if loss >= limit_usd:
        db.set_control(c, "desk_mode", "PAUSED", "daily_loss_limit")
        db.set_control(c, "entries_paused", "1", "daily_loss_limit")
        db.fault(c, "live_gate", f"Daily loss limit hit: loss=${loss:.2f} >= limit=${limit_usd:.2f} (pnl=${total_pnl:.2f}); mode set to PAUSED, exits still managed", "ERROR")
        return True, round(loss, 4), limit_usd
    return False, round(loss, 4), limit_usd


def emergency_stop_entries(c, actor="dashboard_button"):
    """Button 1: immediately stop all new entries (sets PAUSED). Open exits remain managed."""
    prev = get_mode(c)
    db.set_control(c, "desk_mode", "PAUSED", actor)
    db.set_control(c, "entries_paused", "1", actor)
    db.fault(c, "emergency", f"Stop new entries triggered by {actor} (prev_mode={prev})", "WARN")
    return {"ok": True, "previous_mode": prev, "mode": "PAUSED", "entries_paused": True, "open_exits_managed": True}
