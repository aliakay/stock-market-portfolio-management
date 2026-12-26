"""The daily brief: the whole picture of one morning in a single JSON. `borsa-radar brief --json [--date YYYY-MM-DD]`, page /gunluk-rapor.

It computes nothing new. It takes the context blocks, adds the sub-portfolios and the day's trades, names what failed or is missing
in one place and stores the result per local day, so an old morning can be read again exactly as it was. No model writes in it.
Separate and virtual portfolios sit under their own key and are part of no other number.
"""

from __future__ import annotations

import json
from datetime import date, datetime

from . import config, context, db, portfolio, signals
from .i18n import N_, _tr, render_deep
from .util import fmt_local, tr_n, utcnow_iso

SOURCE = N_("radar blokları (her blok kendi kaynağını ve tarihini taşır)")
# the blocks with the common shape, in the order they are read
BLOCKS = ("signals_unread", "protect", "exits", "plan", "macro", "fairvalue", "volatility", "cot", "funds", "deep_reports", "health", "themes", "ai_chain", "news_digest", "news_calibration", "decisions", "scoreboard", "odds")
BLOCK_TR = {"signals_unread": N_("Okunmamış sinyaller"), "protect": N_("Koruma"), "exits": N_("Çıkış planı"), "plan": N_("Pozisyon planı"), "macro": N_("Makro"), "fairvalue": N_("Adil değer"), "volatility": N_("VIX vade yapısı"),
            "cot": "COT", "funds": N_("Büyük fonlar (13F)"), "deep_reports": N_("Derin raporlar"),
            "health": N_("Portföy sağlığı"), "themes": N_("Temalar"), "ai_chain": N_("Yapay zekâ zinciri"), "news_digest": N_("Haber derlemesi"), "news_calibration": N_("Haber etiketi isabeti"),
            "decisions": N_("Karar günlüğü"), "scoreboard": N_("Skor tablosu"), "odds": N_("Tahmin piyasası olasılıkları")}
CALENDAR_HOURS = 7 * 24


def today() -> str:
    return datetime.now(config.LOCAL_TZ).date().isoformat()


def _round(v, d: int = 2):
    return round(v, d) if isinstance(v, float) else v


def sub_portfolios() -> list[dict]:
    """Parts of the real portfolio (P1, P2 ...)."""
    out = []
    for a in portfolio.allocation():
        per = a["perf"].get("periods") or {}
        out.append({"code": a["sub"]["code"], "name": a["sub"]["name"], "value": round(a["total"]), "cash": round(a["cash"]), "share_pct": _round(a["share"], 1), "positions": a["n"],
                    "periods": {k: {"pct": _round(per[k]["pct"]), "pnl": round(per[k]["pnl"])} for k in ("day", "week", "ytd") if k in per}})
    return out


def trades_of_day(day: str | None) -> list[dict]:
    """Trades on the last price day of the ledger or later (New York days)."""
    if not day:
        return []
    rows, _ = portfolio.trades(limit=100)
    return [{"day": portfolio.ny_day(r["ts"]), "sub": r["sub_code"], "side": r["side"], "symbol": r["symbol"], "asset": r["asset"], "qty": _round(r["qty"], 6), "price": r["price"], "currency": r["currency"],
             "amount": round(r["amount"], 2), "realized": _round(r.get("realized")), "note": r["note"]} for r in rows if portfolio.ny_day(r["ts"]) >= day]


def _youtube(vids) -> list[dict]:
    return [{k: v[k] for k in ("channel", "title", "url", "published", "status_tr", "summary", "stocks", "own_trades")} for v in vids] if isinstance(vids, list) else vids


def _karar(k) -> dict | None:
    return {x: k.get(x) for x in ("as_of", "headline", "comment", "stance_counts", "agenda", "changes")} if isinstance(k, dict) and "error" not in k else k


def changes(prev: dict | None, b: dict) -> dict | None:
    """Plain differences from the last stored brief."""
    if not prev:
        return None
    p, q = prev.get("portfolio") or {}, b.get("portfolio") or {}
    r0, r1 = prev.get("regime") or {}, b.get("regime") or {}
    a, c = ({x["symbol"] for x in y.get("positions") or []} for y in (p, q))
    return {"since": prev["day"], "value": round(q["value"] - p["value"]) if p.get("value") is not None and q.get("value") is not None else None,
            "regime": {"from": [r0.get("label"), r0.get("score")], "to": [r1.get("label"), r1.get("score")]} if r0 and r1 else None, "opened": sorted(c - a), "closed": sorted(a - c),
            "note": _tr("Değer farkı para giriş çıkışını da içerir.")}


