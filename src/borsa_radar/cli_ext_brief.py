"""CLI: `borsa-radar brief [--json] [--date YYYY-MM-DD]` — the daily brief (one JSON for the morning routine)."""

from __future__ import annotations

import sys


def cmd_brief(a) -> int:
    from . import context, daily_brief
    if a.date:
        try:
            b = daily_brief.load(a.date)
        except ValueError:
            print("✗ --date: 2026-12-20 gibi bir tarih", file=sys.stderr)
            return 1
        if not b:
            print(f"✗ {a.date} için kayıtlı rapor yok", file=sys.stderr)
            return 1
    else:
        b = daily_brief.run()
    if a.json:
        print(context.dumps(b))
        return 0
    b = context.render_deep(b)
    print(f"{b['day']} · {b['headline']}")
    for k, name in daily_brief.BLOCK_TR.items():
        v = b.get(k) or {}
        if v.get("headline"):
            print(f"  {name}: {v['headline']}")
    for s in (b["signals_unread"].get("changes_since_last") or [])[:15]:
        print(f"  [{s['severity']}] {s['symbol'] or 'PORTFÖY'}: {s['headline']}")
    if b["failed"]:
        print("Hesaplanamayan: " + ", ".join(b["failed"]))
    return 0


def register(sub) -> None:
    p = sub.add_parser("brief", help="günlük özet raporu: bütün bloklar tek JSON'da (her sabah 07:40'ta kaydedilir)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--date", help="kayıtlı bir günün raporu (YYYY-AA-GG)")
    p.set_defaults(fn=cmd_brief)
