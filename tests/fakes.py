import json, os, tempfile, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from desk import config, db, leaders, entries
from desk.jupiter import QuoteError
from desk.util import now

FIX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures")
GOOD = "7DCPaKdsfdKxPLq9ahZyzQExrLJoKRZeQbWRnoh9pump"   # real fixture that passes token rules
LEADER = "LeaderWa11et111111111111111111111111111111"

def fixture(name):
    r = json.load(open(os.path.join(FIX, f"fx_report_{name}.json"))); s = json.load(open(os.path.join(FIX, f"fx_summary_{name}.json")))
    return (r["body"] if r["_status"] == 200 else None), (s["body"] if s["_status"] == 200 else None)

class FakeRug:
    def __init__(self, fx="dexprof_7DCPaK", mutate=None):
        self.fx, self.mutate, self.calls = fx, mutate, 0
    def fetch(self, mint):
        self.calls += 1
        r, s = fixture(self.fx)
        raw = {"report": json.loads(json.dumps(r)) if r else None, "summary": json.loads(json.dumps(s)) if s else None, "fetched_at": now(), "mint": mint}
        if self.mutate: self.mutate(raw)
        return raw

class FakeJup:
    """price: USD per token. impact: fraction. fail: dict(mint->kind) or callable."""
    def __init__(self, price=0.001, impact=0.005, dec=6):
        self.price, self.impact, self.dec = {}, impact, dec; self.default = price; self.fail = {}; self.calls = 0
    def px(self, m): return self.price.get(m, self.default)
    def quote(self, i, o, amt, slip=500):
        self.calls += 1
        m = o if i == config.USDC_MINT else i
        f = self.fail.get(m)
        if callable(f): f = f()
        if f: raise QuoteError(f, "fake")
        if i == config.USDC_MINT:
            out = int(amt / 1e6 / self.px(m) * (1 - self.impact) * 10 ** self.dec)
        else:
            out = int(amt / 10 ** self.dec * self.px(m) * (1 - self.impact) * 1e6)
        return {"in_mint": i, "out_mint": o, "in_amount": amt, "out_amount": out, "price_impact_pct": self.impact * 100,
                "swap_usd_value": 0, "route": ["fake"], "context_slot": 1, "quoted_at": now()}
    def sol_usd(self): return 150.0
    def prices(self, ms): return {m: {"usd": self.px(m), "at": now()} for m in ms}

class FakeGrok:
    def __init__(self, status="OK", text='{"verdict":"APPROVE","confidence":0.9,"why":"ok","risks":[]}'):
        self.status, self.text, self.detail, self.last_probe = status, text, "", now()
    def review_token(self, payload):
        from desk.grok import validate
        o, e = validate(self.text)
        return {"status": "OK" if o else "INVALID", "obj": o, "error": e, "raw_text": self.text, "usage": {"prompt_tokens": 500, "completion_tokens": 50},
                "model": "fake", "model_requested": "grok-4.7", "latency_ms": 5}

def fresh_db():
    d = tempfile.mkdtemp(prefix="cfdtest_")
    config.EVIDENCE_DIR = os.path.join(d, "evidence"); config.DB_PATH = os.path.join(d, "t.db")
    c = db.connect(config.DB_PATH); db.init(c)
    return c, d

def select(c, wallets=(LEADER,), expiry_h=36, published=None, watch=(), classification="ORIGINAL", rules_version=None):
    t = published or now()
    lead = [{"wallet": w, "label": "L" + w[:3], "stats": {}} for w in wallets]
    wl = [{"wallet": w, "label": "W" + w[:3], "qualification": "BLOCKED_UNKNOWN"} for w in watch]
    v = f"sel-test-{len(wallets)}-{int(t*1000)}"
    c.execute("""INSERT INTO selections(version,refresh_id,published_at,expires_at,status,leaders_json,rules_version,annotations_json,classification,watch_json,source)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (v, 0, t, t + expiry_h * 3600, "OK" if lead else "EMPTY", json.dumps(lead),
                                          rules_version or config.RULES_VERSION, "{}", classification, json.dumps(wl), "test"))
    return v

_sig = [0]
def event(c, mint=GOOD, side="BUY", wallet=LEADER, age=5, usd=200.0, qty=None, pre=None, post=None, price=0.001, sig=None):
    _sig[0] += 1; t = now()
    qty = qty or usd / price
    if side == "BUY": pre, post = (pre if pre is not None else 0), (post if post is not None else qty)
    else: pre, post = (pre if pre is not None else qty), (post if post is not None else 0)
    sel = leaders.active_selection(c)
    c.execute("""INSERT OR IGNORE INTO events(chain,leader_wallet,signature,mint,side,token_qty,leader_pre_qty,leader_post_qty,quote_asset,quote_amount,
        usd_value,leader_price_usd,block_time,slot,received_at,source,selection_version) VALUES('solana',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (wallet, sig or f"sig{_sig[0]}", mint, side, qty, pre, post, "USDC", usd, usd, usd / qty, t - age, 1, t, "test", sel and sel["version"]))
    return c.execute("SELECT * FROM events WHERE signature=?", (sig or f"sig{_sig[0]}",)).fetchone()

def clients(rug=None, jup=None, grok=None):
    return entries.Clients(rug or FakeRug(), jup or FakeJup(), grok or FakeGrok(), sleep=lambda s: None)

def mint(i):
    return f"Mint{i:04d}" + "x" * 36
