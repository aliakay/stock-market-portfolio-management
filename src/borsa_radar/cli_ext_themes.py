"""CLI: `borsa-radar themes [--json]` (theme baskets) and `borsa-radar ai-chain [--json]` (AI supply chain board)."""

from __future__ import annotations


def cmd_themes(a) -> int:
    from . import context, themes
    from .util import tr_n
    r = themes.run(fetch=not a.no_fetch)
    if a.json:
        print(context.dumps(r or {"empty": True, "missing": ["fiyat verisi yok"]}))
        return 0
    if not r:
        print("Fiyat verisi yok.")
        return 0
    print(f"T={r['as_of']} · {themes.headline(r)}")
    for i in r["themes"]:
        v = i["returns"]
        print(f"  {i['name'][:38]:<38} 1G {tr_n(v['1d'], 1, True):>6}  1H {tr_n(v['1w'], 1, True):>6}  1A {tr_n(v['1m'], 1, True):>6}  YTD {tr_n(v['ytd'], 1, True):>7}  200G üstü %{tr_n(i['above_200d_pct'], 0):>3}  "
              + (i["quadrant"] or "—") + (f" (önce {i['prev_quadrant']})" if i["quadrant"] != i["prev_quadrant"] else ""))
    for e in r["portfolio"]["themes"]:
        print(f"  portföy %{tr_n(e['weight_pct'], 1):>5} {e['name']}: {', '.join(e['symbols'])}")
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    return 0


def cmd_chain(a) -> int:
    from . import ai_chain, context, prices, themes
    from .util import tr_n
    if not a.no_fetch:
        prices.refresh(themes.symbols())
    r = ai_chain.run()
    if a.json:
        print(context.dumps(r or {"empty": True, "missing": ["fiyat verisi yok"]}))
        return 0
    if not r:
        print("Fiyat verisi yok.")
        return 0
    print(f"T={r['as_of']} · {ai_chain.headline(r)}")
    for x in r["links"]:
        own = ", ".join(f"{s} %{tr_n(w, 1)}" for s, w in x["held"].items())
        print(f"  {x['name']:<24} skor {tr_n(x['score'], 0):>3}  1A {tr_n(x['ret_1m'], 1, True):>6}  1Y {tr_n(x['ret_1y'], 0, True):>5}  not +{x['ratings']['up']}/-{x['ratings']['down']}" + (f"  portföy: {own}" if own else ""))
    print("Eksik: " + "; ".join(r["missing"]))
    print(r["note"])
    return 0


def register(sub) -> None:
    for name, fn, text in (("themes", cmd_themes, "26 tema sepeti: getiri, 200 gün üstü oran, kadran, portföyün tema dağılımı"), ("ai-chain", cmd_chain, "yapay zekâ zinciri: 8 halkanın skoru ve portföyün yeri")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--json", action="store_true")
        p.add_argument("--no-fetch", action="store_true", help="yalnız kayıtlı fiyatlarla")
        p.set_defaults(fn=fn)
