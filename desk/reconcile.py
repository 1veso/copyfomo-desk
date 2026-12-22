"""Order reconciler. Paper fills are written atomically with position + ledger, so an
order without a fill row did not fill. SUBMITTED older than timeout -> UNKNOWN;
UNKNOWN -> FILLED if a fill exists else FAILED(reconciled_no_fill) and reservation released.
At startup every SUBMITTED order is an orphan of the previous process."""
from . import config, db
from .util import now

def run(c, startup=False):
    T = config.RULES["execution"]["unknown_order_timeout_s"]; t = now(); n = 0
    with db.tx(c):
        if startup:
            n += c.execute("UPDATE orders SET state='UNKNOWN', error=COALESCE(error,'')||'restart_orphan' WHERE state='SUBMITTED'").rowcount
        else:
            n += c.execute("UPDATE orders SET state='UNKNOWN', error=COALESCE(error,'')||'submitted_timeout' WHERE state='SUBMITTED' AND created_at<?", (t - T,)).rowcount
        for o in c.execute("SELECT * FROM orders WHERE state='UNKNOWN'").fetchall():
            if startup is False and o["resolved_at"] and t - o["resolved_at"] < 5: continue
            f = c.execute("SELECT 1 FROM fills WHERE order_id=?", (o["id"],)).fetchone()
            if f:
                c.execute("UPDATE orders SET state='FILLED', resolved_at=? WHERE id=?", (t, o["id"]))
            else:
                c.execute("UPDATE orders SET state='FAILED', error=COALESCE(error,'')||';reconciled_no_fill', resolved_at=? WHERE id=?", (t, o["id"]))
                if o["reservation_id"]:
                    c.execute("UPDATE reservations SET state='RELEASED', closed_at=?, reason='reconciled_no_fill' WHERE id=? AND state='ACTIVE'", (t, o["reservation_id"]))
            n += 1
        # reservations without any live order (crash between reservation and order insert is impossible: same txn) — safety net
        n += c.execute("""UPDATE reservations SET state='RELEASED', closed_at=?, reason='orphan_reservation'
            WHERE state='ACTIVE' AND id NOT IN (SELECT reservation_id FROM orders WHERE reservation_id IS NOT NULL AND state IN ('SUBMITTED','UNKNOWN'))""", (t,)).rowcount
    return n
