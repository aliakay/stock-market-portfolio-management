"""CLI: `borsa-radar report SYM [--json | --html] [--refresh] [--no-llm]`."""

from __future__ import annotations

import sys


def cmd_report(a) -> int:
    from . import context, deep_report as dr
    sym = a.symbol.upper()
    r = None if a.refresh else dr.latest(sym)
    if r is None:
        try:
            r = dr.build(sym, use_llm=not a.no_llm)
        except ValueError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return 1
    if a.json:
        print(context.dumps(r))
        return 0
    if a.html:
        from .web.routes_derin import standalone
        print(standalone(r))
        return 0
    s = r["strip"]
    print(f"{r['symbol']} · {r['name']} · T={r['as_of']} · {r['snapshot']['price']}$")
    if r["one_liner"]:
        print(r["one_liner"])
    print(f"CAN SLIM {s['canslim']} · senaryo bandı {s['scenario_band'] or '—'} · en büyük risk: {s['biggest_risk'] or '—'} · itiraz {s['red_team_count']}")
    for w in r["watch"]["board"]:
        print(f"  {w['status'] or 'doğrulanamadı':<14} {w['name']}: {w['value']}")
    if r["missing"]:
        print("Eksik: " + ", ".join(r["missing"]))
    return 0


def register(sub) -> None:
    p = sub.add_parser("report", help="derin rapor (kayıtlı olan; yoksa ya da --refresh ile yeniden yazar)")
    p.add_argument("symbol")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--html", action="store_true", help="tek dosyalık HTML'i standart çıktıya yaz")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--no-llm", action="store_true", help="yalnız sayılar, model yorumu yok")
    p.set_defaults(fn=cmd_report)
