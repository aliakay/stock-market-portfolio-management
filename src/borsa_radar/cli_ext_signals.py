"""CLI: `borsa-radar signals [--since last] [--min-severity N] [--json] [--mark-read]`."""

from __future__ import annotations

import sys


def cmd_signals(a) -> int:
    from . import context, signals
    try:
        r = signals.report(a.since, a.min_severity, a.mark_read)
    except ValueError:
        print("✗ --since: 'last' ya da 2026-12-20 gibi bir tarih", file=sys.stderr)
        return 1
    if a.json:
        print(context.dumps(r))
        return 0
    print(f"{r['count']} sinyal" + (f" · önem {a.min_severity} altında {r['hidden_below_min_severity']} tane daha" if r["hidden_below_min_severity"] else ""))
    for s in r["signals"]:
        print(f"  [{s['severity']}] {s['state']:<8} {s['symbol'] or 'PORTFÖY':<8} {s['headline']}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("signals", help="eşik geçen her şey tek listede (--since last: son okumadan beri değişenler)")
    p.add_argument("--since", help="last | ISO tarih (boş: şu an açık olanlar)")
    p.add_argument("--min-severity", type=int, default=0, choices=range(5))
    p.add_argument("--json", action="store_true")
    p.add_argument("--mark-read", action="store_true", help="okuma imlecini ilerlet")
    p.set_defaults(fn=cmd_signals)
