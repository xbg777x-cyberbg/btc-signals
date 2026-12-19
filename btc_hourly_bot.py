"""
BTC Up or Down HOURLY - bot vetem-sinjal (PA para, PA tregtim automatik)
================================================================================
Cdo ~5 sekonda:
  1) lexon cmimin e BTC (Binance, si perafrim i Chainlink) dhe librin e urdhrave te Polymarket
  2) llogarit probabilitetin e modelit qe ora te mbyllet "Up"
  3) e krahason me cmimin e tregut; nese modeli e kalon tregun me nje diference te mjaftueshme,
     dergon sinjal ne Telegram (max 1 per ane per ore)
  4) shkruan cdo minute nje rresht ne hourly_log.csv (per analize pas disa javesh)

Ekzekuto:   python btc_hourly_bot.py          (modaliteti normal; env RUN_MINUTES=340 per ta ndalur pas 340 min)
            python btc_hourly_bot.py probe    (vetem shfaq ç'kthen Polymarket/Binance, 1 here)
Sekretet (GitHub Secrets ose Replit Secrets): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID - kurre mos i ngjit ne bisede.
Nuk kerkon SDK-ne: perdor vetem API-te publike te Polymarket (gamma + clob) me urllib.

Rregullat e tregut: Up nese TWAP 60s i Chainlink BTC/USD ne fund te ores >= TWAP 60s ne fillim.
SHENIM: Binance nuk eshte burimi zyrtar; mund te dallojne disa dollare. Kur cmimi eshte afer
nivelit, ky model nuk eshte i sigurt. Jo keshille tregtimi.
"""
import base64
import csv
import socket
import ssl
import struct
import subprocess
import threading
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

SLUG_BASE = "btc-updown-1h"
HOUR = 3600
TICK = 5                    # sekonda ndermjet lexime
EDGE_MIN = float(os.environ.get("EDGE_MIN", "0.07"))     # modeli - cmimi i tregut (absolut)
ASK_MIN, ASK_MAX = 0.15, 0.90                             # mos blej shume te lire / shume te shtrenjte
MIN_LEFT, MAX_LEFT = 3.0, 50.0                            # minuta te mbetura per sinjal
SIGMA_FLOOR = 0.00004       # vlere minimale e paqendrueshmerise per minute (relative)
EARLY_FROM = float(os.environ.get("EARLY_FROM", "1"))    # minuta e hershme kur lejohet sinjali nese modeli eshte i sigurt
EARLY_CONF = float(os.environ.get("EARLY_CONF", "0.80")) # sigurija minimale e modelit per sinjal te hershem (>=1 = fikur)
SAFE_CONF = float(os.environ.get("SAFE_CONF", "2"))   # modaliteti "i sigurt": dergo vetem kur modeli >= kete (>=1 = fikur, sjellja e vjeter)
SAFE_UNTIL = float(os.environ.get("SAFE_UNTIL", "5"))   # deri ne cilen minute kerkon sinjal te sigurt
NOTE_NONE = os.environ.get("NOTE_NONE", "1") == "1"      # dergo nje rresht kur ora kalon pa sinjal te sigurt
WAIT_META = os.environ.get("WAIT_META", "1") == "1"      # 1 = prit Price To Beat nga Polymarket para mesazhit (vonon ~1-6 min)
SIGNAL_MIN = float(os.environ.get("SIGNAL_MIN", "5"))    # minuta e ores kur dergohet mesazhi
STAKE = float(os.environ.get("STAKE", "5"))               # $ virtuale per ore (simulim)
START_BAL = float(os.environ.get("START_BAL", "100"))     # bilanci fillestar virtual
ALERTS = os.environ.get("ALERTS", "0") == "1"             # sinjale shtese brenda ores (default: fikur)
TZ_NAME = os.environ.get("TZ_NAME", "Europe/Belgrade")
BASIS0 = float(os.environ.get("BASIS0", "60"))            # diferenca fillestare Binance - Chainlink ($)
SIM_ALL = os.environ.get("SIM_ALL", "0") == "1"           # 1 = simulo edhe kur nuk ka avantazh
PAPER_FILE = os.environ.get("PAPER_FILE") or os.path.join(HERE, "paper.json")
LOG_FILE = os.environ.get("LOG_FILE") or os.path.join(HERE, "hourly_log.csv")
USE_FEED = os.environ.get("FEED", "1") != "0"            # 0 = mos perdor burimin live te Chainlink
LOG_COLS = ["utc", "slug", "K", "K_src", "S", "m_left", "sigma_min", "p_up",
            "up_bid", "up_ask", "dn_bid", "dn_ask", "signal",
            "cl_twap", "basis_live", "cl_K"]
BINANCE_HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]


# ------------------------------------------------------------------ matematika
def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def prob_up(S, K, sigma_abs, m_left, twap_known=None, extra_sd=0.0):
    """P(TWAP-60s i fundit >= K).  sigma_abs = devijimi standard ne $ per sqrt(minute).
    m_left = minuta deri ne mbyllje.  twap_known = mesatarja e minutave te fundit te marra
    deri tani (kur jemi brenda 60s te fundit), ose None.
    Modeli: lëvizje Brownian pa drift; mesatarja e 60s te fundit ka variance
      sigma^2 * ((m-1) + 1/3)   per m >= 1     (kontinuitet ne m=1: sigma^2/3)
      sigma^2 * m^3 / 3         per m < 1  (pjesa e mbetur e dritares)"""
    if m_left >= 1.0:
        mean = S
        var = sigma_abs ** 2 * ((m_left - 1.0) + 1.0 / 3.0)
    else:
        m = max(m_left, 0.0)
        a = twap_known if twap_known is not None else S
        mean = (1.0 - m) * a + m * S
        var = sigma_abs ** 2 * m ** 3 / 3.0
    var += extra_sd ** 2                      # pasiguria e diferences Binance vs Chainlink
    if var <= 1e-12:
        return 1.0 if mean >= K else 0.0
    return norm_cdf((mean - K) / math.sqrt(var))


