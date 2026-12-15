"""Analizon hourly_log.csv: a e kalon modeli tregun?  python analyze_hourly.py [hourly_log.csv]
Rezultati i ores = (K i ores se ardhshme >= K i kesaj ore), sepse TWAP-i i fundit = TWAP-i i fillimit te ores tjeter.
Perdoren vetem oret ku te dyja K-te vijne nga Polymarket (K_src = meta)."""
import csv, sys, math
from collections import defaultdict

path = sys.argv[1] if len(sys.argv) > 1 else "hourly_log.csv"
rows = list(csv.DictReader(open(path, encoding="utf-8")))
byslug = defaultdict(list)
for r in rows:
    byslug[r["slug"]].append(r)
ts = lambda s: int(s.rsplit("-", 1)[1])
slugs = sorted(byslug, key=ts)
K = {s: float(byslug[s][-1]["K"]) for s in slugs if byslug[s][-1]["K_src"] == "meta"}
outcome = {s: (K[n] >= K[s]) for s, n in zip(slugs, slugs[1:])
           if ts(n) == ts(s) + 3600 and s in K and n in K}
f = lambda x: float(x) if x not in ("", "None", None) else None

print(f"orë me rezultat të njohur: {len(outcome)}")
if len(outcome) < 20:
    print("Shumë pak orë për një përfundim (duhen disa qindra). Lëre botin të punojë.")

# 1) Brier: modeli kundrejt tregut (mid i Up) ne disa minuta te mbetura
print("\nBrier (me i vogel = me mire)  |  modeli  vs  tregu(mid)")
for lo, hi in ((40, 50), (25, 35), (10, 20), (3, 8)):
    bm = bk = n = 0
    for s, o in outcome.items():
        cand = [r for r in byslug[s] if lo <= float(r["m_left"]) <= hi and f(r["up_bid"]) and f(r["up_ask"])]
        if not cand:
            continue
        r = cand[len(cand) // 2]
        mid = (f(r["up_bid"]) + f(r["up_ask"])) / 2
        bm += (float(r["p_up"]) - o) ** 2
        bk += (mid - o) ** 2
        n += 1
    if n:
        print(f"  {lo:>2}-{hi:<2} min mbetur  n={n:<4}  modeli {bm / n:.4f}   tregu {bk / n:.4f}")

# 2) PnL letre i sinjaleve ($1 per sinjal, pa komisione dhe pa efekt cmimi)
pnl = []
for s, o in outcome.items():
    seen = set()
    for r in byslug[s]:
        if r["signal"]:
            side, ask = r["signal"].split("@")
            if side in seen:
                continue
            seen.add(side)
            ask = float(ask)
            win = (side == "UP") == o
            pnl.append((1 / ask - 1) if win else -1.0)
print(f"\nsinjale: {len(pnl)}   fitore: {sum(p > 0 for p in pnl)}   PnL letre per $1: {sum(pnl):+.2f}"
      f"   mesatare: {sum(pnl) / len(pnl):+.3f}" if pnl else "\nasnjë sinjal ende")
print("Kujdes: pa komisione, pa lëvizje të çmimit nga blerja jote. Duhen qindra sinjale para se të besohet.")
