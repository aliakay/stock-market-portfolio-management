"""CLI: `borsa-radar haber-ozet [--json]` — last 24 hours of position news and the track record of the news label."""

from __future__ import annotations


def cmd_haber(a) -> int:
    from . import context, news_digest as nd
    from .util import tr_n
    r = nd.run() | {"calibration": nd.calibration()}
    if a.json:
        print(context.dumps(r))
        return 0
    print(nd.headline(r))
    for x in r["top"]:
        print(f"  [{x['importance']}] {x['label']:<8} {', '.join(x['symbols'])}: {x['title']}" + (f"\n      {x['summary']}" if x["summary"] else ""))
    for s, c in r["by_symbol"].items():
        print(f"  {s:<6} +{c['bullish']} ={c['karisik']} -{c['bearish']}" + (f"  (önemli olumsuz {c['important_bearish']})" if c["important_bearish"] else ""))
    print("Etiket isabeti (+1 gün, bağımsız hisse-günleri):")
    for k, v in r["calibration"]["labels"].items():
        ci = v["ci95"]
        print(f"  {k:<8} %{tr_n(v['hit_pct'], 1)}  n={v['n']}  %95 aralık {tr_n(ci[0], 0)}-{tr_n(ci[1], 0)}  taban %{tr_n(v['base_rate_pct'], 1)}  → {nd.VERDICT_TR[v['verdict']]}" if ci else f"  {k:<8} gözlem yok")
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    return 0


def register(sub) -> None:
    p = sub.add_parser("haber-ozet", help="son 24 saatin pozisyon haberleri ve haber etiketinin isabet sicili")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_haber)