def sigma_from_closes(closes):
    """Devijimi standard i kthimeve logaritmike 1-minutshe (relativ)."""
    if len(closes) < 10:
        return None
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 9:
        return None
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var)


def decide(p_up, up_ask, dn_ask, m_left, edge_min=EDGE_MIN):
    """Kthen ('UP'|'DOWN'|None, edge, ask)."""
    if not (MIN_LEFT <= m_left <= MAX_LEFT):
        return None, 0.0, None
    p_up = min(max(p_up, 0.05), 0.95)      # mos u beso modelit ekstrem (bishta te trasha)
    best = (None, 0.0, None)
    for side, p, ask in (("UP", p_up, up_ask), ("DOWN", 1.0 - p_up, dn_ask)):
        if ask is None or not (ASK_MIN <= ask <= ASK_MAX):
            continue
        edge = p - ask
        if edge >= edge_min and edge > best[1]:
            best = (side, edge, ask)
    return best


def window_start(now):
    return int(now // HOUR) * HOUR


def find_key(obj, wanted):
    """Kerkon rekursivisht nje celes (pa dallim shkronjash) ne dict/list; kthen vleren numerike."""
    wanted = wanted.lower()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() == wanted:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass
            r = find_key(v, wanted)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, wanted)
            if r is not None:
                return r
    return None


# ------------------------------------------------------------------ rrjeti
def http_json(url, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": "btc-hourly-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def binance(path):
    last = None
    for host in BINANCE_HOSTS:
        try:
            return http_json(host + path)
        except Exception as e:      # provo hostin tjeter
            last = e
    raise RuntimeError(f"Binance nuk u arrit: {type(last).__name__}")


def spot():
    return float(binance("/api/v3/ticker/price?symbol=BTCUSDT")["price"])


def klines_1m(n=61):
    return binance(f"/api/v3/klines?symbol=BTCUSDT&interval=1m&limit={n}")


def hour_open_binance(ws):
    k = binance(f"/api/v3/klines?symbol=BTCUSDT&interval=1h&startTime={ws * 1000}&limit=1")
    return float(k[0][1]) if k else None


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[Telegram] mungojne sekretet - mesazhi nuk u dergua:\n" + text)
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML"}).encode()
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data),
            timeout=10).read()
        return True
    except Exception as e:
        # kurre mos shfaq URL-ne (permban token-in)
        code = getattr(e, "code", type(e).__name__)
        print(f"[Telegram] deshtoi: {code}")
        return False


_header_ok = set()


def _ensure_header():
    """Nese skedari ekziston me kolona me te vjetra, i zgjeron (rreshtat e vjeter mbushen bosh)."""
    if LOG_FILE in _header_ok or not os.path.exists(LOG_FILE):
        return
    _header_ok.add(LOG_FILE)
    with open(LOG_FILE, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if not rows or rows[0] == LOG_COLS:
        return
    old = rows[0]
    out = [LOG_COLS]
    for r in rows[1:]:
        d = dict(zip(old, r))
        out.append([d.get(c, "") for c in LOG_COLS])
    tmp = LOG_FILE + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(out)
    os.replace(tmp, LOG_FILE)


def log_row(row):
    _ensure_header()
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_COLS)
        w.writerow([row.get(c, "") for c in LOG_COLS])


