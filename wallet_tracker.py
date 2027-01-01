#!/usr/bin/env python3
"""Polymarket Wallet Tracker - monitoron aktivitetin PUBLIK te nje adrese dhe dergon njoftim ne Telegram.

* Vetem monitorim + regjistrim. Asnje tregtim automatik, asnje celes privat, asnje API key.
* Burimi: Polymarket Data API publike (GET /v2/activity?user=0x...), pa autentikim.
* Pa paketa shtese (vetem stdlib).

Mjedisi:  WALLET (adresa 0x...), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (sekrete),
          POLL_SEC=30, RUN_MINUTES=0 (0 = pa fund), MIN_USD=0, MAX_ALERTS=8, GIT_SYNC=0/1, TZ_NAME.
Perdorim:  python wallet_tracker.py          (cikli)
           python wallet_tracker.py stats    (vetem statistikat historike, shtypen ne ekran)
"""
import csv
import html
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, defaultdict
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
def parse_wallets(txt):
    """'Emri=0x..., 0x...' -> [(adresa, emri)]; pranon presje, rreshta te rinj, pikepresje."""
    out = []
    for part in re.split(r"[,;\n]+", txt or ""):
        part = part.strip()
        if not part:
            continue
        label, _, addr = part.rpartition("=")
        out.append((addr.strip().lower(), label.strip()))
    return out


WALLETS = parse_wallets(os.environ.get("WALLETS") or os.environ.get("WALLET", ""))
WALLET = WALLETS[0][0] if WALLETS else ""
LABELS = {a: n for a, n in WALLETS}
API = os.environ.get("DATA_API", "https://data-api.polymarket.com")
CLOB = os.environ.get("CLOB_API", "https://clob.polymarket.com")
POLL_SEC = float(os.environ.get("POLL_SEC", "30"))
MIN_USD = float(os.environ.get("MIN_USD", "0"))
MAX_ALERTS = int(os.environ.get("MAX_ALERTS", "30"))
TZ_NAME = os.environ.get("TZ_NAME", "Europe/Belgrade")
STATE_FILE = os.environ.get("WALLET_STATE", os.path.join(HERE, "wallet_state.json"))
LOG_FILE = os.environ.get("WALLET_LOG", os.path.join(HERE, "wallet_log.csv"))
STATS_EVERY_H = float(os.environ.get("STATS_EVERY_H", "24"))
ALERT_ONLY = os.environ.get("ALERT_ONLY", "BUY").strip().upper()   # BUY | BUY,SELL | BUY,SELL,REDEEM | ALL
TYPES = "TRADE,REDEEM,SPLIT,MERGE"
LOG_COLS = ["utc", "ts", "type", "side", "outcome", "price", "size", "usdc", "title", "slug", "conditionId", "txHash", "wallet"]
ADDR_RE = re.compile(r"^0x[0-9a-f]{40}$")


# ------------------------------------------------------------------ rrjeti
def http_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; wallet-tracker/1.0)",
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(300).decode("utf-8", "replace").replace("\n", " ")
        except Exception:
            body = ""
        raise RuntimeError(f"HTTP {e.code}: {body}") from None


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[Telegram] mungojne sekretet - mesazhi nuk u dergua:\n" + text)
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=10).read()
        return True
    except Exception as e:
        print(f"[Telegram] deshtoi: {getattr(e, 'code', type(e).__name__)}")   # kurre mos shfaq URL-ne (permban token-in)
        return False


_variant = [0]


_RENAME = {"condition_id": "conditionId", "usdc_size": "usdcSize", "transaction_hash": "transactionHash",
           "token_id": "asset", "proxy_wallet": "proxyWallet", "outcome_index": "outcomeIndex", "event_slug": "eventSlug"}


def norm_row(r):
    """API v2 kthen snake_case; pjesa tjeter e kodit pret emrat e vjeter (camelCase)."""
    if not isinstance(r, dict):
        return {}
    out = dict(r)
    for a, b in _RENAME.items():
        if a in out and b not in out:
            out[b] = out[a]
    return out


