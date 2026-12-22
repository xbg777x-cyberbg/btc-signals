#!/usr/bin/env python3
"""Skaner: gjen wallet-e me performance te mire nga leaderboard-i publik i Polymarket (vetem lexim, pa celesa).
Rendit sipas 'win rate' REALISTE (humbesit pa redeem numerohen si humbje), nxjerr jashte market-maker-at
(blejne te dyja anet) dhe ata qe tregtojne shuma gjigante. Dergon top-in ne Telegram.
Mjedisi: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SCAN_PERIOD (week|month|all), SCAN_TOP (250 per liste), MIN_PNL (0), SCAN_DAYS (30),
         MIN_MARKETS (30), MAX_AVG_USD (300), MAX_BOTH (0.25), SHOW (8)."""
import os, sys, time, html, csv
from collections import defaultdict
os.environ.setdefault("WALLET", "0x" + "0" * 40)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wallet_tracker as wt

PERIOD = os.environ.get("SCAN_PERIOD", "month")
TOP = int(os.environ.get("SCAN_TOP", "250"))
MIN_PNL = float(os.environ.get("MIN_PNL", "0"))          # fitimi minimal real (pesimist); vendose -1e9 per ta çaktivizuar
DAYS = int(os.environ.get("SCAN_DAYS", "30"))
MIN_MARKETS = int(os.environ.get("MIN_MARKETS", "30"))
MAX_AVG = float(os.environ.get("MAX_AVG_USD", "300"))
MAX_BOTH = float(os.environ.get("MAX_BOTH", "0.25"))
SHOW = int(os.environ.get("SHOW", "10"))


def get(url):
    for k in range(4):
        try:
            return wt.http_json(url, timeout=20)
        except RuntimeError as e:
            if ("HTTP 429" in str(e) or "HTTP 503" in str(e)) and k < 3:
                time.sleep(3 * (k + 1)); continue
            raise


def leaderboard(period, top, sort_by="PNL"):
    out, cur = [], None
    while len(out) < top:
        q = f"limit={min(top, 1000)}&time_period={period}&sort_by={sort_by}&category=overall" if not cur else f"cursor={cur}"
        d = get(f"{wt.API}/v2/leaderboard?{q}")
        out += d.get("data") or []
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not cur:
            break
    return out[:top]


def history(w, start, pages=3):
    out, cur = [], None
    for _ in range(pages):
        rows, cur = wt.fetch_page(w, limit=1000, cursor=cur, start=start)
        out += rows
        if not cur or not rows:
            break
    return out


def analyse(rows, now):
    s = wt.compute_stats(rows, now)
    sides = defaultdict(set)
    for r in rows:
        if r.get("type") == "TRADE" and r.get("side") == "BUY":
            sides[r.get("conditionId") or r.get("slug")].add(r.get("outcome"))
    both = sum(1 for v in sides.values() if len(v) > 1) / max(len(sides), 1)
    denom = s["closed"] + s["stale_n"]                      # humbesit e heshtur numerohen si humbje
    s["real_wr"] = s["wins"] / denom if denom else None
    s["denom"] = denom
    s["both"] = both
    return s


def run():
    now = int(time.time())
    wt.telegram("🔎 Skaneri filloi. Do zgjasë rreth 10–30 minuta; rezultati vjen këtu.")
    seen, board = set(), []
    for per in dict.fromkeys([PERIOD, "week"]):                 # kandidatet: me fitim + me volum, 2 periudha
        for sb in ("PNL", "VOLUME"):
            try:
                for e in leaderboard(per, TOP, sb):
                    u = str(e.get("user_id") or "").lower()
                    if u not in seen:
                        seen.add(u); board.append(e)
            except Exception as ex:
                print(f"  leaderboard {per}/{sb}: {str(ex)[:80]}")
    print(f"Kandidate: {len(board)} wallet-e unike", flush=True)
    if not board:
        wt.telegram("⚠️ Skaneri: nuk u lexua leaderboard-i (shiko gabimin te Actions → Wallet scan).")
        sys.exit("leaderboard bosh")
    res = []
    for i, e in enumerate(board):
        w = str(e.get("user_id") or "").lower()
        if not wt.ADDR_RE.match(w):
            continue
        try:
            rows = history(w, now - DAYS * 86400)
        except Exception as ex:
            print(f"  {w[:8]} gabim {str(ex)[:60]}"); continue
        if i % 25 == 0:
            print(f"  {i}/{len(board)}", flush=True)
        s = analyse(rows, now)
        s.update(w=w, name=e.get("user_name") or "", lb_pnl=e.get("pnl"))
        res.append(s)
        time.sleep(0.25)
    ok = [s for s in res if s["denom"] >= MIN_MARKETS and s["real_wr"] is not None and s["both"] <= MAX_BOTH
          and (s["avg_buy_usd"] or 1e9) <= MAX_AVG and s["pessimistic"] >= MIN_PNL and s["last"] and now - s["last"] < 2 * 86400]
    ok.sort(key=lambda s: (s["real_wr"], s["pessimistic"]), reverse=True)
    with open("scan_result.csv", "w", newline="", encoding="utf-8") as f:
        cw = csv.writer(f)
        cw.writerow(["wallet", "emri", "tregje", "win_rate_real", "pnl_pesimist", "roi", "mesatarja_buy_usd", "te_dyja_anet", "cmimi_mes"])
        for s in ok:
            cw.writerow([s["w"], s["name"], s["denom"], f"{s['real_wr']:.3f}", f"{s['pessimistic']:.0f}",
                         f"{(s['roi'] or 0):.3f}", f"{s['avg_buy_usd'] or 0:.0f}", f"{s['both']:.2f}", f"{s['avg_buy_price'] or 0:.2f}"])
    L = [f"🔎 <b>Skaneri: wallet-e kandidate</b> (renditur sipas WIN RATE, {len(board)} kandidatë, {DAYS} ditët e fundit)",
         f"Analizuar {len(res)} | kaluan filtrat {len(ok)} (≥{MIN_MARKETS} tregje, jo market-maker, aktiv, fitim real ≥ ${MIN_PNL:,.0f})", ""]
    if not ok:
        L.append("Asnjë wallet nuk kaloi filtrat. Provo SCAN_PERIOD=week ose ul MIN_MARKETS.")
    for s in ok[:SHOW]:
        L.append(f"<code>{s['w']}</code>" + (f" ({html.escape(s['name'])})" if s["name"] else ""))
        L.append(f"  win rate real {s['real_wr']*100:.0f}% në {s['denom']} tregje | fitim ${s['pessimistic']:,.0f} | "
                 f"mes. ${s['avg_buy_usd'] or 0:,.0f}/blerje | çmim mes. {s['avg_buy_price'] or 0:.2f} | dy anët {s['both']*100:.0f}%")
    L += ["", "⚠️ Win rate i lartë ≠ fitim: nëse blen shpesh me çmim 0.80+, duhet ta fitojë 80%+ vetëm për të dalë në zero.",
          "Para se ta ndjekësh: vëre 1-2 ditë me tracker dhe krahaso çmimin e tij me 'Tani (ask)'."]
    wt.telegram("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    try:
        run()
    except SystemExit:
        raise
    except Exception as ex:
        wt.telegram(f"⚠️ Skaneri dështoi: {html.escape(type(ex).__name__ + ': ' + str(ex)[:200])}")
        raise