# ------------------------------------------------------------------ burimi live i Chainlink (Polymarket RTDS)
class MiniWS:
    """Klient WebSocket minimal (vetem stdlib) - qe te mos duhet asnje paketë shtesë."""

    def __init__(self, url, timeout=5):
        u = urllib.parse.urlparse(url)
        self.tls = u.scheme == "wss"
        self.host = u.hostname
        self.port = u.port or (443 if self.tls else 80)
        self.path = (u.path or "/") + (("?" + u.query) if u.query else "")
        self.timeout = timeout
        self.sock = None
        self.buf = b""
        self._msg, self._mop = b"", None

    def connect(self):
        s = socket.create_connection((self.host, self.port), timeout=10)
        if self.tls:
            s = ssl.create_default_context().wrap_socket(s, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   f"User-Agent: btc-hourly-bot/1.0\r\n\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            ch = s.recv(4096)
            if not ch or len(data) > 65536:
                raise ConnectionError("handshake deshtoi")
            data += ch
        head, _, rest = data.partition(b"\r\n\r\n")
        if b"101" not in head.split(b"\r\n")[0]:
            raise ConnectionError("handshake i refuzuar")
        self.buf = rest
        s.settimeout(self.timeout)
        self.sock = s

    def send(self, payload, op=1):
        if isinstance(payload, str):
            payload = payload.encode()
        n = len(payload)
        hdr = bytes([0x80 | op])
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _need(self, n):
        while len(self.buf) < n:
            ch = self.sock.recv(65536)
            if not ch:
                raise ConnectionError("lidhja u mbyll")
            self.buf += ch

    def recv(self):
        """(opcode, bytes) per nje mesazh te plote, ose None nese s'ka te dhena brenda timeout."""
        while True:
            try:
                self._need(2)
                fin, n, off = self.buf[0] & 0x80, self.buf[1] & 0x7F, 2
                op = self.buf[0] & 0x0F
                if n == 126:
                    self._need(4)
                    n, off = struct.unpack(">H", self.buf[2:4])[0], 4
                elif n == 127:
                    self._need(10)
                    n, off = struct.unpack(">Q", self.buf[2:10])[0], 10
                if self.buf[1] & 0x80:
                    off += 4                                   # serveri normalisht nuk maskon
                self._need(off + n)
            except (socket.timeout, TimeoutError):
                return None
            payload = self.buf[off:off + n]
            self.buf = self.buf[off + n:]
            if op == 8:
                raise ConnectionError("serveri e mbylli lidhjen")
            if op == 9:
                self.send(payload, 10)
                continue
            if op == 10:
                continue
            if op != 0:
                self._mop, self._msg = op, payload
            else:
                self._msg += payload
            if fin:
                out, self._msg = (self._mop or 1, self._msg), b""
                return out

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass


class ChainFeed:
    """Lexon cmimin BTC/USD te Chainlink (TWAP 60s dhe cmimin spot) nga Polymarket RTDS, ne nje thread."""
    URL = os.environ.get("RTDS_URL", "wss://ws-live-data.polymarket.com")

    def __init__(self, url=None):
        self.url = url or self.URL
        self.series = {"twap": deque(maxlen=3000), "cl": deque(maxlen=3000)}
        self.seen = {"twap": 0.0, "cl": 0.0}       # koha e marrjes se mesazhit te fundit
        self.msgs, self.err, self._stop = 0, "", False

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._stop = True

    @staticmethod
    def subs():
        return [{"action": "subscribe", "subscriptions": [{"topic": "crypto_prices_twap_sixty", "type": "*"}]},
                {"action": "subscribe", "subscriptions": [
                    {"topic": "crypto_prices_chainlink", "type": "*", "filters": json.dumps({"symbol": "btc/usd"})}]}]

    def _loop(self):
        delay = 2
        while not self._stop:
            ws = MiniWS(self.url)
            try:
                ws.connect()
                for sub in self.subs():
                    ws.send(json.dumps(sub))
                t_conn = last_ping = time.time()
                delay = 2
                while not self._stop:
                    r = ws.recv()
                    now = time.time()
                    if now - last_ping >= 5:
                        ws.send("PING")
                        last_ping = now
                    if r and r[0] == 1:
                        self._on_text(r[1].decode("utf-8", "replace"))
                    if now - max(t_conn, *self.seen.values()) > 60:
                        raise TimeoutError("pa te dhena 60s")
            except Exception as e:
                self.err = type(e).__name__
            ws.close()
            time.sleep(delay)
            delay = min(delay * 2, 60)

    def _on_text(self, txt):
        try:
            d = json.loads(txt)
        except ValueError:
            return
        if not isinstance(d, dict):
            return
        topic = str(d.get("topic", "")).lower()
        kind = "twap" if "twap" in topic else "cl" if "chainlink" in topic else None
        pl = d.get("payload")
        if kind is None or not isinstance(pl, (dict, list)):
            return
        items = pl.get("data") if isinstance(pl, dict) and isinstance(pl.get("data"), list) else (
            pl if isinstance(pl, list) else [pl])
        now = time.time()
        top_sym = str(pl.get("symbol", "")) if isinstance(pl, dict) else ""
        for it in items:
            try:
                if "btc" not in str(it.get("symbol") or top_sym).lower():
                    continue
                val = float(it["value"])
                ts = float(it.get("timestamp") or now * 1000)
                ts = ts / 1000.0 if ts > 1e11 else ts
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            self.series[kind].append((ts, val))
            self.seen[kind] = now
            self.msgs += 1

    def latest(self, kind="twap", max_age=15.0):
        dq = self.series[kind]
        if not dq or time.time() - self.seen[kind] > max_age:
            return None
        return dq[-1]

    def at(self, t, tol=15.0, kind="twap"):
        pts = list(self.series[kind])
        if not pts:
            return None
        ts, v = min(pts, key=lambda x: abs(x[0] - t))
        return v if abs(ts - t) <= tol else None


def live_basis_sample(feed, ticks, now=None):
    """Binance (mesatarja 60s) minus Chainlink TWAP 60s ne te njejten dritare. Kthen $ ose None."""
    if feed is None:
        return None
    now = now or time.time()
    lt = feed.latest("twap", 15.0)
    if not lt:
        return None
    ts, val = lt
    if now - ts > 40 or ts > now + 5:
        return None
    win = [(t, p) for (t, p) in ticks if ts - 60 <= t <= ts]
    if len(win) < 8 or min(t for t, _ in win) > ts - 45:
        return None
    b = sum(p for _, p in win) / len(win) - val
    return b if abs(b) < 400 else None


def live_basis_estimate(samples, now=None, window=300.0, min_n=12):
    """(mediana, sd) e mostrave live te 5 minutave te fundit, ose None."""
    now = now or time.time()
    vals = sorted(v for (t, v) in samples if now - t <= window)
    if len(vals) < min_n:
        return None
    med = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2
    mu = sum(vals) / len(vals)
    sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1))
    return med, max(12.0, sd)


# ------------------------------------------------------------------ Polymarket (API publike, pa SDK)
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"