def fetch_page(wallet, limit=100, cursor=None, types=TYPES, sort="DESC", start=None):
    """Nje faqe nga Data API v2 (/v2/activity, paginim me cursor). Kthen (rreshtat, cursor_tjeter).
    Provon edhe forme me te thjeshte nese API refuzon ndonje parameter (HTTP 4xx) dhe kujton ate qe punon."""
    full = {"user": wallet, "limit": limit, "type": types, "sort_direction": sort}
    if start is not None:
        full["start"] = start
    variants = [full, {"user": wallet, "limit": limit, "type": types}, {"user": wallet, "limit": limit}]
    last = None
    for i in [_variant[0]] + [j for j in range(len(variants)) if j != _variant[0]]:
        q = dict(variants[i])
        if cursor:
            q["cursor"] = cursor
        try:
            d = http_json(f"{API}/v2/activity?" + urllib.parse.urlencode(q))
            _variant[0] = i
            if isinstance(d, list):
                return [norm_row(x) for x in d], None
            rows = [norm_row(x) for x in (d.get("data") or [])] if isinstance(d, dict) else []
            pg = (d.get("pagination") or {}) if isinstance(d, dict) else {}
            return rows, (pg.get("next_cursor") or None)
        except RuntimeError as e:
            last = e
            if not str(e).startswith("HTTP 4") or str(e).startswith("HTTP 429"):
                raise
    raise last


def fetch_activity(wallet, limit=100, **kw):
    return fetch_page(wallet, limit=limit, **kw)[0]


def fetch_history(wallet, max_pages=6):
    """Historiku i plote (deri 6 x 1000 rreshta) me cursor."""
    out, cur = [], None
    for _ in range(max_pages):
        rows, cur = fetch_page(wallet, limit=1000, cursor=cur, start=1)
        out += rows
        if not cur or not rows:
            break
    return out


def current_price(asset, side):
    """Cmimi aktual i tregut per kete token: ask nese ata bleu, bid nese shiti. None nese s'arrihet."""
    if not asset:
        return None
    try:
        book = http_json(f"{CLOB}/book?token_id={urllib.parse.quote(str(asset))}", timeout=5)
        if side == "BUY":
            asks = [float(x["price"]) for x in book.get("asks", [])]
            return min(asks) if asks else None
        bids = [float(x["price"]) for x in book.get("bids", [])]
        return max(bids) if bids else None
    except Exception:
        return None


# ------------------------------------------------------------------ ndihmese
def short(w):
    return f"{w[:6]}…{w[-4:]}"


def fnum(x, default=0.0):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def row_id(r):
    return "|".join(str(r.get(k, "")) for k in ("transactionHash", "asset", "side", "type", "timestamp", "size"))


def fmt_time(ts):
    dt = datetime.fromtimestamp(ts, timezone.utc)
    s = dt.strftime("%H:%M:%S UTC")
    try:
        from zoneinfo import ZoneInfo
        s += f" ({datetime.fromtimestamp(ts, ZoneInfo(TZ_NAME)).strftime('%H:%M')} {TZ_NAME.split('/')[-1]})"
    except Exception:
        pass
    return s


def category(title):
    t = (title or "").lower()
    if "up or down" in t and ("bitcoin" in t or "btc" in t):
        return "BTC Up/Down"
    if "up or down" in t:
        return "Crypto Up/Down (tjera)"
    return "Tjeter"


