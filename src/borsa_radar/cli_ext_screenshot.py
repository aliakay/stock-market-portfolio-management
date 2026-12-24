"""CLI: `borsa-radar screenshot image.png [--json] [--save --sub P1]` — trades from a broker screenshot; dry run unless --save."""

from __future__ import annotations

import sys


def cmd_screenshot(a) -> int:
    from . import context, llm, portfolio
    from .i18n import render
    from .importers import screenshot
    from .util import tr_n
    try:
        with open(a.file, "rb") as f:
            rows = screenshot.extract(f.read())
        saved = screenshot.save([r for r in rows if not r["duplicate"]], a.sub) if a.save else None
    except (OSError, portfolio.LedgerError, llm.LLMError) as exc:
        print(f"✗ {render(str(exc))}", file=sys.stderr)
        return 1
    if a.json:
        print(context.dumps({"dry_run": not a.save, "rows": rows, "result": saved}))
        return 0
    for i, r in enumerate(rows, 1):
        print(f"{i:>2}. {r['date'] or '?':<10} {r['side'] or '?':<4} {r['symbol'] or '?':<8} {tr_n(r['qty'], 6):>14} @ {tr_n(r['price']):>10} {r['currency']}"
              + (f"  EKSİK: {', '.join(r['errors'])}" if r["errors"] else "  defterde zaten var" if r["duplicate"] else ""))
    print(f"{saved['saved']} işlem kaydedildi." if saved else f"{len(rows)} satır bulundu; hiçbir şey kaydedilmedi." if rows else "Görüntüde işlem bulunamadı.")
    return 0


def register(sub) -> None:
    p = sub.add_parser("screenshot", help="ekran görüntüsünden işlem satırları (önce deneme tablosu; --save ile kaydeder)")
    p.add_argument("file")
    p.add_argument("--save", action="store_true")
    p.add_argument("--sub", default="P1")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_screenshot)
