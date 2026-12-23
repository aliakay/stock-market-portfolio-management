"""CLI: `borsa-radar portfolios list | add | archive | show | trade | import` (separate portfolios, real or virtual)."""

from __future__ import annotations

import argparse
import json
import sys


def _dump(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _pct(v) -> str:
    return "—" if v is None else f"{v:+.2f}%"


def _tag(p: dict) -> str:
    from . import portfolios
    return portfolios.KINDS[p["kind"]].lower() + (" · arşiv" if p["archived"] else "")


def _show(r: dict) -> None:
    from . import portfolio, portfolios
    cur = r["currency"]
    print(f"{r['code']} · {r['name']} [{_tag(r)}]" + ("  SANAL, gerçek para değil" if r["virtual"] else ""))
    if not r["as_of"]:
        print("Defter boş.")
        return
    print(f"Değer {r['value']:,.2f} {cur} · nakit {r['cash']:,.2f} · yatırılan {r['deposits']:,.2f} · K/Z {r['pnl']:+,.2f} ({_pct(r['pct'])}) "
          f"· fiyat günü {r['as_of']} (Yahoo kapanış)")
    b = r["benchmark"]
    if b:
        print(f"Aynı para {b['symbol']}'de: {b['value']:,.2f} {cur} ({_pct(b['pct'])}) · fark {b['diff']:+,.2f} ({b['diff_pct']:+.2f} puan)")
    for p in r["positions"]:
        print(f"  {p['symbol']:<9} {p['qty']:>10.4f} @ {p['avg']:>9.2f}  fiyat {p['price'] or 0:>9.2f}  değer {p['value']:>10,.2f}  "
              f"K/Z {_pct(p['unreal_pct'])}{' (eski fiyat)' if p['stale'] else ''}")
    for t in r["trades"]:
        print(f"{portfolio.ny_day(t['ts'])} {'AL ' if t['type'] == 'buy' else 'SAT'} {t['symbol']} {t['qty']:g} @ {t['price']:g} {t['currency']}  [{t['id']}]")
        for k, label in (("reason", "gerekçe"), ("horizon", "vade"), ("invalidation", "tezi bozan")):
            if t.get(k):
                print(f"    {label}: {t[k]}")
        if t.get("confidence"):
            print(f"    güven: {portfolios.CONFIDENCE[t['confidence']]}")
        for m in t["postmortems"]:
            print(f"    kapanış notu ({portfolios.VERDICTS[m['verdict']]}): {m['note']}")
    for w in r["warnings"]:
        print(f"⚠ {w}")


def cmd_portfolios(a) -> int:
    from . import portfolio, portfolios
    try:
        if a.action == "list":
            rows = portfolios.list_(include_archived=a.all)
            if a.json:
                _dump(rows)
            else:
                for p in rows:
                    print(f"{p['code']:<12} {p['name']}  [{_tag(p)}] {p['currency']}")
        elif a.action == "add":
            p = portfolios.add(a.code, a.name, a.kind, a.currency, a.cash)
            print(f"✓ {p['code']} eklendi [{_tag(p)}]")
        elif a.action == "archive":
            p = portfolios.archive(a.code, not a.undo)
            print(f"✓ {p['code']} {'arşivden çıkarıldı' if a.undo else 'arşivlendi (defteri durur)'}")
        elif a.action == "show":
            if portfolios.get(a.code)["is_main"]:
                from .cli import cmd_portfolio
                return cmd_portfolio(argparse.Namespace(json=a.json, top=25))
            r = portfolios.report(a.code)
            _dump(r) if a.json else _show(r)
        elif a.action == "trade":
            eid = portfolios.add_entry(a.code, a.side, id=a.id, ts=a.date, symbol=a.symbol, qty=a.qty, price=a.price, fee=a.fee,
                                       currency=a.currency or portfolios.get(a.code)["currency"], price_source=a.price_source, reason=a.reason,
                                       sources=a.source or [], horizon=a.horizon, invalidation=a.invalidation, confidence=a.confidence)
            print(f"✓ kaydedildi [{eid}] (yalnızca kayıt; hiçbir yere emir gitmez)")
            if not a.no_prices:
                portfolio.refresh_prices()
        elif a.action == "import":
            if a.file == "-":
                text = sys.stdin.read()
            else:
                with open(a.file, encoding="utf-8-sig") as f:
                    text = f.read()
            res = portfolios.import_lines(text, dry_run=a.dry_run)
            if a.json:
                _dump(res)
            else:
                print(f"{'deneme, kaydedilmedi: ' if a.dry_run else ''}{res['lines']} satır · {res['added']} yeni · "
                      f"{res['duplicates']} tekrar (atlandı) · {len(res['rejected'])} reddedildi")
                for r in res["rejected"]:
                    print(f"✗ satır {r['line']} [{r['id'] or '—'}]: {r['reason']}", file=sys.stderr)
            if res["added"] and not a.dry_run and not a.no_prices:
                portfolio.refresh_prices()
            return 2 if res["rejected"] else 0
    except (portfolio.LedgerError, OSError, UnicodeDecodeError) as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 1
    return 0


def register(sub) -> None:
    p = sub.add_parser("portfolios", help="ayrı portföyler (gerçek/sanal): list / add / archive / show / trade / import; ana toplama girmezler")
    s = p.add_subparsers(dest="action", required=True)

    x = s.add_parser("list", help="portföyleri listele")
    x.add_argument("--all", action="store_true", help="arşivdekiler dahil")
    x.add_argument("--json", action="store_true")

    x = s.add_parser("add", help="yeni portföy: add CLAUDE \"Claude (sanal)\" --cash 1000")
    x.add_argument("code")
    x.add_argument("name")
    x.add_argument("--kind", choices=["virtual", "real"], default="virtual")
    x.add_argument("--currency", default="USD")
    x.add_argument("--cash", type=float, default=0, help="başlangıç nakdi; içe aktarılacak defterde deposit satırı varsa verme")

    x = s.add_parser("archive", help="arşivle (defter silinmez; --undo geri alır)")
    x.add_argument("code")
    x.add_argument("--undo", action="store_true")

    x = s.add_parser("show", help="değer, pozisyonlar, SPY kıyası, işlemler")
    x.add_argument("code")
    x.add_argument("--json", action="store_true")

    x = s.add_parser("trade", help="işlem kaydet: trade CLAUDE buy MSFT 0.5 400 --reason ... (emir göndermez)")
    x.add_argument("code")
    x.add_argument("side", choices=["buy", "sell"])
    x.add_argument("symbol")
    x.add_argument("qty", type=float)
    x.add_argument("price", type=float)
    x.add_argument("--fee", type=float, default=0)
    x.add_argument("--currency", help="varsayılan: portföyün para birimi")
    x.add_argument("--price-source", help="fiyat nereden alındı")
    x.add_argument("--reason")
    x.add_argument("--source", action="append", help="kaynak (metin ya da URL; tekrarlanabilir)")
    x.add_argument("--horizon", help="vade")
    x.add_argument("--invalidation", help="tezi bozan koşul")
    x.add_argument("--confidence", choices=["low", "medium", "high"])
    x.add_argument("--date", help="ISO tarih ve saat, UTC (varsayılan: şimdi)")
    x.add_argument("--id", help="varsayılan: otomatik")
    x.add_argument("--no-prices", action="store_true")

    x = s.add_parser("import", help="JSONL defteri içe aktar (dosya ya da stdin için -)")
    x.add_argument("file", nargs="?", default="-")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-prices", action="store_true", help="ardından fiyat indirme")

    p.set_defaults(fn=cmd_portfolios)