def headline(b: dict) -> str:
    p, parts = b.get("portfolio") or {}, []
    d = (p.get("periods") or {}).get("day")
    if d and d["pct"] is not None:
        parts.append(_tr("Portföy son gün %{0} (S&P 500 %{1})", tr_n(d["pct"], 2, True), tr_n(d["spx"], 2, True)))
    r = b.get("regime")
    if r and "label" in r:
        parts.append(_tr("rejim {0} {1}/100", _tr(r["label"]), r["score"]))
    s = b["signals_unread"]
    if "metrics" in s:
        parts.append(_tr("{0} okunmamış sinyal, {1} önemli", s["metrics"]["unread"], s["metrics"]["important"]))
    return "; ".join(parts) + "." if parts else _tr("Portföy ve piyasa verisi yok.")


def build(day: str | None = None) -> dict:
    day, safe = day or today(), context._safe
    snap = context.snapshot()
    pf = snap["portfolio"]
    b = {"day": day, "created_at": utcnow_iso(), "source": _tr(SOURCE), "prices_day": snap["prices_day"], "headline": None, "signals_unread": snap["signals_unread"], "portfolio": pf,
         "sub_portfolios": safe(sub_portfolios), "trades_today": safe(trades_of_day, (pf or {}).get("as_of")), "regime": snap["regime"]}
    b |= {k: snap[k] for k in BLOCKS[1:]}
    b |= {"karar": _karar(snap["karar"]), "news_24h": snap["events_24h"], "youtube": _youtube(snap["youtube_3d"]), "setups": snap["setups"], "calendar_7d": safe(context.calendar_block, CALENDAR_HOURS),
          "risk": snap["risk"], "theses": snap["theses"], "price_alerts": snap["price_alerts"], "separate_portfolios_virtual": snap["virtual_portfolios"]}
    b["failed"] = {k: v["error"] for k, v in b.items() if isinstance(v, dict) and set(v) == {"error"}}
    b["missing"] = {k: b[k]["missing"] for k in BLOCKS if isinstance(b[k], dict) and b[k].get("missing")}
    if not pf:
        b["missing"]["portfolio"] = [_tr("portföyde işlem yok")]
    if not b["regime"]:
        b["missing"]["regime"] = [_tr("rejim hesaplanmadı")]
    b["headline"] = headline(b)
    prev = db.query_one("SELECT json FROM daily_briefs WHERE day < ? ORDER BY day DESC LIMIT 1", (day,))
    b["changes_since_last"] = changes(json.loads(prev["json"]) if prev else None, b)
    return b


def run() -> dict:
    """Today's brief, stored (a second run on the same day replaces it)."""
    b = build()
    db.execute("INSERT INTO daily_briefs(day, created_at, json) VALUES (?,?,?) ON CONFLICT(day) DO UPDATE SET created_at = excluded.created_at, json = excluded.json",
               (b["day"], b["created_at"], json.dumps(b, ensure_ascii=False, default=str)))
    return b


def load(day: str | None = None) -> dict | None:
    """The stored brief of a day (default: the newest). An invalid date is a ValueError."""
    if day:
        r = db.query_one("SELECT json FROM daily_briefs WHERE day = ?", (date.fromisoformat(day).isoformat(),))
    else:
        r = db.query_one("SELECT json FROM daily_briefs ORDER BY day DESC LIMIT 1")
    return json.loads(r["json"]) if r else None


def days(limit: int = 400) -> list[str]:
    return [r["day"] for r in db.query("SELECT day FROM daily_briefs ORDER BY day DESC LIMIT ?", (limit,))]


def context_block() -> dict:
    nxt = signals.next_run(tuple(range(7)), 7, 40)
    r = db.query_one("SELECT day, created_at, json_extract(json, '$.headline') h, json_extract(json, '$.failed') f FROM daily_briefs ORDER BY day DESC LIMIT 1")
    if not r:
        return signals.empty_block(_tr(SOURCE), "brief --json", nxt)
    n = db.query_one("SELECT COUNT(*) n, MIN(day) a FROM daily_briefs")
    failed = json.loads(r["f"] or "{}")
    return signals.block(as_of=r["day"], source=_tr(SOURCE), severity=0, headline=render_deep(r["h"]), metrics={"created_at": fmt_local(r["created_at"]), "stored_days": n["n"], "first_day": n["a"]},
                         next_check=nxt, missing=[_tr("{0}: blok hesaplanamadı", k) for k in failed], how_to_read="borsa-radar brief --json [--date YYYY-AA-GG]")
