"""CLI: `borsa-radar fairvalue [--json]` — valuation and trend board, week by week."""

from __future__ import annotations


def cmd_fairvalue(a) -> int:
    from . import context, fairvalue_board
    from .util import tr_n
    r = fairvalue_board.run()
    if a.json:
        print(context.dumps(r))
        return 0
    last = None
    for x in r["items"]:
        if x["quadrant"] != last:
            last = x["quadrant"]
            print(f"\n{x['quadrant_tr']}")
        chg = "" if x["upside_change"] is None else f"  hafta {tr_n(x['upside_change'], 1, True)} puan"
        print(f"  {x['symbol']:<6}{'*' if x['held'] else ' '} fiyat {tr_n(x['price']):>9}$  adil {tr_n(x['fair']):>9}$  %{tr_n(x['upside'], 1, True):<7} trend {tr_n(x['trend'], 0):>3}  güven {x['confidence']}{chg}")
    if r["items"]:
        print("\n* portföyde. " + r["note"])
    for m in r["missing"]:
        print("Eksik: " + m)
    return 0


def register(sub) -> None:
    p = sub.add_parser("fairvalue", help="adil değer tablosu: ucuz/pahalı ve güçlü/kırık kadranları, haftalık değişim")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_fairvalue)
