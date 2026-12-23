"""CLI: `borsa-radar exits [--json]` — exit plan per position."""

from __future__ import annotations


def cmd_exits(a) -> int:
    from . import context, exits
    from .util import tr_n
    r = exits.run()
    if a.json:
        print(context.dumps(r))
        return 0
    if not r["positions"] and not r["missing"]:
        print("Açık pozisyon yok.")
    for x in r["positions"]:
        print(f"{x['symbol']:<6} {x['label_tr']:<10} {tr_n(x['price']):>10}$  izleme {tr_n(x['watch_level'])}$ (%{tr_n(x['distance_to_watch_pct'], 1)})  kırılma {tr_n(x['break_level'])}$"
              f"  çıkış {tr_n(x['exit_price'])}${' ← altında kapandı' if x['closed_below_exit'] else ''}  çıkışta K/Z {tr_n(x['pnl_at_exit_usd'], 0, True)}$")
        if x["catalyst"]:
            print(f"       48 saat: {x['catalyst']['title']}")
    for m in r["missing"]:
        print("Eksik: " + m)
    return 0


def register(sub) -> None:
    p = sub.add_parser("exits", help="çıkış planı: pozisyon başına etiket, izleme / kırılma / çıkış seviyesi")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_exits)