# ------------------------------------------------------------------ statistikat historike
def compute_stats(rows, now=None):
    """Statistika nga aktiviteti publik. Tregu 'i mbyllur' = ka REDEEM. Humbesit shpesh s'bejne redeem,
    ndaj kapitali ne tregje te vjetra pa mbyllje raportohet ne menyre te veçante."""
    now = now or time.time()
    mk = defaultdict(lambda: dict(buy=0.0, sell=0.0, redeem=0.0, has_redeem=False, last=0, title="", n_buy=0))
    n_trades = 0
    buy_prices, buy_sizes = [], []
    for r in rows:
        typ, side = r.get("type"), r.get("side")
        cid = r.get("conditionId") or r.get("slug") or r.get("title")
        m = mk[cid]
        m["title"] = r.get("title") or m["title"]
        m["last"] = max(m["last"], int(fnum(r.get("timestamp"))))
        usd = fnum(r.get("usdcSize"))
        if typ == "TRADE":
            n_trades += 1
            if side == "BUY":
                m["buy"] += usd
                m["n_buy"] += 1
                buy_prices.append(fnum(r.get("price")))
                buy_sizes.append(usd)
            elif side == "SELL":
                m["sell"] += usd
        elif typ == "REDEEM":
            m["redeem"] += usd
            m["has_redeem"] = True
        elif typ == "MERGE":
            m["sell"] += usd
    closed = {c: m for c, m in mk.items() if m["has_redeem"]}
    stale = {c: m for c, m in mk.items() if not m["has_redeem"] and m["buy"] > 0 and now - m["last"] > 48 * 3600
             and m["sell"] < 0.95 * m["buy"]}
    wins = sum(1 for m in closed.values() if m["sell"] + m["redeem"] - m["buy"] > 0)
    net = sum(m["sell"] + m["redeem"] - m["buy"] for m in closed.values())
    cost = sum(m["buy"] for m in closed.values())
    stale_cap = sum(m["buy"] - m["sell"] for m in stale.values())
    cats = defaultdict(lambda: [0, 0, 0.0, 0.0])          # mbyllur, fitore, pnl, kosto
    for m in closed.values():
        c = cats[category(m["title"])]
        pnl = m["sell"] + m["redeem"] - m["buy"]
        c[0] += 1; c[1] += pnl > 0; c[2] += pnl; c[3] += m["buy"]
    ts = [int(fnum(r.get("timestamp"))) for r in rows if r.get("timestamp")]
    return dict(rows=len(rows), trades=n_trades, markets=len(mk), closed=len(closed), wins=wins,
                win_rate=(wins / len(closed) if closed else None), net=net, cost=cost,
                roi=(net / cost if cost else None), stale_n=len(stale), stale_cap=stale_cap,
                pessimistic=net - max(stale_cap, 0.0),
                avg_buy_price=(sum(buy_prices) / len(buy_prices) if buy_prices else None),
                avg_buy_usd=(sum(buy_sizes) / len(buy_sizes) if buy_sizes else None),
                first=min(ts) if ts else None, last=max(ts) if ts else None, cats=dict(cats))


def stats_text(w, s):
    if not s["rows"]:
        return f"📊 Wallet <code>{short(w)}</code>: asnjë aktivitet i gjetur."
    days = max((s["last"] - s["first"]) / 86400, 1) if s["first"] else 0
    lines = [f"📊 <b>Analiza e wallet-it</b> <code>{short(w)}</code>",
             f"Periudha: {days:.0f} ditë | {s['trades']} tregti | {s['markets']} tregje | {s['closed']} të mbyllura"]
    if s["avg_buy_price"] is not None:
        lines.append(f"Blerja mesatare: çmim {s['avg_buy_price']:.2f}, ${s['avg_buy_usd']:,.0f} për blerje")
    if s["closed"]:
        lines.append(f"Win rate (tregje të mbyllura): {s['wins']}/{s['closed']} = {s['win_rate'] * 100:.0f}%")
        lines.append(f"PnL i mbyllur: <b>{s['net']:+,.0f}$</b> | ROI {s['roi'] * 100:+.1f}% (kosto ${s['cost']:,.0f})")
    if s["stale_n"]:
        lines.append(f"⚠️ {s['stale_n']} tregje të vjetra pa mbyllje (kapital ${s['stale_cap']:,.0f}). "
                     f"Nëse humbën, PnL real është rreth <b>{s['pessimistic']:+,.0f}$</b>.")
    for name, (n, w_, pnl, cost) in sorted(s["cats"].items(), key=lambda kv: -kv[1][0])[:4]:
        lines.append(f"• {name}: {n} tregje, {w_}/{n} fitore, PnL {pnl:+,.0f}$ (ROI {(pnl / cost * 100 if cost else 0):+.0f}%)")
    lines.append("<i>Win rate i lartë ≠ fitim. Provo PnL/ROI. Mostër e kufizuar; e kaluara nuk garanton të ardhmen. "
                 "Burimi: aktiviteti publik (maks. ~5500 rreshta).</i>")
    return "\n".join(lines)


