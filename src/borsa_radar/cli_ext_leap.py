"""CLI: `borsa-radar leap [SYM ...] [--json]` — calls a year or more out that pass the LEAP filter (educational)."""

from __future__ import annotations


def cmd_leap(a) -> int:
    from . import context, options
    from .util import fmt_local, tr_n
    kw = {"delta": (a.delta_min, a.delta_max), "min_oi": a.min_oi, "max_spread": a.max_spread, "max_iv_pctl": a.max_iv_pct}
    rows = [options.leaps(s, **kw) for s in a.symbols] if a.symbols else options.leaps_run()
    if a.json:
        print(context.dumps(rows))
        return 0
    for n in options.leap_notes(rows):
        print("Eksik: " + n)
    for r in rows:
        p = r["iv_percentile"] or {}
        print(f"\n{r['symbol']} {tr_n(r['spot'])}$ · liste {fmt_local(r['as_of'], '%d.%m.%Y %H:%M') or 'yok'} · IV yüzdeliği {tr_n(p.get('value'), 0)} ({p.get('days', 0)} gün) · elenen: " + (", ".join(f"{k} {v}" for k, v in r["dropped"].items() if v) or "—"))
        for x in r["rows"][:options.LEAP_ROWS]:
            print(f"  {x['expiry']} {x['strike']:g}C  delta {tr_n(x['delta'])}  alış/satış {tr_n(x['bid'])}/{tr_n(x['ask'])} (%{tr_n(x['spread_pct'], 1)})  OI {x['oi']}  IV %{tr_n(x['iv_pct'], 0)}  başabaş %{tr_n(x['breakeven_pct'], 1, True)}")
        for m in r["missing"]:
            print("  Eksik: " + m)
    if rows:
        print("\n" + rows[0]["note"])
    return 0


def register(sub) -> None:
    p = sub.add_parser("leap", help="LEAP filtresi: en az 12 ay vadeli call'lar, delta 0,6-0,8 (eğitim amaçlı; boşsa portföydeki hisseler)")
    p.add_argument("symbols", nargs="*", metavar="SYM")
    p.add_argument("--delta-min", type=float, default=0.6)
    p.add_argument("--delta-max", type=float, default=0.8)
    p.add_argument("--min-oi", type=int, default=50, help="en az açık pozisyon")
    p.add_argument("--max-spread", type=float, default=10.0, help="alış-satış farkı en çok %%")
    p.add_argument("--max-iv-pct", type=float, default=70.0, help="IV yüzdeliği en çok")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_leap)