class _Tok:
    def __init__(self, outcome, token_id):
        self.outcome, self.token_id = outcome, token_id


class _Mkt:
    def __init__(self, tokens):
        self.tokens = tokens


class _Lvl:
    def __init__(self, price):
        self.price = price


class _Book:
    def __init__(self, data):
        def lv(k):
            out = []
            for x in data.get(k, []) or []:
                try:
                    out.append(float(x["price"]))
                except Exception:
                    pass
            return out
        self._bids, self._asks = lv("bids"), lv("asks")

    def best_bid(self):
        return _Lvl(max(self._bids)) if self._bids else None

    def best_ask(self):
        return _Lvl(min(self._asks)) if self._asks else None


def _as_list(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


class PolyHttp:
    """Njesoj si SDK-ja per kater thirrjet qe duhen, por vetem me urllib."""

    def __init__(self, timeout=5):
        self.timeout = timeout

    def get_market_by_slug(self, slug):
        data = http_json(f"{GAMMA}/markets?slug={urllib.parse.quote(slug)}&limit=1", self.timeout)
        if not isinstance(data, list) or not data:
            return None
        m = data[0]
        outs, ids = _as_list(m.get("outcomes")), _as_list(m.get("clobTokenIds"))
        return _Mkt([_Tok(str(o), str(i)) for o, i in zip(outs, ids)])

    def get_event_by_slug(self, slug):
        data = http_json(f"{GAMMA}/events?slug={urllib.parse.quote(slug)}&limit=1", self.timeout)
        return data[0] if isinstance(data, list) and data else None

    def get_order_book(self, token_id):
        return _Book(http_json(f"{CLOB}/book?token_id={urllib.parse.quote(token_id)}", self.timeout))
class Market:
    def __init__(self, client, slug):
        self.client, self.slug = client, slug
        self.K = None
        self.K_src = None
        self.up_token = self.dn_token = None
        self.raw_event = None
        self.last_meta_try = time.time()

    def load(self):
        m = self.client.get_market_by_slug(self.slug)
        if not m or not m.tokens:
            return False
        for t in m.tokens:
            o = t.outcome.lower()
            if o in ("up", "yes"):
                self.up_token = t.token_id
            elif o in ("down", "no"):
                self.dn_token = t.token_id
        try:
            self.raw_event = self.client.get_event_by_slug(self.slug)
        except Exception:
            self.raw_event = None
        k = find_key(self.raw_event, "priceToBeat") if self.raw_event else None
        if k:
            self.K, self.K_src = k, "meta"
        return bool(self.up_token and self.dn_token)

    def books(self):
        out = []
        for tok in (self.up_token, self.dn_token):
            try:
                b = self.client.get_order_book(token_id=tok)
                bid, ask = b.best_bid(), b.best_ask()
                out += [bid.price if bid else None, ask.price if ask else None]
            except Exception:
                out += [None, None]
        return out   # up_bid, up_ask, dn_bid, dn_ask


def probe():
    now = time.time()
    slug = f"{SLUG_BASE}-{window_start(now)}"
    print("slug:", slug)
    c = PolyHttp(timeout=5)
    m = Market(c, slug)
    print("load():", m.load())
    print("Up token:", (m.up_token or "")[:16], " Down token:", (m.dn_token or "")[:16])
    print("priceToBeat nga metadata:", m.K)
    if m.raw_event:
        print("celesat e eventit:", sorted(m.raw_event.keys()) if isinstance(m.raw_event, dict) else type(m.raw_event))
        print("eventMetadata:", json.dumps(m.raw_event.get("eventMetadata"), default=str)[:500]
              if isinstance(m.raw_event, dict) else None)
    print("libri (up_bid, up_ask, dn_bid, dn_ask):", m.books())
    print("Binance spot:", spot(), " hapja e ores (Binance):", hour_open_binance(window_start(now)))


# ------------------------------------------------------------------ simulim (pa para)
def load_paper(path=None):
    path = path or PAPER_FILE
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        for k, v in (("balance", START_BAL), ("pending", None), ("last_sent", ""),
                     ("trades", []), ("unreported", [])):
            st.setdefault(k, v)
        return st
    except Exception:
        return {"balance": START_BAL, "pending": None, "last_sent": "", "trades": [], "unreported": []}


def save_paper(st, path=None):
    path = path or PAPER_FILE
    st["trades"] = st["trades"][-500:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def git_sync(msg="log"):
    """Ruan regjistrin + gjendjen ne repo gjate punes (vetem kur GIT_SYNC=1), qe rinisjet te mos humbasin gjendjen."""
    if os.environ.get("GIT_SYNC") != "1":
        return
    try:
        for f in (LOG_FILE, PAPER_FILE):
            if os.path.exists(f):
                subprocess.run(["git", "add", f], cwd=HERE, timeout=30, check=False)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=HERE, timeout=30).returncode != 0:
            subprocess.run(["git", "commit", "-q", "-m", msg], cwd=HERE, timeout=30, check=True)
            subprocess.run(["git", "pull", "--rebase", "-q"], cwd=HERE, timeout=60, check=False)
            subprocess.run(["git", "push", "-q"], cwd=HERE, timeout=60, check=True)
    except Exception as e:
        print(f"[git] {type(e).__name__}")


def pick_side(p_up, up_ask, dn_ask):
    """Zgjedh anen me avantazhin me te madh (modeli - cmimi). Kthen (edge, side, p, ask) ose None."""
    p_up = min(max(p_up, 0.05), 0.95)
    opts = []
    for side, p, ask in (("UP", p_up, up_ask), ("DOWN", 1.0 - p_up, dn_ask)):
        if ask is not None and 0.03 <= ask <= 0.97:
            opts.append((p - ask, side, p, ask))
    return max(opts) if opts else None


def basis_estimate(hist):
    """Diferenca tipike Binance - Chainlink ($) dhe pasiguria e saj. Perdor mediane te oreve te fundit."""
    vals = [float(x) for x in hist][-12:]
    vals = vals + [BASIS0] * max(0, 3 - len(vals))
    vs = sorted(vals)
    med = vs[len(vs) // 2] if len(vs) % 2 else (vs[len(vs) // 2 - 1] + vs[len(vs) // 2]) / 2
    mu = sum(vals) / len(vals)
    sd = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1))
    return med, max(25.0, sd)