# ------------------------------------------------------------------ sinjalet
def group_rows(rows):
    """Bashko fill-et e shumta te nje urdhri (e njejta tregu/ana/outcome/lloji) ne nje njoftim."""
    g = OrderedDict()
    for r in sorted(rows, key=lambda r: int(fnum(r.get("timestamp")))):
        k = (r.get("conditionId") or r.get("slug"), r.get("type"), r.get("side"), r.get("outcome"))
        e = g.setdefault(k, dict(rows=[], usd=0.0, size=0.0))
        e["rows"].append(r)
        e["usd"] += fnum(r.get("usdcSize"))
        e["size"] += fnum(r.get("size"))
    return list(g.values())


_WIN = re.compile(r"(\d{1,2}):(\d{2})\s*([AP]M)\s*-\s*(\d{1,2}):(\d{2})\s*([AP]M)", re.I)


def _mins(h, m, ap):
    return (int(h) % 12 + (12 if ap.upper() == "PM" else 0)) * 60 + int(m)


def market_kind(title):
    """Nga titulli nnxjerr afatin: '5 MIN', '15 MIN', '1 ORË', 'DITOR'... (None nese nuk njihet)."""
    t = str(title or "")
    m = _WIN.search(t)
    if m:
        d = (_mins(*m.group(4, 5, 6)) - _mins(*m.group(1, 2, 3))) % (24 * 60)
        if 0 < d < 60:
            return f"{d} MIN"
        if d % 60 == 0 and d:
            return f"{d // 60} ORË"
    if re.search(r"up or down", t, re.I):
        if re.search(r"\d{1,2}\s*[AP]M\s*ET", t, re.I):
            return "1 ORË"
        return "DITOR"
    return None


def money(x):
    return f"${x:,.2f}" if x < 10 else f"${x:,.0f}"


def alert_text(e, wallet, now=None, now_price=None, label=None):
    now = now or time.time()
    r0, r1 = e["rows"][0], e["rows"][-1]
    typ, side = r0.get("type"), r0.get("side")
    price = e["usd"] / e["size"] if e["size"] > 0 else fnum(r0.get("price"))
    ts = int(fnum(r0.get("timestamp")))
    L = ["🔔 <b>POLYMARKET WALLET ALERT</b>", "Aktivitet i ri",
         f"Market: {html.escape(str(r0.get('title') or r0.get('slug') or '?'))}"]
    kind = market_kind(r0.get("title"))
    if kind:
        L.insert(1, f"⏱ <b>{kind}</b>")
    if typ == "TRADE":
        L.append(f"Veprimi: <b>{side}</b> | Outcome: <b>{html.escape(str(r0.get('outcome') or '?'))}</b>")
        L.append(f"Çmimi: {price:.2f} | Vlera: {money(e['usd'])}" + (f" ({len(e['rows'])} fill)" if len(e["rows"]) > 1 else ""))
    elif typ == "REDEEM":
        L.append(f"Veprimi: REDEEM (mbyllje) | Outcome: {html.escape(str(r0.get('outcome') or '?'))}")
        L.append(f"Pagesa: ${e['usd']:,.2f}" + (" (humbje: 0$)" if e["usd"] == 0 else ""))
    else:
        L.append(f"Veprimi: {typ} | Vlera: ${e['usd']:,.0f}")
    who = f"<b>{html.escape(label)}</b> " if label else ""
    L.append(f"Wallet: {who}<code>{short(wallet)}</code>")
    L.append(f"Koha: {fmt_time(ts)} | vonesa {max(0, now - ts):.0f}s")
    if typ == "TRADE" and now_price is not None:
        if side == "BUY":
            L.append(f"Tani (ask): {now_price:.2f} ({(now_price - price) * 100:+.0f}¢ kundrejt çmimit të tyre)")
        else:
            L.append(f"Tani (bid): {now_price:.2f}")
    return "\n".join(L)


