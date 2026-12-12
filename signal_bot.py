"""Bot sinjalesh BTCUSDT -> Telegram.  VETEM SINJALE: nuk tregton, nuk ka çelës exchange.

Dy strategji (të njëjtat që i testuam në backtest):
  1) Trend ditor: BUY kur mbyllja > SMA50 dhe > SMA200; SELL kur mbyllja < SMA50.
  2) EMA pullback 1 orë: BUY kur EMA50 > EMA200 dhe RSI(14) < 30; dalja me stop 2 ATR,
     target 2 ATR ose pas 48 orësh.

Pa paketa shtesë (vetëm Python standard). Gjendja rikrijohet nga historiku i çmimeve në çdo
ekzekutim, pra nuk ruan asgjë. Ekzekutohet çdo orë nga GitHub Actions (shih signals.yml).

Variabla mjedisi: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TEST=1 (dërgon vetëm një mesazh statusi).
"""
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOLD, TP, SL, RSI_TH = 48, 2.0, 2.0, 30
HOUR, DAY = 3600, 86400


# ------------------------------------------------------------------ indikatorët
def ema(a, n):
    k, out, p = 2 / (n + 1), [], None
    for x in a:
        p = x if p is None else x * k + p * (1 - k)
        out.append(p)
    return out


def wilder(a, n):
    k, out, p = 1 / n, [], None
    for x in a:
        p = x if p is None else x * k + p * (1 - k)
        out.append(p)
    return out


def sma(a, n):
    out, s = [], 0.0
    for i, x in enumerate(a):
        s += x
        if i >= n:
            s -= a[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def rsi(c, n=14):
    up, dn = [0.0], [0.0]
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        up.append(max(d, 0.0))
        dn.append(max(-d, 0.0))
    u, d = wilder(up, n), wilder(dn, n)
    return [100.0 if d[i] == 0 else 100 - 100 / (1 + u[i] / d[i]) for i in range(len(c))]


def atr(cs, n=14):
    tr = []
    for i, x in enumerate(cs):
        if i == 0:
            tr.append(x["h"] - x["l"])
        else:
            pc = cs[i - 1]["c"]
            tr.append(max(x["h"] - x["l"], abs(x["h"] - pc), abs(x["l"] - pc)))
    return wilder(tr, n)


# ------------------------------------------------------------------ strategjitë
def daily_events(cl):
    """cl = vetëm qirinj ditorë të mbyllur. Kthen (ngjarjet, a_ka_pozicion)."""
    c = [x["c"] for x in cl]
    s50, s200 = sma(c, 50), sma(c, 200)
    pos, ev = False, []
    for i in range(len(cl)):
        if s200[i] is None:
            continue
        if pos and c[i] < s50[i]:
            ev.append(dict(i=i, side="SELL", price=c[i], reason="mbyllja ra nën SMA50"))
            pos = False
        elif not pos and c[i] > s200[i] and c[i] > s50[i]:
            ev.append(dict(i=i, side="BUY", price=c[i], reason="mbyllja mbi SMA50 dhe SMA200"))
            pos = True
    return ev, pos


def hourly_events(cl):
    """cl = vetëm qirinj orarë të mbyllur. Kthen (ngjarjet, pozicioni aktual ose None)."""
    c = [x["c"] for x in cl]
    e50, e200, r, a = ema(c, 50), ema(c, 200), rsi(c), atr(cl)
    pos, ev = None, []
    for i in range(len(cl)):
        if pos and i >= pos["entry_i"]:
            x, px, why = cl[i], None, None
            if x["l"] <= pos["stop"]:
                px, why = pos["stop"], "stop-loss"
            elif x["h"] >= pos["tgt"]:
                px, why = pos["tgt"], "target"
            elif i >= pos["deadline_i"]:
                px, why = x["c"], f"kaluan {HOLD} orë"
            if px is not None:
                ev.append(dict(i=i, side="SELL", price=px, reason=why))
                pos = None
        if pos is None and i >= 200 and e50[i] > e200[i] and r[i] < RSI_TH:
            e = cl[i + 1]["o"] if i + 1 < len(cl) else c[i]
            stop = e - SL * a[i]
            if stop > 0:
                pos = dict(entry=e, stop=stop, tgt=e + TP * a[i], entry_i=i + 1, deadline_i=i + 1 + HOLD)
                ev.append(dict(i=i, side="BUY", price=c[i], stop=stop, target=pos["tgt"],
                               reason=f"trend lart (EMA50>EMA200) dhe RSI {r[i]:.0f} < {RSI_TH}"))
    return ev, pos


# ------------------------------------------------------------------ të dhënat
def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "btc-signal-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _binance(interval):
    err = None
    for host in ("https://data-api.binance.vision", "https://api.binance.com"):
        try:
            rows = _get_json(f"{host}/api/v3/klines?symbol=BTCUSDT&interval={interval}&limit=1000")
            now = int(time.time() * 1000)
            return [dict(t=r[0], o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]),
                         closed=r[6] < now) for r in rows], "Binance"
        except Exception as e:  # Binance bllokon disa vende (p.sh. IP-të amerikane)
            err = e
    raise RuntimeError(f"Binance: {type(err).__name__}")


