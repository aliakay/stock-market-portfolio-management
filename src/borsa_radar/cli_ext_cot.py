"""CLI: `borsa-radar cot [--json] [--no-fetch]` — CFTC positions of large speculators in eight futures."""

from __future__ import annotations


def cmd_cot(a) -> int:
    from . import context
    from .collectors import cot
    from .util import tr_n
    r = cot.run(fetch_new=not a.no_fetch)
    if a.json:
        print(context.dumps(r))
        return 0
    print(cot.headline(r))
    for v in r["contracts"]:
        print(f"  {v['contract']:<4} {v['day']}  net {tr_n(v['net'], 0):>10}  hafta {tr_n(v['chg_1w'], 0, True):>9}  COT Index {tr_n(v['index'], 0):>3}{'  YÖN DEĞİŞTİ' if v['turned'] else ''}")
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    print(r["note"])
    return 0


def register(sub) -> None:
    p = sub.add_parser("cot", help="CFTC COT: büyük spekülatörlerin net pozisyonu, haftalık değişim, 3 yıllık COT Index")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-fetch", action="store_true", help="yalnız kayıtlı veriyle")
    p.set_defaults(fn=cmd_cot)