ASK_LO, ASK_HI = 0.25, 0.85     # jashte ketij intervali mos u beso "avantazhit" (anesi e modelit ndaj bishtave)


def strength(edge, p=None, ask=None):
    if ask is not None and not (ASK_LO <= ask <= ASK_HI):
        return "pa avantazh"
    if p is not None and abs(p - 0.5) < 0.08:
        return "pa avantazh"          # modeli nuk ka pikepamje; "avantazhi" vjen vetem nga anesia e tregut
    if edge >= EDGE_MIN:
        return "FORTË"
    if edge >= 0.02:
        return "e dobët"
    return "pa avantazh"


def place_paper(st, slug, end, side, ask, edge, K, K_src, adj=0.0, strong=None):
    stake = min(STAKE, st["balance"])
    if stake < 0.5:
        return False
    st["pending"] = dict(slug=slug, end=end, side=side, ask=ask, stake=stake, edge=edge,
                         strong=(edge >= EDGE_MIN) if strong is None else strong, K=K, K_src=K_src, adj=adj)
    return True


def settle_paper(st, final_price):
    """Perafrim: TWAP-i i fundit nga Binance (minus korrigjimi)."""
    pd = st["pending"]
    final_price = final_price - (pd.get("adj", 0.0) if pd.get("K_src") == "meta" else 0.0)
    tr = _settle(st, final_price >= pd["K"], final_price)
    if pd.get("K_src") == "meta":
        tr["approx"] = True                         # do korrigjohet kur dalë K e ores tjeter nga Polymarket
    return tr


def recheck_trades(st, K_now, slug):
    """Nese nje baste u mbyll me perafrim, korrigjo-e me rezultatin e sakte (K i ores se re). True nese ndryshoi diçka."""
    changed = False
    for tr in st["trades"][-4:]:
        if tr.get("approx") and slug.endswith(str(tr["end"])):
            up = K_now >= tr["K"]
            won = (tr["side"] == "UP") == up
            if won != tr["won"]:
                st["balance"] -= tr["pnl"]
                pnl = tr["stake"] * (1.0 / tr["ask"] - 1.0) if won else -tr["stake"]
                st["balance"] += pnl
                tr.update(won=won, pnl=pnl, final=K_now)
            tr["approx"] = False
            changed = True
    return changed


def settle_exact(st, next_K):
    """E sakte: TWAP-i perfundimtar i kesaj ore = Price To Beat i ores tjeter (njesoj per Polymarket)."""
    return _settle(st, next_K >= st["pending"]["K"], next_K)


def _settle(st, up, final_price):
    pd = st["pending"]
    won = (pd["side"] == "UP") == up
    pnl = pd["stake"] * (1.0 / pd["ask"] - 1.0) if won else -pd["stake"]
    st["balance"] += pnl
    tr = dict(pd, final=final_price, won=won, pnl=pnl)
    st["trades"].append(tr)
    st["unreported"].append(tr)
    st["pending"] = None
    return tr


def final_price(end, ticks):
    """Mesatarja e cmimeve 60s te fundit te ores (TWAP i perafert); pa to, qiriu 1m i fundit i Binance."""
    rec = [p for (t, p) in ticks if end - 60 <= t <= end + 1]
    if len(rec) >= 3:
        return sum(rec) / len(rec)
    k = binance(f"/api/v3/klines?symbol=BTCUSDT&interval=1m&startTime={int((end - 60) * 1000)}&limit=1")
    return float(k[0][4]) if k else None


def stats_line(st):
    tr = st["trades"]
    if not tr:
        return "Simulimi sapo filloi."
    w = sum(t["won"] for t in tr)
    strong = [t for t in tr if t.get("strong")]
    sw = sum(t["won"] for t in strong)
    pnl = st["balance"] - START_BAL
    s = f"Simulimi: bilanci <b>${st['balance']:.2f}</b> ({pnl:+.2f}) | {w}/{len(tr)} fitore"
    if strong:
        s += f" | sinjale FORTË: {sw}/{len(strong)}"
    return s


def dir_stats(st):
    d = st.get("dirs", [])
    if not d:
        return ""
    w = sum(1 for x in d if x["won"])
    return f"Drejtimi i modelit (çdo orë): {w}/{len(d)} ({w * 100 // len(d)}%)"