def _kraken(interval):
    iv = {"1h": 60, "1d": 1440}[interval]
    d = _get_json(f"https://api.kraken.com/0/public/OHLC?pair=XBTUSDT&interval={iv}")
    if d.get("error"):
        raise RuntimeError("Kraken: " + ",".join(d["error"]))
    key = [k for k in d["result"] if k != "last"][0]
    out = [dict(t=int(r[0]) * 1000, o=float(r[1]), h=float(r[2]), l=float(r[3]), c=float(r[4]), closed=True)
           for r in d["result"][key]]
    out[-1]["closed"] = False  # i fundit është ende i hapur
    return out, "Kraken"


def get_candles(interval):
    try:
        return _binance(interval)
    except Exception as e:
        print(f"Binance nuk u arrit ({e}); provoj Kraken.")
        return _kraken(interval)


# ------------------------------------------------------------------ Telegram
def send(token, chat, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=20).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Telegram ktheu HTTP {e.code}") from None  # pa URL (përmban token-in)
    except Exception as e:
        raise RuntimeError(f"Telegram: {type(e).__name__}") from None


NOTE = "<i>Sinjal informues, jo urdhër tregtie. Nuk garanton fitim.</i>"
money = lambda x: f"{x:,.0f}"
LATE_AFTER = 75 * 60      # mbi 75 min vonesë e shënojmë sinjalin si të vonuar
MAX_AGE_H, MAX_AGE_D = 6 * HOUR, 2 * DAY   # sinjale më të vjetra se kaq nuk dërgohen


def late(delay):
    if delay <= LATE_AFTER:
        return ""
    return (f"\n⚠️ <b>Sinjal i vonuar</b> (qiriu u mbyll para {delay / 3600:.1f} orësh). "
            f"Kontrollo çmimin aktual para se të veprosh.")


def fmt_daily(e, delay=0):
    why = html.escape(e["reason"])
    if e["side"] == "BUY":
        return (f"🟢 <b>BUY BTCUSDT</b> (trend ditor)\nÇmimi: <code>{money(e['price'])}</code>\n"
                f"Arsyeja: {why}\nDalja: kur një qiri ditor mbyllet nën SMA50.{late(delay)}\n{NOTE}")
    return (f"🔴 <b>SELL BTCUSDT</b> (trend ditor)\nÇmimi: <code>{money(e['price'])}</code>\n"
            f"Arsyeja: {why}{late(delay)}\n{NOTE}")


def fmt_hourly(e, delay=0):
    why = html.escape(e["reason"])
    if e["side"] == "BUY":
        return (f"🟢 <b>BUY BTCUSDT</b> (EMA pullback 1h)\nÇmimi: <code>{money(e['price'])}</code>\n"
                f"Stop: <code>{money(e['stop'])}</code> | Target: <code>{money(e['target'])}</code>\n"
                f"Arsyeja: {why}\nMax {HOLD} orë.{late(delay)}\n{NOTE}")
    return (f"🔴 <b>SELL BTCUSDT</b> (EMA pullback 1h)\nÇmimi: <code>{money(e['price'])}</code>\n"
            f"Arsyeja: {why}{late(delay)}\n{NOTE}")


def status_text(price, src, d_pos, h_pos):
    return (f"ℹ️ <b>Statusi i botit</b> ({src})\nBTCUSDT: <code>{money(price)}</code>\n"
            f"Trend ditor: {'në LONG' if d_pos else 'jashtë tregut'}\n"
            f"EMA 1h: {('në LONG, stop ' + money(h_pos['stop']) + ', target ' + money(h_pos['tgt'])) if h_pos else 'jashtë tregut'}\n"
            f"Të dyja tregtojnë rrallë; heshtja është normale.")


