"""CLI: `borsa-radar arastirma ekle|cikar|liste|hesapla [SEMBOL …] [--json]` — araştırma listesi (izleme listesinden ayrı)."""

from __future__ import annotations

import sys

ALIASES = {"add": "ekle", "çıkar": "cikar", "remove": "cikar", "listele": "liste", "list": "liste", "run": "hesapla"}


def cmd_arastirma(a) -> int:
    from . import context, i18n, research_list as rl
    action, rc, out = ALIASES.get(a.action, a.action), 0, []
    say = lambda s, err=False: print(i18n.render(s), file=sys.stderr if err else sys.stdout)  # noqa: E731
    if action in ("ekle", "cikar"):
        if not a.symbols:
            say(f"✗ sembol gerekli: borsa-radar arastirma {action} MSFT", True)
            return 1
        for s in a.symbols:
            try:
                out.append(rl.add(s) if action == "ekle" else rl.remove(s))
            except rl.ResearchError as exc:
                rc = 1
                out.append({"symbol": rl.normalize(s), "status": "error", "error": str(exc)})
        if a.json:
            print(context.dumps(out))
            return rc
        msg = {"added": "eklendi", "exists": "zaten listede", "removed": "çıkarıldı"}
        for r in out:
            say(f"✗ {r['error']}" if r["status"] == "error" else f"✓ {r['symbol']} {msg[r['status']]}", r["status"] == "error")
        return rc
    if action == "hesapla":
        try:
            r = rl.refresh(a.symbols or None)
        except rl.ResearchError as exc:
            say(f"✗ {exc}", True)
            return 1
        if a.json:
            print(context.dumps(r))
        else:
            say(f"✓ {len(r['done'])} sembol hesaplandı")
            for s, e in r["failed"].items():
                say(f"✗ {s}: {e}", True)
        return 1 if r["failed"] else 0
    for t in rl.list_():
        b = rl.block(t["symbol"])
        out.append({"symbol": t["symbol"], "name": t["name"], "cik": t["cik"], "updated_at": t["updated_at"], "note": t["error"], "day": b["day"],
                    "karne": (b["karne"] or {}).get("overall"), "fair_value": b["fair_value"] and {k: v for k, v in b["fair_value"].items() if k != "methods"},
                    "trend": (b["trend"] or {}).get("label"), "events_7d": len(b["events_7d"])})
    if a.json:
        print(context.dumps(out))
        return 0
    if not out:
        say("Araştırma listesi boş: borsa-radar arastirma ekle MSFT GOOGL")
    for r in out:
        fv = r["fair_value"] or {}
        if r["karne"] is None:
            say(f"{r['symbol']:<7} {r['name']} · henüz hesaplanmadı")
            continue
        fair = f"adil değer {fv['fair']}$ ({fv['upside_pct']:+.0f}%, güven {fv['confidence']})" if fv.get("fair") is not None else "adil değer yok"
        say(f"{r['symbol']:<7} karne {r['karne']:.0f} · {fair}{' ⚠ doğrulanamadı' if fv.get('warning') else ''} · {r['trend']} · 7 günde {r['events_7d']} önemli olay · {r['day']}")
    return 0


def register(sub) -> None:
    p = sub.add_parser("arastirma", help="araştırma listesi (uyarı ve sinyal üretmez): ekle SEMBOL… / cikar SEMBOL… / liste / hesapla")
    p.add_argument("action", nargs="?", default="liste", choices=["ekle", "cikar", "liste", "hesapla", *ALIASES])
    p.add_argument("symbols", nargs="*")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_arastirma)