# ------------------------------------------------------------------ gjendja + regjistri
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        if "ws" in st:
            return st
        if st.get("wallet") and st.get("init"):                      # migrim nga formati i vjeter (nje wallet)
            return {"ws": {st["wallet"]: {"init": True, "seen": st.get("seen", []), "last_stats": st.get("last_stats", 0)}}}
    except (OSError, ValueError):
        pass
    return {"ws": {}}


def save_state(st):
    for ws in st["ws"].values():
        ws["seen"] = ws["seen"][-4000:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)


def _ensure_log_header():
    """Nese regjistri ka header te vjeter (pa kolonen 'wallet'), e ndryshon vetem rreshtin e pare."""
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            lines = f.read().split("\n")
        if lines and lines[0] and lines[0].split(",") != LOG_COLS:
            lines[0] = ",".join(LOG_COLS)
            with open(LOG_FILE, "w", encoding="utf-8", newline="") as f:
                f.write("\n".join(lines))
    except OSError:
        pass


def log_rows(rows, wallet=""):
    new = not os.path.exists(LOG_FILE)
    if not new:
        _ensure_log_header()
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_COLS)
        for r in sorted(rows, key=lambda r: int(fnum(r.get("timestamp")))):
            ts = int(fnum(r.get("timestamp")))
            w.writerow([datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), ts, r.get("type", ""),
                        r.get("side", ""), r.get("outcome", ""), r.get("price", ""), r.get("size", ""),
                        r.get("usdcSize", ""), r.get("title", ""), r.get("slug", ""), r.get("conditionId", ""),
                        r.get("transactionHash", ""), wallet])


def git_sync(msg="wallet log"):
    if os.environ.get("GIT_SYNC") != "1":
        return
    try:
        for f in (LOG_FILE, STATE_FILE):
            if os.path.exists(f):
                subprocess.run(["git", "add", f], cwd=HERE, timeout=30, check=False)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=HERE, timeout=30).returncode != 0:
            subprocess.run(["git", "commit", "-q", "-m", msg], cwd=HERE, timeout=30, check=True)
            subprocess.run(["git", "pull", "--rebase", "-q"], cwd=HERE, timeout=60, check=False)
            subprocess.run(["git", "push", "-q"], cwd=HERE, timeout=60, check=True)
    except Exception as e:
        print(f"[git] {type(e).__name__}")


def wanted(g):
    """Cilat veprime dergohen ne Telegram (ALERT_ONLY=BUY: vetem blerje; ALL: gjithcka). Te gjitha ruhen ne CSV."""
    if ALERT_ONLY == "ALL":
        return True
    r0 = g["rows"][0]
    kind = "REDEEM" if r0.get("type") == "REDEEM" else (r0.get("side") if r0.get("type") == "TRADE" else r0.get("type"))
    return kind in ALERT_ONLY.split(",")


def new_rows(wallet, seen_set):
    """Rreshtat e rinj; ne rast shpërthimi (faqja e plote e re) kerko edhe faqet pas."""
    out, cur = [], None
    for _ in range(5):
        rows, cur = fetch_page(wallet, limit=100, cursor=cur)
        fresh = [r for r in rows if row_id(r) not in seen_set]
        out += fresh
        if len(fresh) < len(rows) or len(rows) < 100 or not cur:
            break
    return out


