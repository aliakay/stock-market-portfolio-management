"""CLI: `borsa-radar skor [--json]` — the scoreboard: portfolios, lab strategies and setups against SPY and against their own tests."""

from __future__ import annotations


def cmd_skor(a) -> int:
    from . import context, scoreboard as sb
    from .i18n import _tr
    from .util import tr_n
    r = sb.run()
    if a.json:
        print(context.dumps(r))
        return 0
    pct = lambda v, sign=True: "—" if v is None else "%" + tr_n(v, 1, sign)  # noqa: E731
    for g, title in (("portfolios", "Portföyler"), ("lab", "Strateji laboratuvarı"), ("setups", "Setup'lar (R)")):
        print(title)
        for x in r["groups"][g]:
            avg = "—" if x["avg_return"] is None else tr_n(x["avg_return"], 2, True) + ("R" if x["unit"] == "R" else "%")
            print(f"  {x['name']:<26} {x['record']:<8} {x['start'] or '—':<10}  n={x['n']:<5} kazanan {pct(x['win_pct'], False):<6} ort {avg:<8} toplam {pct(x['total_pct']):<8} SPY {pct(x['spy_pct']):<8}"
                  f" fark {pct(x['diff_pct']):<8} en büyük düşüş {pct(x['max_drawdown_pct'])}")
    print("Canlı / test")
    for h in r["health"]:
        print(f"  {h['name']:<26} {_tr(sb.HEALTH_TR[h['status']]) if h['status'] else 'test yok':<15} canlı {pct(h['live_win_pct'], False)} (n={h['live_n']}), test {pct(h['test_win_pct'], False)} (n={h['test_n']})")
    for m in r["missing"]:
        print("Eksik: " + m)
    return 0


def register(sub) -> None:
    p = sub.add_parser("skor", help="skor tablosu: portföyler, laboratuvar ve setup'lar; SPY'ye ve kendi testlerine göre")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_skor)
