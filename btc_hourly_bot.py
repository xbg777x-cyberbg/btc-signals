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
import csv
import subprocess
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
SIGNAL_MIN = float(os.environ.get("SIGNAL_MIN", "5"))    # minuta e ores kur dergohet mesazhi
STAKE = float(os.environ.get("STAKE", "5"))               # $ virtuale per ore (simulim)
START_BAL = float(os.environ.get("START_BAL", "100"))     # bilanci fillestar virtual
ALERTS = os.environ.get("ALERTS", "0") == "1"             # sinjale shtese brenda ores (default: fikur)
TZ_NAME = os.environ.get("TZ_NAME", "Europe/Belgrade")
BASIS0 = float(os.environ.get("BASIS0", "60"))            # diferenca fillestare Binance - Chainlink ($)
SIM_ALL = os.environ.get("SIM_ALL", "0") == "1"           # 1 = simulo edhe kur nuk ka avantazh
PAPER_FILE = os.environ.get("PAPER_FILE") or os.path.join(HERE, "paper.json")
LOG_FILE = os.environ.get("LOG_FILE") or os.path.join(HERE, "hourly_log.csv")
LOG_COLS = ["utc", "slug", "K", "K_src", "S", "m_left", "sigma_min", "p_up",
            "up_bid", "up_ask", "dn_bid", "dn_ask", "signal"]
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


def log_row(row):
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_COLS)
        w.writerow([row.get(c, "") for c in LOG_COLS])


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
    return _settle(st, final_price >= pd["K"], final_price)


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


def hourly_text(now, S, K, K_src, m_left, pk, st, placed, adj=0.0):
    from datetime import timedelta
    try:
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(now, ZoneInfo(TZ_NAME))
    except Exception:
        local = datetime.fromtimestamp(now, timezone(timedelta(hours=1)))
    edge, side, p, ask = pk
    icon = "🟢" if side == "UP" else "🔴"
    lines = [f"🕐 <b>BTC Up/Down 1h</b> — {local.strftime('%H:%M')}",
             f"Rekomandim: {icon} <b>{side}</b> ({strength(edge, p, ask)})",
             f"Modeli: {p * 100:.0f}% | tregu: {ask * 100:.0f}¢ | avantazh: {edge * 100:+.0f}¢",
             f"Çmimi (Binance): <code>{S:,.0f}</code>"
             + (f" ≈ Chainlink <code>{S - adj:,.0f}</code>" if K_src == "meta" and adj else "")
             + f" | niveli (K): <code>{K:,.2f}</code> "
             f"({'Polymarket' if K_src == 'meta' else 'përafrim Binance'}) | mbeten {m_left:.0f} min"]
    if strength(edge, p, ask) == "pa avantazh":
        lines.append("⚠️ Modeli nuk ka pikëpamje të qartë; mos e merr si sinjal.")
    if not placed and st.get("pending") is None:
        lines.append("Simulim: nuk hyra këtë orë (pa avantazh)")
    if placed:
        lines.append(f"Simulim: hyra ${st['pending']['stake']:.2f} në {side} @{ask:.2f}")
    for t in st["unreported"][-3:]:
        lines.append(f"Ora e kaluar: {t['side']} @{t['ask']:.2f} → {'✅ FITOI' if t['won'] else '❌ HUMBI'} "
                     f"{t['pnl']:+.2f}$")
    lines.append(stats_line(st))
    lines.append("<i>Vetëm simulim, jo këshillë tregtimi. Çmimi vjen nga Binance, jo Chainlink.</i>")
    return "\n".join(lines)


def selfcheck(client):
    """Kontroll i shpejte ne fillim; rezultati shkon ne Telegram."""
    out = []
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
    telegram("🤖 <b>BTC Up/Down 1h</b> boti filloi (vetem sinjale + simulim, pa para).\n" + selfcheck(client)
             + f"\nMesazhi vjen çdo orë ne minuten {SIGNAL_MIN:.0f}. " + stats_line(st))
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
            while ticks and ticks[0][0] < now - 70:
                ticks.popleft()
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
                if now - ws < 20:
                    market.K, market.K_src = own_open[ws], "own"
                else:
                    market.K, market.K_src = (hour_open_binance(ws) or own_open[ws]), "binance"

            if (market.K_src == "meta" and ws not in basis_done and own_valid.get(ws)
                    and abs(own_open[ws] - market.K) < 400):
                basis_done.add(ws)
                st["basis"] = (st.get("basis", []) + [round(own_open[ws] - market.K, 2)])[-24:]
                save_paper(st)
            basis, basis_sd = basis_estimate(st.get("basis", []))
            adj = basis if market.K_src == "meta" else 0.0         # korrigjo vetem kur K vjen nga Polymarket
            extra = basis_sd if market.K_src == "meta" else 0.0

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
            if pd and now >= pd["end"] + 3:                 # mbyll tregtimin e simuluar te ores se kaluar
                try:
                    if (market.K_src == "meta" and pd.get("K_src") == "meta"
                            and market.slug.endswith(str(pd["end"]))):
                        settle_exact(st, market.K)          # rezultati i sakte (K i ores se re)
                        save_paper(st)
                    elif now >= pd["end"] + 600 or pd.get("K_src") != "meta":
                        fp = final_price(pd["end"], ticks)  # perafrim nese K i ri nuk del
                        if fp is not None:
                            settle_paper(st, fp)
                            save_paper(st)
                except Exception as e:
                    print(f"[settle] {type(e).__name__}: {e}")
            wait_meta = market.K_src != "meta" and now - ws < (SIGNAL_MIN + 5) * 60   # prit deri 5 min per K nga Polymarket
            if st["last_sent"] != market.slug and now - ws >= SIGNAL_MIN * 60 and m_left >= 10 and not wait_meta:
                pk = pick_side(p, ua, da)
                if pk:
                    has_view = strength(pk[0], pk[2], pk[3]) != "pa avantazh"
                    placed = (SIM_ALL or has_view) and st["pending"] is None and place_paper(
                        st, market.slug, end, pk[1], pk[3], pk[0], market.K, market.K_src, adj,
                        strong=has_view and pk[0] >= EDGE_MIN)
                    if telegram(hourly_text(now, S, market.K, market.K_src, m_left, pk, st, placed, adj)):
                        st["last_sent"] = market.slug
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
                             up_bid=ub, up_ask=ua, dn_bid=db, dn_ask=da, signal=sig_txt))
        except KeyboardInterrupt:
            print("U ndal.")
            return
        except Exception as e:
            print(f"[gabim] {type(e).__name__}: {e}")
        time.sleep(max(0.5, TICK - (time.time() - t0)))


if __name__ == "__main__":
    probe() if len(sys.argv) > 1 and sys.argv[1] == "probe" else run()
