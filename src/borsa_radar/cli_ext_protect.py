"""CLI: `borsa-radar protect [--json] [--no-options]` — market risk, portfolio fragility, cost of index protection."""

from __future__ import annotations


def cmd_protect(a) -> int:
    from . import context, protect
    r = protect.run(with_options=not a.no_options)
    if a.json:
        print(context.dumps(r or {"empty": True, "note": "Açık pozisyon yok."}))
        return 0
    if not r:
        print("Açık pozisyon yok.")
        return 0
    print(f"T={r['as_of']} · {protect.headline(r)}")
    for x in r["loss_if_qqq"] or []:
        print(f"  QQQ %{x['qqq_pct']}: {x['usd']:,}$ (%{x['pct']})")
    for ix, h in r["hedges"].items():
        print(f"{ix} {h['expiry']} {h['strike']:g} put @ {h['put_price']}$")
        for o in h["options"]:
            print(f"  %{o['cover_pct']}: " + (f"{o['contracts']} kontrat (tam karşılığı {o['contracts_exact']}) · {o['cost_usd']:,}$ (%{o['cost_pct']})" if o["feasible"]
                                          else f"kurulamaz (tam karşılığı {o['contracts_exact']} kontrat)"))
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    print(r["note"])
    return 0


def register(sub) -> None:
    p = sub.add_parser("protect", help="koruma hesabı: piyasa riski, kırılganlık, QQQ/SPY put maliyeti (emir değil)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-options", action="store_true", help="opsiyon fiyatlarını çekme")
    p.set_defaults(fn=cmd_protect)
