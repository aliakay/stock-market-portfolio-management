"""CLI: `borsa-radar vol [--json] [--no-fetch]` — VIX term structure, VVIX, index IV Rank."""

from __future__ import annotations


def cmd_vol(a) -> int:
    from . import context, pulse
    from .i18n import render
    from .util import tr_n
    r = pulse.vol_run(fetch=not a.no_fetch)
    if a.json:
        print(context.dumps(r))
        return 0
    lines = [f"T={r['as_of'] or '—'} · {pulse.vol_headline(r)}", "  " + " · ".join(f"{k.upper()} {tr_n(v, 1)}" for k, v in r["points"].items())]
    if r["vix_rank_1y"]:
        lines.append(f"  VIX sırası (1 yıl) {tr_n(r['vix_rank_1y']['rank'], 0)}/100")
    if r["spy_iv_rank"]:
        lines.append(f"  SPY IV Rank {tr_n(r['spy_iv_rank']['rank'], 0)}/100 ({r['spy_iv_rank']['days']} gün)")
    lines += ["Eksik: " + "; ".join(r["missing"])] if r["missing"] else []
    print(render("\n".join(lines)))
    return 0


def register(sub) -> None:
    p = sub.add_parser("vol", help="VIX vade yapısı (contango/backwardation), VVIX, SPY IV Rank")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-fetch", action="store_true", help="yalnız kayıtlı veriyle")
    p.set_defaults(fn=cmd_vol)
