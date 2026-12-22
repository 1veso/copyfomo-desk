import hashlib, json, logging, os, time, urllib.request, urllib.error, socket
from . import config

_clock = {"offset": 0.0, "fixed": None}

def now():
    if _clock["fixed"] is not None:
        return _clock["fixed"]
    return time.time() + _clock["offset"]

def set_clock(fixed=None):   # tests
    _clock["fixed"] = fixed

def iso(ts):
    if ts is None: return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))

def sha(s):
    if not isinstance(s, (bytes, bytearray)):
        s = json.dumps(s, sort_keys=True, default=str).encode()
    return hashlib.sha256(s).hexdigest()

def log(name):
    os.makedirs(config.LOG_DIR, exist_ok=True)
    lg = logging.getLogger("cfd." + name)
    if not lg.handlers and not logging.getLogger("cfd").handlers:
        h = logging.FileHandler(os.path.join(config.LOG_DIR, "desk.log"))
        h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        root = logging.getLogger("cfd"); root.addHandler(h); root.setLevel(logging.INFO)
    return lg

class HttpError(Exception):
    def __init__(self, status, body, url):
        super().__init__(f"HTTP {status} {url}: {str(body)[:200]}")
        self.status, self.body, self.url = status, body, url

class Timeout(Exception):
    pass

UA = "copyfomo-paper-desk/1.0 (paper research; contact: none)"

def http_json(url, data=None, headers=None, timeout=15, method=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers: h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode(); h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try: b = json.loads(raw)
        except Exception: b = raw.decode(errors="replace")
        raise HttpError(e.code, b, url)
    except (socket.timeout, TimeoutError) as e:
        raise Timeout(str(e))
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise Timeout(str(e))
        raise

def http_text(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 " + UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")

def save_evidence(kind, payload):
    os.makedirs(config.EVIDENCE_DIR, exist_ok=True)
    raw = json.dumps(payload, sort_keys=True, default=str).encode()
    h = hashlib.sha256(raw).hexdigest()
    p = os.path.join(config.EVIDENCE_DIR, f"{kind}_{int(now())}_{h[:10]}.json")
    with open(p, "wb") as f: f.write(raw)
    return p, h
