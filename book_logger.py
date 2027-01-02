#!/usr/bin/env python3
"""Regjistrues çmimesh per tregjet BTC Up/Down 5-minutëshe te Polymarket. VETEM LEXIM: nuk blen asgje, pa çelesa.
Çdo POLL_SEC sekonda ruan libri (bid/ask + madhesia) per Up dhe Down te dritares aktuale (dhe te asaj qe vjen,
45s para hapjes), bashke me cmimin e BTC nga Binance. Pas mbylljes ruan edhe fituesin (book_results.csv).
Me kete mund te simulojme strategji (p.sh. blej te dyja anet) me cmime reale, pa para.
Mjedisi: POLL_SEC=10, RUN_MINUTES, GIT_SYNC=1, TELEGRAM_BOT_TOKEN/CHAT_ID (vetem nje mesazh kur fillon per here te pare)."""
import os, sys, time, json, csv, subprocess, urllib.request, urllib.parse, urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
BINANCE = "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"
SLUG_BASE = os.environ.get("SLUG_BASE", "btc-updown-5m")
WIN = int(os.environ.get("WINDOW_SEC", "300"))
POLL_SEC = float(os.environ.get("POLL_SEC", "10"))
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.environ.get("BOOK_LOG", os.path.join(HERE, "book_log.csv"))
RES = os.environ.get("BOOK_RESULTS", os.path.join(HERE, "book_results.csv"))
COLS = ["utc", "ts", "slug", "sec", "up_bid", "up_bid_sz", "up_ask", "up_ask_sz", "dn_bid", "dn_bid_sz", "dn_ask", "dn_ask_sz", "btc"]
UA = {"User-Agent": "Mozilla/5.0 (compatible; book-logger/1.0)", "Accept": "application/json"}


def http_json(url, timeout=6):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=10).read()
    except Exception as e:
        print(f"[telegram] {type(e).__name__}")           # kurrë nuk e printojmë token-in


def as_list(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


_mk = {}          # slug -> (up_token, dn_token) ose ("retry", koha)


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
    """(bid, madhesia, ask, madhesia) nga libri i CLOB."""
    def best(levels, f):
        ls = [(float(x["price"]), float(x.get("size", 0))) for x in (levels or []) if x.get("price") not in (None, "")]
        return f(ls, key=lambda z: z[0]) if ls else (None, None)
    b, a = best(book.get("bids"), max), best(book.get("asks"), min)
    return b[0], b[1], a[0], a[1]


def get_book(tok):
    return top(http_json(f"{CLOB}/book?token_id={urllib.parse.quote(tok)}"))


def btc():
    try:
        return float(http_json(BINANCE, 4)["price"])
    except Exception:
        return None


def row_for(start, now, pool):
    slug = f"{SLUG_BASE}-{start}"
    m = market(slug)
    if not m:
        return None
    f_up, f_dn = pool.submit(get_book, m[0]), pool.submit(get_book, m[1])
    try:
        up, dn = f_up.result(), f_dn.result()
    except Exception as e:
        print(f"[book] {slug}: {type(e).__name__}")
        return None
    return slug, now - start, up, dn


def winner(start):
    """Fituesi pas mbylljes nga Gamma (outcomePrices), ose None nese s'eshte vendosur."""
    slug = f"{SLUG_BASE}-{start}"
    d = http_json(f"{GAMMA}/markets?slug={urllib.parse.quote(slug)}&limit=1")
    m = d[0] if isinstance(d, list) and d else None
    if not m:
        return None
    outs, pr = as_list(m.get("outcomes")), as_list(m.get("outcomePrices"))
    for o, p in zip(outs, pr):
        try:
            if float(p) >= 0.99:
                return str(o)
        except ValueError:
            pass
    return None


def git_sync(msg="book log"):
    if os.environ.get("GIT_SYNC") != "1":
        return
    try:
        for f in (LOG, RES):
            if os.path.exists(f):
                subprocess.run(["git", "add", f], cwd=HERE, timeout=30, check=False)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=HERE, timeout=30).returncode != 0:
            subprocess.run(["git", "commit", "-q", "-m", msg], cwd=HERE, timeout=30, check=True)
            subprocess.run(["git", "pull", "--rebase", "-q"], cwd=HERE, timeout=60, check=False)
            subprocess.run(["git", "push", "-q"], cwd=HERE, timeout=60, check=True)
    except Exception as e:
        print(f"[git] {type(e).__name__}")


def append(path, cols, rows):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(cols)
        w.writerows(rows)


def run():
    started, run_for = time.time(), float(os.environ.get("RUN_MINUTES", "0")) * 60
    first_ever = not os.path.exists(LOG)
    pool = ThreadPoolExecutor(4)
    pending, done_res, rows, last_sync, ok_rows, warned, announced = [], set(), [], time.time(), 0, False, False
    try:
        loop(started, run_for, first_ever, pool, pending, done_res, rows, [last_sync, ok_rows, warned, announced])
    finally:
        if rows:
            append(LOG, COLS, rows)
        git_sync()


def loop(started, run_for, first_ever, pool, pending, done_res, rows, state):
    last_sync, ok_rows, warned, announced = state
    while True:
        t0 = time.time()
        cur = int(t0 // WIN) * WIN
        starts = [cur] + ([cur + WIN] if t0 - cur > WIN - 45 else [])
        spot = btc()
        for s in starts:
            r = row_for(s, t0, pool)
            if not r:
                continue
            slug, sec, up, dn = r
            utc = datetime.fromtimestamp(t0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            rows.append([utc, int(t0), slug, round(sec, 1), *up, *dn, spot if spot is not None else ""])
            ok_rows += 1
            if s not in pending and s not in done_res:
                pending.append(s)
            if first_ever and not announced:
                announced = True
                telegram(f"🤖 Regjistruesi i çmimeve filloi (vetëm lexim, pa tregtim). Shembull: Up bid/ask {up[0]}/{up[2]}, Down bid/ask {dn[0]}/{dn[2]}.")
        if not ok_rows and not warned and time.time() - started > 240:
            warned = True
            telegram("⚠️ Regjistruesi i çmimeve: pas 4 minutash nuk u lexua asnjë libër (shiko Actions → Book logger).")
        for s in list(pending):                                   # fituesit pas mbylljes
            if t0 > s + WIN + 75:
                try:
                    w = winner(s)
                except Exception as e:
                    print(f"[res] {type(e).__name__}"); w = None
                if w:
                    append(RES, ["utc", "start", "slug", "winner"], [[datetime.fromtimestamp(s + WIN, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), s, f"{SLUG_BASE}-{s}", w]])
                    pending.remove(s); done_res.add(s)
                elif t0 > s + WIN + 3600:
                    pending.remove(s)
        if rows and (len(rows) >= 30 or t0 - last_sync > 60):
            append(LOG, COLS, rows); rows.clear()
        if time.time() - last_sync > 300:
            last_sync = time.time(); git_sync()
        if run_for and time.time() - started > run_for:
            print("RUN_MINUTES mbaroi."); return
        time.sleep(max(0.5, POLL_SEC - (time.time() - t0)))


if __name__ == "__main__":
    run()
