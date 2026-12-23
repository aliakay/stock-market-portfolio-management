"""CLI: `borsa-radar macro [--json] [--no-fetch]` — macro panels, surprises, upcoming releases."""

from __future__ import annotations


def cmd_macro(a) -> int:
    from . import context, macro_dash
    from .util import tr_n
    n = macro_dash.num
    r = macro_dash.run(fetch=not a.no_fetch)
    if a.json:
        print(context.dumps(r))
        return 0
    for p in r["panels"]:
        print(f"[{p['signal'] or 'doğrulanamadı'}] {p['name']}")
        for i in p["series"]:
            print(f"    {i['name']:<38} {n(i['value'])} {i['unit']}  (1 hafta {n(i['chg_1w'], 2, True)} · 3 ay {n(i['chg_3m'], 2, True)} · 1 yıl {n(i['chg_1y'], 2, True)}"
                  f" · yüzdelik {tr_n(i['pct_10y'], 0)})  {i['day'] or ''}")
    for u in r["upcoming"]:
        print(f"{u['at']}  {u['name']}")
        for s in u["scenarios"]:
            print(f"    {s['if']}: {s['meaning']}")
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    return 0


def register(sub) -> None:
    p = sub.add_parser("macro", help="makro pano: 8 panel, sürpriz veriler, yaklaşan veri senaryoları")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-fetch", action="store_true", help="yalnız kayıtlı veriyle")
    p.set_defaults(fn=cmd_macro)
