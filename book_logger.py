#!/usr/bin/env python3
"""Regjistrues çmimesh per tregjet Up/Down 5-minutëshe te Polymarket (BTC, ETH, SOL, XRP, DOGE, BNB, HYPE).
VETEM LEXIM: nuk blen asgje, pa çelesa. Çdo POLL_SEC sekonda ruan libri (bid/ask + madhesia) per Up dhe Down te
dritares aktuale (dhe te asaj qe vjen, 45s para hapjes), bashke me cmimin spot nga Binance. Pas mbylljes ruan fituesin.
Rreshti ruhet kur libri ndryshon, ose te pakten çdo 60s (pra kur s.ka rresht, libri mbetet si ne rreshtin e fundit).
Skedare: book_log_YYYY-MM-DD.csv (nje per dite, UTC) dhe book_results.csv.
Mjedisi: ASSETS, POLL_SEC=10, RUN_MINUTES, GIT_SYNC=1, TELEGRAM_BOT_TOKEN/CHAT_ID."""
import os, sys, time, json, csv, glob, subprocess, urllib.request, urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
BINANCE = "https://api.binance.com/api/v3/ticker/price"
ASSETS = [a.strip().lower() for a in os.environ.get("ASSETS", "btc,eth,sol,xrp,doge,bnb,hype").split(",") if a.strip()]
WIN = int(os.environ.get("WINDOW_SEC", "300"))
SUFFIX = os.environ.get("MARKET_SUFFIX", "updown-5m")
POLL_SEC = float(os.environ.get("POLL_SEC", "10"))
KEEPALIVE = float(os.environ.get("KEEPALIVE_SEC", "60"))
HERE = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.environ.get("BOOK_DIR", HERE)
RES = os.path.join(LOGDIR, "book_results.csv")
COLS = ["utc", "ts", "asset", "slug", "sec", "up_bid", "up_bid_sz", "up_ask", "up_ask_sz", "dn_bid", "dn_bid_sz", "dn_ask", "dn_ask_sz", "spot"]
UA = {"User-Agent": "Mozilla/5.0 (compatible; book-logger/2.0)", "Accept": "application/json"}


def http_json(url, timeout=6):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode())


def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=10).read()
    except Exception as e:
        print(f"[telegram] {type(e).__name__}")


