"""Grok token filter. Strict structured output (json_schema, strict) + independent local
validation. Prose / extra keys / out-of-range values = invalid = SKIP (fail closed).
Availability states: OK | AWAITING_MANUAL_APPROVAL | PENDING_ACTIVATION | BLOCKED_NO_KEY | BLOCKED_CREDITS | BLOCKED_BUDGET | BLOCKED_MODEL | DEGRADED.
Entries for the grok strategy require OK AND explicit manual approval (grok_entries_approved=1)
with a hard spending cap; exits never depend on Grok."""
import json, os, time
from . import config, db
from .util import http_json, HttpError, Timeout, now

API = "https://api.x.ai/v1"

TOKEN_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVE", "REJECT"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "why": {"type": "string", "maxLength": 300},
        "risks": {"type": "array", "items": {"type": "string", "maxLength": 160}, "maxItems": 5},
    },
    "required": ["verdict", "confidence", "why", "risks"],
    "additionalProperties": False,
}

SYSTEM = ("You review one Solana memecoin copy-trade candidate that ALREADY passed deterministic safety rules. "
          "You cannot override those rules. Use only the facts given; do not assume missing data. "
          "Return APPROVE only if the facts suggest the trade is not an obvious exit-liquidity or manipulation setup. "
          "Return JSON only.")

def validate(text):
    """Return (obj, error). Accepts ONLY a bare JSON object matching TOKEN_SCHEMA."""
    if not isinstance(text, str) or not text.strip():
        return None, "empty_output"
    s = text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None, "not_bare_json"
    try:
        o = json.loads(s)
    except Exception as e:
        return None, f"json_error:{e}"
    if not isinstance(o, dict): return None, "not_object"
    extra = set(o) - set(TOKEN_SCHEMA["properties"])
    if extra: return None, "extra_keys:" + ",".join(sorted(extra))
    for k in TOKEN_SCHEMA["required"]:
        if k not in o: return None, "missing_key:" + k
    if o["verdict"] not in ("APPROVE", "REJECT"): return None, "bad_verdict"
    c = o["confidence"]
    if isinstance(c, bool) or not isinstance(c, (int, float)) or not (0 <= c <= 1): return None, "bad_confidence"
    if not isinstance(o["why"], str) or len(o["why"]) > 300: return None, "bad_why"
    if not isinstance(o["risks"], list) or len(o["risks"]) > 5 or any(not isinstance(r, str) or len(r) > 160 for r in o["risks"]):
        return None, "bad_risks"
    return o, None

def hard_cap_usd(c):
    G = config.RULES["grok"]
    raw = db.get_control(c, "grok_hard_cap_usd")
    try:
        v = float(raw) if raw is not None else float(G.get("hard_spending_cap_usd", G["monthly_budget_usd"]))
        return max(0.0, v)
    except Exception:
        return float(G.get("hard_spending_cap_usd", G["monthly_budget_usd"]))

def manual_approved(c):
    return db.get_control(c, "grok_entries_approved") == "1"

