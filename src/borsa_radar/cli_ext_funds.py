"""CLI: `borsa-radar funds [SYM ...] [--json] [--fetch]` — quarterly 13F moves of about 30 large funds."""

from __future__ import annotations


def cmd_funds(a) -> int:
    from . import context
    from .collectors import f13
    from .i18n import render
    from .util import tr_n
    if a.fetch:
        r = f13.run()
        if a.symbols:
            r = f13.compute([s.upper() for s in a.symbols]) | {"fetch_errors": r["fetch_errors"]}
    else:
        r = f13.compute([s.upper() for s in a.symbols] or None)
    if a.json:
        print(context.dumps(r))
        return 0
    if not r["as_of"]:
        print("Kayıtlı 13F yok: borsa-radar funds --fetch")
        return 0
    print(f"{r['as_of']} dönemi · {r['funds']} fon · son bildirim {r['filed_until']}")
    for s in r["stocks"]:
        c = s["counts"]
        print(f"\n{s['symbol']}: {s['holders']} fon tutuyor · yeni {c['new']}, çıkış {c['exit']}, artıran {c['add']}, azaltan {c['cut']}")
        for x in s["items"]:
            print(f"  {render(x['action_tr']):<11} {x['fund']:<26} {tr_n(x['shares'], 0):>13} hisse  {tr_n(x['change_pct'], 0, True):>6}%  fonun %{tr_n(x['weight_pct'], 2)}")
    if r["missing"]:
        print("\nEksik: " + "; ".join(r["missing"]))
    print(r["note"])
    return 0


def register(sub) -> None:
    p = sub.add_parser("funds", help="büyük fonların 13F pozisyonları: portföydeki (ya da verilen) hisselerde giriş, çıkış, değişim")
    p.add_argument("symbols", nargs="*", metavar="SYM")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fetch", action="store_true", help="SEC'ten yeni bildirimleri al (ilk çalıştırma birkaç dakika)")
    p.set_defaults(fn=cmd_funds)
