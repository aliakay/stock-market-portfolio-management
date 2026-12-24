"""CLI: `borsa-radar karar-gunluk add SYM aldım|sattım|izliyorum "neden" | list [SYM] | score | rm ID [--json]`."""

from __future__ import annotations

import sys


def cmd_gunluk(a) -> int:
    from . import context, decisions as dj
    from .util import tr_n
    try:
        if a.action == "add":
            if len(a.args) < 3:
                raise ValueError('kullanım: karar-gunluk add NVDA aldım "neden"')
            x = dj.add(a.args[0], a.args[1], " ".join(a.args[2:]), a.day, a.price)
            print(context.dumps(x) if a.json else f"#{x['id']} kaydedildi: {x['symbol']} {x['action_tr']} ({x['day']}, fiyat {tr_n(x['price_at'])})")
            return 0
        if a.action == "rm":
            ok = bool(a.args) and a.args[0].isdigit() and dj.delete(int(a.args[0]))
            print("silindi" if ok else "✗ kayıt bulunamadı", file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
    except ValueError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    r = dj.run() if a.action == "score" else dj.report(a.args[0] if a.args else None)
    if a.json:
        print(context.dumps({k: v for k, v in r.items() if k != "decisions"} | {"scored": [x for x in r["decisions"] if x["score_day"]]} if a.action == "score" else r))
        return 0
    if a.action == "score":
        for k, v in r["summary"].items():
            print(f"{k}: {v['scored']} sonuçlanmış · isabet {v['isabet']}, yanlış {v['yanlis']}, yönsüz {v['yonsuz']} · oran %{tr_n(v['hit_pct'], 0)}")
    else:
        for x in r["decisions"]:
            print(f"#{x['id']:<3} {x['day']} {x['symbol']:<6} {x['action_tr']:<10} {tr_n(x['price_at']):>9}  %{tr_n(x['return_pct'], 1, True):<7} {x['verdict_tr']}" + (f" ({x['days_left']} gün)" if x["verdict"] == "bekliyor" else "") + f"  {x['reason']}")
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    return 0


def register(sub) -> None:
    p = sub.add_parser("karar-gunluk", help='karar günlüğü: add SYM aldım|sattım|izliyorum "neden" / list / score (30 işlem günü sonraki isabet) / rm ID')
    p.add_argument("action", choices=["add", "list", "score", "rm"])
    p.add_argument("args", nargs="*")
    p.add_argument("--day", help="karar günü (YYYY-AA-GG, varsayılan bugün)")
    p.add_argument("--price", type=float, help="o günkü fiyat (varsayılan: günün kapanışı)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_gunluk)