class GrokClient:
    def __init__(self, db_conn_factory=None):
        self.key = os.environ.get("XAI_API_KEY")
        self.status = "UNKNOWN"; self.detail = ""; self.models = []; self.last_probe = 0
        self.activated = False   # becomes True only after a real schema-valid canary call within budget
        self.G = config.RULES["grok"]

    def _h(self):
        return {"Authorization": f"Bearer {self.key}"}

    def probe(self, c=None):
        """Read-only availability check (no tokens spent). Never auto-activates Grok entries."""
        self.last_probe = now()
        if not self.key:
            self.status, self.detail = "BLOCKED_NO_KEY", "XAI_API_KEY not set"; return self.status
        try:
            _, d = http_json(API + "/models", headers=self._h(), timeout=15)
            self.models = [m.get("id") for m in (d or {}).get("data", [])]
            if self.G["model"] not in self.models:
                self.status, self.detail = "BLOCKED_MODEL", f"{self.G['model']} not in /v1/models"
            else:
                approved = manual_approved(c) if c is not None else False
                if self.activated and approved:
                    self.status, self.detail = "OK", "model listed; schema-valid call verified & manually approved"
                elif self.G.get("require_manual_approval", True):
                    self.status = "AWAITING_MANUAL_APPROVAL"
                    self.detail = ("credits available; manual gate active - run python3 -m desk.cli grok-preview "
                                   "then grok-approve <cap_usd> before enabling Grok entries")
                else:
                    self.status, self.detail = "PENDING_ACTIVATION", "model listed; awaiting schema-valid canary call"
        except HttpError as e:
            b = str(e.body).lower()
            if e.status in (402, 403) and ("credit" in b or "spending limit" in b):
                self.status, self.detail = "BLOCKED_CREDITS", "xAI team has no credits / monthly spending limit reached"
            elif e.status in (401,):
                self.status, self.detail = "BLOCKED_NO_KEY", "key rejected (401)"
            else:
                self.status, self.detail = "DEGRADED", f"http {e.status}"
        except (Timeout, OSError) as e:
            self.status, self.detail = "DEGRADED", f"network: {e}"
        return self.status

    def review_token(self, facts_payload):
        """Returns dict(status, obj, error, raw_text, usage, model, latency_ms)."""
        t0 = time.time()
        body = {"model": self.G["model"], "temperature": self.G["temperature"],
                "messages": [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": json.dumps(facts_payload, sort_keys=True)}],
                "response_format": {"type": "json_schema", "json_schema": {"name": "token_verdict", "strict": True, "schema": TOKEN_SCHEMA}}}
        out = {"model_requested": self.G["model"], "model": None, "usage": {}, "raw_text": None}
        try:
            _, d = http_json(API + "/chat/completions", data=body, headers=self._h(), timeout=self.G["timeout_s"])
        except HttpError as e:
            out.update(status="ERROR", error=f"http_{e.status}:{str(e.body)[:200]}")
            if e.status in (402, 403): self.status = "BLOCKED_CREDITS"
            out["latency_ms"] = (time.time() - t0) * 1000; return out
        except (Timeout, OSError) as e:
            out.update(status="TIMEOUT", error=str(e)); out["latency_ms"] = (time.time() - t0) * 1000; return out
        out["latency_ms"] = (time.time() - t0) * 1000
        out["model"] = d.get("model"); out["usage"] = d.get("usage") or {}
        try:
            msg = d["choices"][0]["message"]; text = msg.get("content")
            if msg.get("refusal"): out.update(status="INVALID", error="refusal", raw_text=str(msg.get("refusal"))); return out
        except Exception:
            out.update(status="INVALID", error="no_choices"); return out
        out["raw_text"] = text
        obj, err = validate(text)
        out.update(status="OK" if obj else "INVALID", obj=obj, error=err)
        return out

CANARY = {"token": {"symbol": "CANARY", "top10_pct": 20.0, "max_holder_pct": 4.0, "lp_locked_pct": 100.0, "liquidity_usd": 250000,
                    "insider_holders": 0, "risks": [], "launchpad": None, "extensions": []},
          "liquidity": {"buy_impact_pct": 0.5, "sell_impact_pct": 0.5, "round_trip_loss_pct": 1.2},
          "leader_trade": {"usd": 500.0, "age_s": 5.0}, "note": "activation canary - synthetic, not a trade"}

def preview_call(c, grk):
    """Run ONE real schema-valid preview call without enabling Grok entries. Returns call record dict."""
    G = config.RULES["grok"]
    cap = hard_cap_usd(c)
    spent = c.execute("SELECT COALESCE(SUM(cost_usd),0) s FROM grok_calls WHERE started_at>=?", (now() - 30 * 86400,)).fetchone()["s"]
    if spent >= cap:
        return {"status": "BLOCKED_BUDGET", "error": f"hard spending cap {cap:.2f} USD reached (spent {spent:.4f})"}
    t0 = now(); r = grk.review_token(CANARY); cost = cost_usd(r.get("usage"))
    cid = c.execute("""INSERT INTO grok_calls(event_id,purpose,model_requested,model_reported,started_at,latency_ms,status,input_tokens,output_tokens,
        cost_usd,cost_status,raw_text,validated_json,error) VALUES(NULL,'preview',?,?,?,?,?,?,?,?,?,?,?,?)""",
              (r.get("model_requested"), r.get("model"), t0, r.get("latency_ms"), r["status"], (r.get("usage") or {}).get("prompt_tokens"),
               (r.get("usage") or {}).get("completion_tokens"), cost, G["price_status"], r.get("raw_text"),
               json.dumps(r.get("obj")) if r.get("obj") else None, r.get("error"))).lastrowid
    return {"id": cid, "status": r["status"], "model": r.get("model"), "validated": r.get("obj"),
            "usage": r.get("usage"), "cost_usd": cost, "error": r.get("error"),
            "grok_entries_approved": manual_approved(c), "hard_cap_usd": cap}

def activate(c, grk):
    """Run one real review_token call (purpose='activation') if budget allows; status OK only if it
    returns a schema-valid object. Records the call either way. Never runs while BLOCKED_*."""
    G = config.RULES["grok"]
    if grk.status not in ("PENDING_ACTIVATION", "AWAITING_MANUAL_APPROVAL"): return grk.status
    cap = hard_cap_usd(c)
    spent = c.execute("SELECT COALESCE(SUM(cost_usd),0) s FROM grok_calls WHERE started_at>=?", (now() - 30 * 86400,)).fetchone()["s"]
    if spent >= cap:
        grk.status, grk.detail = "BLOCKED_BUDGET", f"hard spending cap {cap} reached"; return grk.status
    t0 = now(); r = grk.review_token(CANARY); cost = cost_usd(r.get("usage"))
    c.execute("""INSERT INTO grok_calls(event_id,purpose,model_requested,model_reported,started_at,latency_ms,status,input_tokens,output_tokens,
        cost_usd,cost_status,raw_text,validated_json,error) VALUES(NULL,'activation',?,?,?,?,?,?,?,?,?,?,?,?)""",
              (r.get("model_requested"), r.get("model"), t0, r.get("latency_ms"), r["status"], (r.get("usage") or {}).get("prompt_tokens"),
               (r.get("usage") or {}).get("completion_tokens"), cost, G["price_status"], r.get("raw_text"),
               json.dumps(r.get("obj")) if r.get("obj") else None, r.get("error")))
    if r["status"] == "OK" and cost <= cap:
        grk.activated = True; grk.status, grk.detail = "OK", "activation canary passed (%.5f USD)" % cost
    elif grk.status in ("PENDING_ACTIVATION", "AWAITING_MANUAL_APPROVAL"):
        grk.status, grk.detail = "DEGRADED", f"activation canary failed: {r['status']} {str(r.get('error'))[:120]}"
    return grk.status

def cost_usd(usage):
    G = config.RULES["grok"]
    i = (usage or {}).get("prompt_tokens") or 0; o = (usage or {}).get("completion_tokens") or 0
    return i / 1e6 * G["price_in_per_mtok"] + o / 1e6 * G["price_out_per_mtok"]