def as_list(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


_mk = {}


def market(slug):
    c = _mk.get(slug)
    if c and c[0] != "retry":
        return c
    if c and time.time() < c[1]:
        return None
    try:
        d = http_json(f"{GAMMA}/markets?slug={urllib.parse.quote(slug)}&limit=1")
        m = d[0] if isinstance(d, list) and d else None
        outs, ids = (as_list(m.get("outcomes")), as_list(m.get("clobTokenIds"))) if m else ([], [])
        t = {str(o).lower(): str(i) for o, i in zip(outs, ids)}
        up, dn = t.get("up") or t.get("yes"), t.get("down") or t.get("no")
        if up and dn:
            _mk[slug] = (up, dn)
            return _mk[slug]
    except Exception as e:
        print(f"[gamma] {slug}: {type(e).__name__}")
    _mk[slug] = ("retry", time.time() + 5)
    return None


def top(book):
    def best(levels, f):
        ls = [(float(x["price"]), float(x.get("size", 0))) for x in (levels or []) if x.get("price") not in (None, "")]
        return f(ls, key=lambda z: z[0]) if ls else (None, None)
    b, a = best(book.get("bids"), max), best(book.get("asks"), min)
    return b[0], b[1], a[0], a[1]


def get_book(tok):
    return top(http_json(f"{CLOB}/book?token_id={urllib.parse.quote(tok)}"))


_bad_spot = set()


def spots():
    """Cmimet spot nga Binance (X+USDT); nese nje simbol s'ekziston (p.sh. HYPE) e heqim pergjithmone."""
    out = {}
    for a in ASSETS:
        if a in _bad_spot:
            continue
        try:
            out[a] = float(http_json(f"{BINANCE}?symbol={a.upper()}USDT", 3)["price"])
        except Exception as e:
            if "400" in str(e):
                _bad_spot.add(a)
    return out


def fetch_one(pool, asset, start, now):          # pool = baseni i librave (i ndare nga ai i detyrave: ndryshe bllokim)
    slug = f"{asset}-{SUFFIX}-{start}"
    m = market(slug)
    if not m:
        return None
    try:
        fu, fd = pool.submit(get_book, m[0]), pool.submit(get_book, m[1])
        up, dn = fu.result(timeout=20), fd.result(timeout=20)
    except Exception as e:
        print(f"[book] {slug}: {type(e).__name__}")
        return None
    return slug, now - start, up, dn


def winner(asset, start):
    slug = f"{asset}-{SUFFIX}-{start}"
    d = http_json(f"{GAMMA}/markets?slug={urllib.parse.quote(slug)}&limit=1")
    m = d[0] if isinstance(d, list) and d else None
    if not m:
        return None
    for o, p in zip(as_list(m.get("outcomes")), as_list(m.get("outcomePrices"))):
        try:
            if float(p) >= 0.99:
                return str(o)
        except ValueError:
            pass
    return None


def logfile(ts):
    return os.path.join(LOGDIR, "book_log_" + datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") + ".csv")


def append(path, cols, rows):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerows(rows)


def git_sync(msg="book log"):
    if os.environ.get("GIT_SYNC") != "1":
        return
    try:
        for f in glob.glob(os.path.join(LOGDIR, "book_log_*.csv")) + [RES]:
            if os.path.exists(f):
                subprocess.run(["git", "add", f], cwd=HERE, timeout=30, check=False)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=HERE, timeout=30).returncode != 0:
            subprocess.run(["git", "commit", "-q", "-m", msg], cwd=HERE, timeout=30, check=True)
            subprocess.run(["git", "pull", "--rebase", "-q"], cwd=HERE, timeout=60, check=False)
            subprocess.run(["git", "push", "-q"], cwd=HERE, timeout=60, check=True)
    except Exception as e:
        print(f"[git] {type(e).__name__}")


def flush(rows):
    by = {}
    for r in rows:
        by.setdefault(logfile(r[1]), []).append(r)
    for p, rs in by.items():
        append(p, COLS, rs)
    rows.clear()


def run():
    started, run_for = time.time(), float(os.environ.get("RUN_MINUTES", "0")) * 60
    st = dict(pool=ThreadPoolExecutor(16), outer=ThreadPoolExecutor(16), pending=[], done=set(), rows=[], last={}, ok=0, warned=False,
              announced=bool(glob.glob(os.path.join(LOGDIR, "book_log_*.csv"))), last_sync=time.time())
    try:
        loop(started, run_for, st)
    finally:
        flush(st["rows"])
        git_sync()


def loop(started, run_for, st):
    pool, outer, pending, rows, last = st["pool"], st["outer"], st["pending"], st["rows"], st["last"]
    first = {}
    while True:
        t0 = time.time()
        cur = int(t0 // WIN) * WIN
        starts = [cur] + ([cur + WIN] if t0 - cur > WIN - 45 else [])
        sp = spots()
        jobs = [(a, s, outer.submit(fetch_one, pool, a, s, t0)) for a in ASSETS for s in starts]
        for a, s, j in jobs:
            try:
                r = j.result(timeout=45)
            except Exception as e:
                print(f"[job] {a}: {type(e).__name__}"); continue
            if not r:
                continue
            slug, sec, up, dn = r
            vals = (*up, *dn)
            prev = last.get(slug)
            if prev is None or prev[0] != vals or t0 - prev[1] >= KEEPALIVE:
                last[slug] = (vals, t0)
                utc = datetime.fromtimestamp(t0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                rows.append([utc, int(t0), a, slug, round(sec, 1), *vals, sp.get(a, "")])
            st["ok"] += 1
            if (a, s) not in pending and (a, s) not in st["done"]:
                pending.append((a, s))
            if not st["announced"] and s == cur:
                first[a] = (up, dn)
        if not st["announced"] and first:
            st["announced"] = True
            f = lambda x: "–" if x is None else f"{x:g}"
            lines = [f"{a.upper()}: Up {f(u[0])}/{f(u[2])} | Down {f(d[0])}/{f(d[2])}" for a, (u, d) in first.items()]
            telegram("🤖 Regjistruesi i çmimeve filloi (vetëm lexim, pa tregtim). Çmimet tani (bid/ask):\n" + "\n".join(lines)
                     + "\n(Pak para mbylljes së dritares njëra anë del afër 0.999 dhe tjetra pa ofertë: normale.)")
        if not st["ok"] and not st["warned"] and time.time() - started > 240:
            st["warned"] = True
            telegram("⚠️ Regjistruesi i çmimeve: pas 4 minutash nuk u lexua asnjë libër (shiko Actions → Book logger).")
        for a, s in list(pending):
            if t0 > s + WIN + 75:
                try:
                    w = winner(a, s)
                except Exception as e:
                    print(f"[res] {type(e).__name__}"); w = None
                if w:
                    append(RES, ["utc", "asset", "start", "slug", "winner"],
                           [[datetime.fromtimestamp(s + WIN, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), a, s, f"{a}-{SUFFIX}-{s}", w]])
                    pending.remove((a, s)); st["done"].add((a, s))
                elif t0 > s + WIN + 3600:
                    pending.remove((a, s))
        if len(last) > 200:                                        # pastro gjendjen e vjeter
            for k in [k for k, v in last.items() if t0 - v[1] > 900]:
                del last[k]
        if len(rows) >= 200 or (rows and t0 - st["last_sync"] > 60):
            flush(rows)
        if time.time() - st["last_sync"] > 300:
            st["last_sync"] = time.time(); flush(rows); git_sync()
        if run_for and time.time() - started > run_for:
            print("RUN_MINUTES mbaroi."); return
        time.sleep(max(0.5, POLL_SEC - (time.time() - t0)))


if __name__ == "__main__":
    run()