def hourly_text(now, S, K, K_src, m_left, pk, st, placed, adj=0.0, basis_live=False,
                p_up=None, up_ask=None, dn_ask=None, early=False, minute_now=None, safe=False):
    from datetime import timedelta
    try:
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(now, ZoneInfo(TZ_NAME))
    except Exception:
        local = datetime.fromtimestamp(now, timezone(timedelta(hours=1)))
    edge, side, p, ask = pk
    if p_up is None:
        p_up = p if side == "UP" else 1.0 - p
    dirn = "UP" if p_up >= 0.5 else "DOWN"
    pdir = p_up if dirn == "UP" else 1.0 - p_up
    icon = "🟢" if dirn == "UP" else "🔴"
    sicon = "🟢" if side == "UP" else "🔴"
    stg = strength(edge, p, ask)
    head = f"🕐 <b>BTC Up/Down 1h</b> — {local.strftime('%H:%M')}"
    if safe and minute_now is not None:
        head = (f"✅ <b>BTC Up/Down 1h — SINJAL I SIGURT</b> (minuta {minute_now:.0f}) — {local.strftime('%H:%M')}")
    elif early and minute_now is not None:
        head = f"⚡ <b>BTC Up/Down 1h — sinjal i hershëm</b> (minuta {minute_now:.0f}) — {local.strftime('%H:%M')}"
    lines = [head,
             f"Drejtimi më i mundshëm: {icon} <b>{dirn}</b> (modeli {pdir * 100:.0f}%)"]
    if up_ask is not None and dn_ask is not None:
        lines.append(f"Tregu: UP {up_ask * 100:.0f}¢ / DOWN {dn_ask * 100:.0f}¢")
    if stg == "pa avantazh":
        lines.append("⚠️ Pa avantazh kundrejt tregut: drejtimi është vetëm prirja e modelit, jo vlerë.")
    else:
        lines.append(f"Vlerë kundrejt tregut: {sicon} <b>{side}</b> @{ask * 100:.0f}¢, "
                     f"avantazh {edge * 100:+.0f}¢ ({stg})")
    lines.append(f"Çmimi (Binance): <code>{S:,.0f}</code>"
                 + (f" ≈ Chainlink <code>{S - adj:,.0f}</code>" if K_src in ("meta", "cl") and adj else "")
                 + f" | niveli (K): <code>{K:,.2f}</code> "
                 f"({ {'meta': 'Polymarket', 'cl': 'Chainlink live'}.get(K_src, 'përafrim Binance') }) | mbeten {m_left:.0f} min")
    if K_src in ("meta", "cl") and adj:
        lines.append(f"Diferenca Binance−Chainlink: {adj:+.0f}$ ({'matur live' if basis_live else 'vlerësim nga orët e kaluara'})")
    if not placed and st.get("pending") is None:
        lines.append("Simulim: nuk hyra këtë orë (pa avantazh)")
    if placed:
        lines.append(f"Simulim: hyra ${st['pending']['stake']:.2f} në {side} @{ask:.2f}")
    for t in st["unreported"][-3:]:
        lines.append(f"Ora e kaluar: {t['side']} @{t['ask']:.2f} → {'✅ FITOI' if t['won'] else '❌ HUMBI'} "
                     f"{t['pnl']:+.2f}$")
    ds = dir_stats(st)
    if ds:
        lines.append(ds)
    lines.append(stats_line(st))
    lines.append("<i>Vetëm simulim, jo këshillë tregtimi. Çmimi vjen nga Binance, jo Chainlink.</i>")
    return "\n".join(lines)


def selfcheck(client, feed=None):
    """Kontroll i shpejte ne fillim; rezultati shkon ne Telegram."""
    out = []
    if feed is not None:
        for _ in range(12):                      # pritje deri ~6s per mesazhin e pare
            if feed.latest("twap", 60) or feed.latest("cl", 60):
                break
            time.sleep(0.5)
        lt, lc = feed.latest("twap", 60), feed.latest("cl", 60)
        out.append("Chainlink live: " + (
            f"OK (TWAP {lt[1]:,.2f}" + (f", spot {lc[1]:,.2f}" if lc else "") + ")" if (lt or lc)
            else f"nuk u lidh ({feed.err or 'pa te dhena'}) - perdor vleresimin"))
    try:
        out.append(f"Binance: OK ({spot():,.0f})")
    except Exception as e:
        out.append(f"Binance: GABIM ({type(e).__name__})")
    try:
        ws = window_start(time.time())
        m = Market(client, f"{SLUG_BASE}-{ws}")
        ok = m.load()
        ub, ua, db, da = m.books() if ok else (None,) * 4
        out.append(f"Polymarket: {'OK' if ok else 'treg i pagjetur'} | Price To Beat: "
                   f"{m.K if m.K else 'nuk u gjet (do perdor perafrim Binance)'} | Up ask: {ua}")
    except Exception as e:
        out.append(f"Polymarket: GABIM ({type(e).__name__})")
    return "\n".join(out)