# ------------------------------------------------------------------ cikli
def tag(w):
    return LABELS.get(w) or short(w)


def run():
    bad = [a for a, _ in WALLETS if not ADDR_RE.match(a)]
    if not WALLETS or bad:
        sys.exit("WALLETS/WALLET mungon ose ka adrese te pavlefshme (duhet 0x + 40 karaktere hex): " + ", ".join(bad or ["(bosh)"]))
    started = time.time()
    run_for = float(os.environ.get("RUN_MINUTES", "0")) * 60
    st = load_state()
    seen = {}
    fails, warned, last_sync, dirty = 0, False, 0.0, False
    for wa, _ in WALLETS:
        ws = st["ws"].setdefault(wa, {"init": False, "seen": [], "last_stats": 0})
        if not ws["init"]:
            try:
                hist = fetch_history(wa)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"[:300]
                telegram(f"⚠️ Wallet Tracker: nuk u lexua historiku i {html.escape(tag(wa))} ({html.escape(msg)}).")
                sys.exit(f"Nuk u lexua historiku ({msg}).")
            ws["seen"] = [row_id(r) for r in hist]
            ws["init"], ws["last_stats"] = True, time.time()
            log_rows(hist, wa)
            telegram(f"🤖 <b>Wallet Tracker</b> filloi për <b>{html.escape(tag(wa))}</b> <code>{short(wa)}</code> (vetëm monitorim, pa tregtim).\n"
                     + stats_text(wa, compute_stats(hist)))
            save_state(st)
            git_sync("wallet init")
        seen[wa] = set(ws["seen"])
    while True:
        for wa, label in WALLETS:
            ws = st["ws"][wa]
            try:
                fresh = [r for r in new_rows(wa, seen[wa]) if row_id(r) not in seen[wa]]
                fails, warned = 0, False
                if fresh:
                    for r in fresh:
                        seen[wa].add(row_id(r))
                        ws["seen"].append(row_id(r))
                    log_rows(fresh, wa)
                    dirty = True
                    groups = [g for g in group_rows(fresh) if wanted(g) and g["usd"] >= MIN_USD]
                    now = time.time()
                    for g in groups[:MAX_ALERTS]:
                        r0 = g["rows"][0]
                        telegram(alert_text(g, wa, now, current_price(r0.get("asset"), r0.get("side"))
                                            if r0.get("type") == "TRADE" else None, label))
                    if len(groups) > MAX_ALERTS:
                        telegram(f"… dhe {len(groups) - MAX_ALERTS} veprime të tjera nga {html.escape(tag(wa))} (shiko wallet_log.csv).")
                    save_state(st)
                if STATS_EVERY_H > 0 and time.time() - ws["last_stats"] > STATS_EVERY_H * 3600:
                    ws["last_stats"] = time.time()
                    try:
                        telegram(f"<b>{html.escape(tag(wa))}</b>\n" + stats_text(wa, compute_stats(fetch_history(wa))))
                    except Exception as e:
                        print(f"[stats] {type(e).__name__}")
                    save_state(st)
            except Exception as e:
                fails += 1
                print(f"[poll] gabim {type(e).__name__}: {str(e)[:200]} ({fails})")
                if fails >= 10 and not warned:
                    warned = True
                    telegram(f"⚠️ Wallet Tracker: API nuk përgjigjet ({html.escape(str(e)[:120])}) prej {fails} provash.")
        if dirty and time.time() - last_sync > 120:
            git_sync()
            last_sync, dirty = time.time(), False
        if run_for and time.time() - started > run_for:
            git_sync()
            print("RUN_MINUTES mbaroi - po ndalem.")
            return
        time.sleep(min(POLL_SEC * (1 + min(fails, 6)), 300))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        if not ADDR_RE.match(WALLET):
            sys.exit("Vendos WALLET=0x…")
        for wa, _ in WALLETS:
            print(re.sub(r"<[^>]+>", "", stats_text(wa, compute_stats(fetch_history(wa)))))
    else:
        run()
