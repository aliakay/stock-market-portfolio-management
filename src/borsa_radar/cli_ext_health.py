"""CLI: `borsa-radar health [--json]` — portfolio health score 0-100 and its history."""

from __future__ import annotations


def cmd_health(a) -> int:
    from . import context, health
    from .util import tr_n
    r = health.run()
    if a.json:
        print(context.dumps(r | {"history": health.history()} if r else {"empty": True, "note": "Açık pozisyon yok."}))
        return 0
    if not r:
        print("Açık pozisyon yok.")
        return 0
    print(f"T={r['as_of']} · {health.headline(r)}")
    for p in r["parts"].values():
        print(f"  {p['name']:<38} {tr_n(p['value'], 1):>7}  risk {tr_n(p['score'], 0):>3}/100  ağırlık %{p['weight'] * 100:.0f}")
    print("  geçmiş: " + " ".join(f"{h['day'][5:]}:{h['score']:.0f}" for h in health.history(10)))
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    print(r["note"])
    return 0


def register(sub) -> None:
    p = sub.add_parser("health", help="portföy sağlık skoru 0-100 ve geçmişi")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_health)