# ------------------------------------------------------------------ cikli kryesor
def run():
    try:
        from keep_alive import keep_alive      # vetem ne Replit
        keep_alive(port=8765)
    except Exception:
        pass
    client = PolyHttp(timeout=4)
    started = time.time()
    run_for = float(os.environ.get("RUN_MINUTES", "0")) * 60
    st = load_paper()
    feed = None
    if USE_FEED:
        feed = ChainFeed()
        feed.start()
    live_samples, last_live_ts = deque(maxlen=200), None
    max_conf = {}
    telegram("🤖 <b>BTC Up/Down 1h</b> boti filloi (vetem sinjale + simulim, pa para).\n" + selfcheck(client, feed)
             + (f"\nSinjal vetem kur modeli eshte >= {SAFE_CONF*100:.0f}% i sigurt (minuta 1-{SAFE_UNTIL:.0f}); "
               f"nese s'arrihet, ora kalon pa sinjal. " if SAFE_CONF < 1.0 else
               f"\nMesazhi vjen çdo orë ne minuten {SIGNAL_MIN:.0f}, ose me heret (⚡) kur modeli eshte >= {EARLY_CONF*100:.0f}% i sigurt. ")
            + stats_line(st))
    market, ticks = None, deque()
    alerted, last_min, sigma_cache = set(), -1, None
    own_open, own_valid = {}, {}      # {window_start: cmimi i pare i ores}, a u pa brenda 20s nga fillimi
    basis_done = set()

    while True:
        t0 = time.time()
        if run_for and t0 - started >= run_for:
            print("RUN_MINUTES mbaroi - po ndalem.")
            return
        try:
            now = time.time()
            ws = window_start(now)
            end = ws + HOUR
            if market is None or market.slug != f"{SLUG_BASE}-{ws}":
                market = Market(client, f"{SLUG_BASE}-{ws}")
                alerted = set()
                if not market.load():
                    print("treg i pagjetur, provoj perseri...")
                    market = None
                    time.sleep(10)
                    continue
            S = spot()
            ticks.append((now, S))
            while ticks and ticks[0][0] < now - 110:
                ticks.popleft()
            lb = live_basis_sample(feed, ticks, now)
            lt = feed.latest("twap", 15.0) if feed else None
            if lb is not None and lt and lt[0] != last_live_ts:
                last_live_ts = lt[0]
                live_samples.append((now, lb))
            if ws not in own_open:
                own_open[ws], own_valid[ws] = S, (now - ws < 20)
            if market.K_src != "meta" and now - market.last_meta_try >= 30:
                market.last_meta_try = now
                try:
                    market.raw_event = client.get_event_by_slug(market.slug)
                    k = find_key(market.raw_event, "priceToBeat")
                    if k:
                        market.K, market.K_src = k, "meta"
                except Exception:
                    pass
            if market.K is None:
                kcl = feed.at(ws, 15.0) if feed else None
                if kcl:
                    market.K, market.K_src = kcl, "cl"
                elif now - ws < 20:
                    market.K, market.K_src = own_open[ws], "own"
                else:
                    market.K, market.K_src = (hour_open_binance(ws) or own_open[ws]), "binance"

            if (market.K_src == "meta" and ws not in basis_done and own_valid.get(ws)
                    and abs(own_open[ws] - market.K) < 400):
                basis_done.add(ws)
                st["basis"] = (st.get("basis", []) + [round(own_open[ws] - market.K, 2)])[-24:]
                save_paper(st)
            basis, basis_sd = basis_estimate(st.get("basis", []))
            live = live_basis_estimate(live_samples, now)
            if live:
                basis, basis_sd = live                                 # diference e matur live (Chainlink)
            chain_k = market.K_src in ("meta", "cl")
            adj = basis if chain_k else 0.0                            # korrigjo vetem kur K vjen nga Chainlink/Polymarket
            extra = basis_sd if chain_k else 0.0

            minute = int(now // 60)
            if minute != last_min or sigma_cache is None:
                kl = klines_1m()
                s = sigma_from_closes([float(k[4]) for k in kl[:-1]])
                sigma_cache = max(s if s else SIGMA_FLOOR, SIGMA_FLOOR)
            m_left = (end - now) / 60.0
            known = None
            if m_left < 1.0:
                recent = [p for (t, p) in ticks if t >= end - 60]
                known = sum(recent) / len(recent) if recent else None
            p = prob_up(S - adj, market.K, sigma_cache * S, m_left,
                        None if known is None else known - adj, extra)
            ub, ua, db, da = market.books()
            pd = st["pending"]
            if market.K_src == "meta":                       # kur del K nga Polymarket, ngrite K-ne e bastit/drejtimit te ores aktuale
                if pd and pd.get("K_src") != "meta" and market.slug.endswith(str(pd["end"] - 3600)):
                    pd["K"], pd["K_src"], pd["adj"] = market.K, "meta", basis
                    save_paper(st)
                for d0 in st.get("dirq", []):
                    if d0.get("K") is None and market.slug.endswith(str(d0["end"] - 3600)):
                        d0["K"] = market.K
                        save_paper(st)
                if recheck_trades(st, market.K, market.slug):
                    save_paper(st)
            if pd and now >= pd["end"] + 3:                 # mbyll tregtimin e simuluar te ores se kaluar
                try:
                    if (market.K_src == "meta" and pd.get("K_src") == "meta"
                            and market.slug.endswith(str(pd["end"]))):
                        settle_exact(st, market.K)          # rezultati i sakte (K i ores se re)
                        save_paper(st)
                    elif now >= pd["end"] + (600 if WAIT_META else max(0, SIGNAL_MIN * 60 - 10)) or pd.get("K_src") != "meta":
                        fp = final_price(pd["end"], ticks)  # perafrim nese K i ri nuk del
                        if fp is not None:
                            settle_paper(st, fp)
                            save_paper(st)
                except Exception as e:
                    print(f"[settle] {type(e).__name__}: {e}")
            for dp in list(st.get("dirq", [])):
                if (dp.get("K") is not None and now >= dp["end"] + 3 and market.K_src == "meta"
                        and market.slug.endswith(str(dp["end"]))):
                    st.setdefault("dirs", []).append(
                        {"end": dp["end"], "side": dp["side"], "won": (market.K >= dp["K"]) == (dp["side"] == "UP")})
                    st["dirs"] = st["dirs"][-500:]
                    st["dirq"].remove(dp)
                    save_paper(st)
                elif now >= dp["end"] + 900:
                    st["dirq"].remove(dp)                   # K i ri nuk doli - hidhe
            wait_meta = WAIT_META and market.K_src != "meta" and now - ws < (SIGNAL_MIN + 5) * 60   # prit deri 5 min per K nga Polymarket
            conf_now = max(p, 1.0 - p)
            el = now - ws
            safe_mode = SAFE_CONF < 1.0
            early = (not safe_mode and el < SIGNAL_MIN * 60 and el >= EARLY_FROM * 60 and conf_now >= EARLY_CONF)
            safe_hit = safe_mode and EARLY_FROM * 60 <= el <= SAFE_UNTIL * 60 and conf_now >= SAFE_CONF
            if safe_mode and el <= SAFE_UNTIL * 60 + 10:
                max_conf[market.slug] = max(max_conf.get(market.slug, 0.0), conf_now)
            if safe_mode and st["last_sent"] != market.slug and el > SAFE_UNTIL * 60:
                st["last_sent"] = market.slug               # ora kaloi pa sinjal te sigurt
                if NOTE_NONE and m_left >= 5:
                    try:
                        from zoneinfo import ZoneInfo
                        hm = datetime.fromtimestamp(ws, ZoneInfo(TZ_NAME)).strftime("%H:%M")
                    except Exception:
                        hm = datetime.fromtimestamp(ws, timezone.utc).strftime("%H:%M UTC")
                    telegram(f"⏸ BTC Up/Down 1h — {hm}: pa sinjal të sigurt "
                             f"(siguria maksimale në {SAFE_UNTIL:.0f} min: {max_conf.get(market.slug, 0) * 100:.0f}%, "
                             f"duhej ≥{SAFE_CONF * 100:.0f}%). " + dir_stats(st))
                save_paper(st)
                git_sync("log")                              # ruaj regjistrin edhe kur s'ka pasur sinjal
            if (st["last_sent"] != market.slug and m_left >= 10
                    and ((not safe_mode and not wait_meta and el >= SIGNAL_MIN * 60) or early or safe_hit)):
                pk = pick_side(p, ua, da)
                if pk:
                    has_view = strength(pk[0], pk[2], pk[3]) != "pa avantazh"
                    placed = (SIM_ALL or has_view) and st["pending"] is None and place_paper(
                        st, market.slug, end, pk[1], pk[3], pk[0], market.K, market.K_src, adj,
                        strong=has_view and pk[0] >= EDGE_MIN)
                    if telegram(hourly_text(now, S, market.K, market.K_src, m_left, pk, st, placed, adj,
                                            basis_live=bool(live), p_up=p, up_ask=ua, dn_ask=da,
                                            early=early or safe_hit, minute_now=(now - ws) / 60.0, safe=safe_hit)):
                        st["last_sent"] = market.slug
                        # kujto drejtimin per ta vleresuar ne fund te ores (K meta vendoset kur del nga Polymarket)
                        st.setdefault("dirq", []).append({"end": end, "K": market.K if market.K_src == "meta" else None,
                                                          "side": "UP" if p >= 0.5 else "DOWN"})
                        st["unreported"] = []
                        save_paper(st)
                        git_sync("log")
                    elif placed:
                        st["pending"] = None                # mesazhi deshtoi - provo perseri
            side, edge, ask = decide(p, ua, da, m_left) if ALERTS else (None, 0.0, None)
            sig_txt = ""
            if side and side not in alerted:
                alerted.add(side)
                sig_txt = f"{side}@{ask:.2f}"
                telegram(
                    f"{'🟢' if side == 'UP' else '🔴'} <b>BTC 1h: {side}</b> (sinjal modeli)\n"
                    f"Cmimi: <code>{S:,.0f}</code> | niveli (K): <code>{market.K:,.2f}</code> ({market.K_src})\n"
                    f"Minuta te mbetura: {m_left:.0f}\n"
                    f"Modeli: {p * 100 if side == 'UP' else (1 - p) * 100:.0f}% | tregu: {ask * 100:.0f}¢ "
                    f"| avantazh: {edge * 100:.0f}¢\n"
                    f"<i>Provë, jo keshille tregtimi. Cmimi vjen nga Binance, jo Chainlink.</i>")
            if minute != last_min:
                last_min = minute
                log_row(dict(utc=datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M"),
                             slug=market.slug, K=market.K, K_src=market.K_src, S=f"{S:.2f}",
                             m_left=f"{m_left:.1f}", sigma_min=f"{sigma_cache:.6f}", p_up=f"{p:.4f}",
                             up_bid=ub, up_ask=ua, dn_bid=db, dn_ask=da, signal=sig_txt,
                             cl_twap="" if not lt else f"{lt[1]:.2f}",
                             basis_live="" if not live else f"{live[0]:.1f}",
                             cl_K="" if not feed or feed.at(ws, 15.0) is None else f"{feed.at(ws, 15.0):.2f}"))
        except KeyboardInterrupt:
            print("U ndal.")
            return
        except Exception as e:
            print(f"[gabim] {type(e).__name__}: {e}")
        time.sleep(max(0.5, TICK - (time.time() - t0)))


if __name__ == "__main__":
    probe() if len(sys.argv) > 1 and sys.argv[1] == "probe" else run()
