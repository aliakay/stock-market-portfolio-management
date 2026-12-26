"""CLI: `borsa-radar plan [--json] | plan set SYM [--stop X] [--target Y] [--max-weight Z] [--note ".."] | plan rm SYM`."""

from __future__ import annotations

import sys


def _level(x: dict | None) -> str:
    from .util import tr_n
    return "yok" if x is None else f"{tr_n(x['price'])}$ ({x['origin']})"


def cmd_plan(a) -> int:
    from . import context, plan
    from .util import tr_n
    fields = (a.stop, a.target, a.max_weight, a.note)
    try:
        if a.action != "list" and not a.symbol:
            raise ValueError(f"kullanım: plan {a.action} SEMBOL")
        if a.action != "set" and any(v is not None for v in fields):
            raise ValueError("--stop, --target, --max-weight ve --note yalnız `plan set SEMBOL` ile yazılır")
        if a.action == "set":
            plan.set_(a.symbol, stop=a.stop, target=a.target, max_weight=a.max_weight, note=a.note)
        elif a.action == "rm" and not plan.remove(a.symbol):
            raise ValueError("bu sembol için plan yok")
    except ValueError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    r = plan.run()          # the signals follow a changed plan at once
    if a.json:
        print(context.dumps(r))
        return 0
    if a.action != "list":
        print(f"✓ {a.symbol.strip().upper()} planı {'yazıldı' if a.action == 'set' else 'silindi'}")
    want = a.symbol.strip().upper() if a.symbol else None
    for x in r["positions"]:
        if want in (None, x["symbol"]):
            print(f"{x['symbol']:<6} %{tr_n(x['weight_pct'], 1):<5} kapanış {tr_n(x['close'])}$  stop {_level(x['stop'])}, uzaklık %{tr_n(x['distance_to_stop_pct'], 1)}, stop'ta K/Z {tr_n(x['pnl_at_stop_usd'], 0, True)}$"
                  f"  hedef {_level(x['target'])}  en çok %{tr_n(x['max_weight_pct'], 1)}  Radar çıkış {tr_n(x['radar_exit_price'])}$" + (f"  [{', '.join(x['state'])}]" if x["state"] else ""))
    for p in r["plans_without_position"]:
        if want in (None, p["symbol"]):
            print(f"{p['symbol']:<6} pozisyon yok · stop {tr_n(p['stop'])}$ hedef {tr_n(p['target'])}$ en çok %{tr_n(p['max_weight_pct'], 1)}")
    for m in r["missing"]:
        print("Eksik: " + m)
    return 0


def register(sub) -> None:
    p = sub.add_parser("plan", help="pozisyon planı: kendi stop, hedef ve en yüksek ağırlığın; set SYM / rm SYM")
    p.add_argument("action", nargs="?", choices=["list", "set", "rm"], default="list")
    p.add_argument("symbol", nargs="?")
    p.add_argument("--stop", type=float)
    p.add_argument("--target", type=float)
    p.add_argument("--max-weight", type=float, help="portföydeki en yüksek ağırlık, %%")
    p.add_argument("--note")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_plan)