# ------------------------------------------------------------------ mesazhi çdo orë
def digest_text(now, h_cs, h_cl, d_cl, h_ev, d_ev, d_pos, h_pos, tzname="Europe/Belgrade"):
    price = h_cs[-1]["c"]
    hc, dc = [x["c"] for x in h_cl], [x["c"] for x in d_cl]
    r, e50, e200 = rsi(hc)[-1], ema(hc, 50)[-1], ema(hc, 200)[-1]
    s50, s200 = sma(dc, 50)[-1], sma(dc, 200)[-1]
    ch1 = price / hc[-1] - 1
    ch24 = price / hc[-24] - 1 if len(hc) >= 24 else 0.0
    if s50 is None or s200 is None:
        trend_d, dist = "pa të dhëna të mjaftueshme", ""
    else:
        if dc[-1] > s200 and dc[-1] > s50:
            trend_d = "lart"
        elif dc[-1] < s200 and dc[-1] < s50:
            trend_d = "poshtë"
        else:
            trend_d = "i përzier"
        dist = f" ({price / s200 - 1:+.0%} nga SMA200)"
    try:
        from zoneinfo import ZoneInfo
        local = now.astimezone(ZoneInfo(tzname))
    except Exception:
        local = now
    last_h = len(h_cl) - 1
    hits = [e for e in h_ev if e["i"] == last_h]
    if now.hour == 0:
        hits += [e for e in d_ev if e["i"] == len(d_cl) - 1]
    if hits:
        label = "🟢 BUY (shih mesazhin më sipër)" if hits[0]["side"] == "BUY" else "🔴 SELL (shih mesazhin më sipër)"
    else:
        label = "⚪ NUK KA SINJAL"
    dirn = "🟢 BUY" if price >= e50 else "🔴 SELL"
    why = "çmimi mbi EMA50 1h" if price >= e50 else "çmimi nën EMA50 1h"
    pos = []
    if d_pos:
        pos.append("ditor LONG")
    if h_pos:
        pos.append(f"1h LONG (stop {money(h_pos['stop'])}, target {money(h_pos['tgt'])})")
    return (f"🕐 <b>BTCUSDT {local:%H:%M}</b>\n"
            f"Çmimi: <code>{money(price)}</code> (1h {ch1:+.1%}, 24h {ch24:+.1%})\n"
            f"RSI 1h: {r:.0f} | trendi 1h: {'lart' if e50 > e200 else 'poshtë'}\n"
            f"Trendi ditor: {trend_d}{dist}\n"
            f"<b>Drejtimi i orës: {dirn}</b> ({why})\n"
            f"Sinjali i strategjisë: {label}\n"
            f"Pozicionet: {', '.join(pos) if pos else 'asnjë (jashtë tregut)'}\n"
            f"<i>Drejtimi i orës është vetëm tregues i thjeshtë, jo strategji e provuar. Jo këshillë tregtimi.</i>")


# ------------------------------------------------------------------ logjika kryesore
def collect_messages(now, h_cs, d_cs, src, test=False, digest=False, tzname="Europe/Belgrade", state=None):
    """Kthen (mesazhet, shënimet). `state` ndryshohet: ruan kohën e qirit të fundit të përpunuar,
    që sinjalet e humbura nga ekzekutimet e vonuara të dërgohen një herë (pa humbje, pa dublikata).
    Thirrësi e ruan `state` në disk vetëm pasi mesazhet u dërguan me sukses."""
    state = {} if state is None else state
    h_cl = [x for x in h_cs if x["closed"]]
    d_cl = [x for x in d_cs if x["closed"]]
    h_ev, h_pos = hourly_events(h_cl)
    d_ev, d_pos = daily_events(d_cl)
    price = h_cs[-1]["c"]
    if test:
        return [status_text(price, src, d_pos, h_pos)], []
    msgs, notes = [], []
    now_s = int(now.timestamp())
    h_last, d_last = h_cl[-1]["t"], d_cl[-1]["t"]
    if now_s - (h_last // 1000 + HOUR) > MAX_AGE_H:
        return [], ["të dhënat e fundit janë shumë të vjetra; asgjë nuk u dërgua dhe gjendja nuk ndryshoi"]

    if "h_t" not in state or "d_t" not in state:
        notes.append("hera e parë: gjendja u nis nga qirinjtë aktualë (sinjalet e vjetra nuk dërgohen)")
    else:
        for e in h_ev:
            t = h_cl[e["i"]]["t"]
            if t > state["h_t"]:
                age = now_s - (t // 1000 + HOUR)
                if age <= MAX_AGE_H:
                    msgs.append(fmt_hourly(e, age))
                else:
                    notes.append("një sinjal orar shumë i vjetër u anashkalua")
        for e in d_ev:
            t = d_cl[e["i"]]["t"]
            if t > state["d_t"]:
                age = now_s - (t // 1000 + DAY)
                if age <= MAX_AGE_D:
                    msgs.append(fmt_daily(e, age))
                else:
                    notes.append("një sinjal ditor shumë i vjetër u anashkalua")
    state["h_t"], state["d_t"] = h_last, d_last

    if digest:
        msgs.append(digest_text(now, h_cs, h_cl, d_cl, h_ev, d_ev, d_pos, h_pos, tzname))
    elif now.weekday() == 0 and now.hour == 8:
        msgs.append(status_text(price, src, d_pos, h_pos))
    return msgs, notes


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except Exception:
        return {}


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        sys.exit("Mungon TELEGRAM_BOT_TOKEN ose TELEGRAM_CHAT_ID (shtoji si Secrets në GitHub).")
    test = os.environ.get("TEST") == "1"
    state_path = os.environ.get("STATE_FILE", "state.json")
    state = load_state(state_path)
    h_cs, src = get_candles("1h")
    d_cs, _ = get_candles("1d")
    digest = os.environ.get("HOURLY", "1") != "0"   # çdo orë një mesazh; HOURLY=0 e fik
    msgs, notes = collect_messages(datetime.now(timezone.utc), h_cs, d_cs, src, test, digest,
                                   os.environ.get("TZ_NAME", "Europe/Belgrade"), state)
    for n in notes:
        print("Shënim:", n)
    for m in msgs:
        send(token, chat, m)          # nëse dështon, ndalon këtu dhe gjendja NUK ruhet
    if not test:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
    print(f"U dërguan {len(msgs)} mesazhe. Burimi: {src}.")


if __name__ == "__main__":
    main()
