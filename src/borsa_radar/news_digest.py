"""Daily news digest of the positions, and how often the news label was right. `borsa-radar haber-ozet --json`.

Digest: analysed news, ratings and filings of the last 24 hours about held stocks. Articles about one event (same `story`) count once.
Calibration: the label (analyses.direction) against the price one day later (reactions.py). Many articles about one stock on one day
are not independent, so they are merged into one stock-day; `n` counts those. The base rate says how often the same stock-days
would have been "right" for a label that is always bullish (or always bearish): a hit rate only means something above it.
"""

from __future__ import annotations

import math
import time
from datetime import timedelta

from . import config, db, signals
from .collectors.f13 import held
from .i18n import N_, _tr
from .util import fmt_local, iso, parse_dt, tr_n, utcnow, utcnow_iso

KIND = "news_digest"
SOURCE = N_("radar haberleri ve analizleri")
CAL_SOURCE = N_("radar analiz etiketleri, olaydan 1 gün sonraki fiyat (Yahoo)")
HOURS = 24
IMPORTANT = 4             # importance (1-5) from which news counts as important
BEARISH_AT = 3            # important bearish stories on one position in 24 hours
MIN_N = 20                # fewer independent stock-days: "not proven yet"
TYPES = ("news", "rating", "filing", "contract")
LABEL = {1: "bullish", 0: "karisik", -1: "bearish"}


def stories(symbols: list[str], hours: int = HOURS) -> list[dict]:
    """One row per (story, stock), newest and most important article first."""
    if not symbols:
        return []
    rows = db.query(f"""SELECT e.id, e.type, e.title, e.url, e.published_at, s.symbol, COALESCE(a.importance, e.importance, 0) imp, a.direction dir, a.summary_tr summary, a.story
                        FROM events e JOIN event_symbols s ON s.event_id = e.id JOIN analyses a ON a.event_id = e.id
                        WHERE e.status = 'analyzed' AND e.published_at >= ? AND e.type IN ({','.join('?' * len(TYPES))}) AND s.symbol IN ({','.join('?' * len(symbols))}) AND a.direction IS NOT NULL
                        ORDER BY imp DESC, e.published_at DESC""", [iso(utcnow() - timedelta(hours=hours)), *TYPES, *symbols])
    out: dict[tuple, dict] = {}
    for r in rows:
        k = (r["story"] or f"#{r['id']}", r["symbol"])
        if k in out:
            out[k]["articles"] += 1
        else:
            out[k] = {"event_id": r["id"], "symbol": r["symbol"], "type": r["type"], "title": r["title"], "url": r["url"], "at": fmt_local(r["published_at"]), "published_at": r["published_at"],
                      "importance": r["imp"], "direction": r["dir"], "label": LABEL[r["dir"]], "summary": r["summary"], "story": k[0], "articles": 1}
    return list(out.values())


def _count(rows: list[dict]) -> dict:
    return {v: sum(r["direction"] == k for r in rows) for k, v in LABEL.items()}


def compute(weights: dict[str, float] | None = None) -> dict:
    from . import themes
    syms = held()
    weights = themes.positions() if weights is None else weights
    rows = stories(syms)
    by = {s: _count([r for r in rows if r["symbol"] == s]) | {"important_bearish": sum(r["symbol"] == s and r["direction"] == -1 and r["importance"] >= IMPORTANT for r in rows)} for s in syms}
    top, seen = [], set()
    for r in sorted(rows, key=lambda r: (-r["importance"], -weights.get(r["symbol"], 0))):       # stable: newest first inside
        if r["story"] not in seen:
            seen.add(r["story"])
            top.append(r | {"symbols": sorted({x["symbol"] for x in rows if x["story"] == r["story"]})})
    pending = db.query_one("SELECT COUNT(*) n FROM events e JOIN event_symbols s ON s.event_id = e.id WHERE e.status = 'pending' AND e.published_at >= ?"
                           + f" AND s.symbol IN ({','.join('?' * len(syms))})", [iso(utcnow() - timedelta(hours=HOURS)), *syms])["n"] if syms else 0
    missing = [_tr("{0} haber henüz analiz edilmedi", pending)] if pending else []
    quiet = [s for s in syms if not any(r["symbol"] == s for r in rows)]
    unique = {r["story"]: r for r in rows}
    return {"as_of": utcnow_iso(), "source": _tr(SOURCE), "hours": HOURS, "stories": len(unique), "counts": _count(list(unique.values())), "by_symbol": by, "top": top[:3], "no_news": quiet, "missing": missing}


# ── was the label right? ──────────────────────────────────

def wilson(hits: int, n: int, z: float = 1.96, digits: int = 1) -> tuple[float, float] | None:
    """Confidence interval of a share, in percent (z = 1.96: 95%)."""
    if not n:
        return None
    p, d = hits / n, 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round((mid - half) * 100, digits), round((mid + half) * 100, digits)


def stock_days() -> list[tuple[int, float]]:
    """(net label, mean +1 day change) per stock and New York day."""
    by: dict[tuple, list] = {}
    for r in db.query("SELECT p.symbol, p.chg_1d, a.direction, e.published_at FROM price_reactions p JOIN events e ON e.id = p.event_id JOIN analyses a ON a.event_id = e.id "
                      "WHERE e.type IN ('news','filing') AND p.chg_1d IS NOT NULL AND a.direction IS NOT NULL"):
        by.setdefault((r["symbol"], parse_dt(r["published_at"]).astimezone(config.NY_TZ).date()), []).append((r["direction"], r["chg_1d"]))
    out = []
    for v in by.values():
        net, chg = sum(d for d, _ in v), sum(c for _, c in v) / len(v)
        out.append(((net > 0) - (net < 0), chg))
    return out


_cal: dict = {}


def calibration(max_age: float = 1800) -> dict:
    key = (str(config.DB_PATH), db.query_one("SELECT COUNT(chg_1d) n FROM price_reactions")["n"])
    if _cal.get("key") == key and time.time() - _cal["at"] < max_age:
        return _cal["r"]
    rows = [(d, c) for d, c in stock_days() if c]
    up = sum(c > 0 for _, c in rows)
    out = {"as_of": utcnow_iso()[:10], "source": _tr(CAL_SOURCE), "stock_days": len(rows), "labels": {}, "missing": []}
    for d, name in ((1, "bullish"), (-1, "bearish")):
        own = [c for x, c in rows if x == d]
        hits = sum(c * d > 0 for c in own)
        ci, base = wilson(hits, len(own)), round((up if d > 0 else len(rows) - up) / len(rows) * 100, 1) if rows else None
        out["labels"][name] = {"n": len(own), "hits": hits, "hit_pct": round(hits / len(own) * 100, 1) if own else None, "ci95": ci, "base_rate_pct": base,
                               "avg_chg_1d_pct": round(sum(own) / len(own), 2) if own else None,
                               "verdict": "yetersiz" if len(own) < MIN_N else "ayirt_ediyor" if ci[0] > base else "tersine" if ci[1] < base else "ayirt_etmiyor"}
        if len(own) < MIN_N:
            out["missing"].append(_tr("{0} etiketi için {1} bağımsız gün var, en az {2} gerekir", name, len(own), MIN_N))
    out["note"] = _tr("Aynı hissenin aynı günkü haberleri tek gözlemdir. Taban oran, etiketsiz bakıldığında aynı yönde kapanan günlerin payıdır; isabet ancak onun üstündeyse bilgi taşır.")
    _cal.update(key=key, at=time.time(), r=out)
    return out


VERDICT_TR = {"yetersiz": N_("henüz yeterli gözlem yok"), "ayirt_ediyor": N_("taban orandan iyi"), "tersine": N_("taban orandan kötü"), "ayirt_etmiyor": N_("taban orandan ayırt edilemiyor")}


# ── signals, context ──────────────────────────────────────

def found(r: dict) -> tuple[list[dict], set]:
    out = [{"symbol": s, "key": "bearish_24h", "severity": 3, "value": c["important_bearish"], "threshold": BEARISH_AT, "crossed": f"bearish_24h>={BEARISH_AT}",
            "headline": _tr("{0}: son 24 saatte {1} önemli olumsuz gelişme.", s, c["important_bearish"])} for s, c in r["by_symbol"].items() if c["important_bearish"] >= BEARISH_AT]
    return out, {(s, "bearish_24h") for s in r["by_symbol"]}


def run() -> dict:
    r = compute()
    f, checked = found(r)
    signals.sync(KIND, f, checked, as_of=r["as_of"])
    signals.drop_symbols(KIND, r["by_symbol"])
    return r


def headline(r: dict) -> str:
    c = r["counts"]
    return _tr("Son 24 saatte pozisyonlarla ilgili {0} gelişme: {1} olumlu, {2} karışık, {3} olumsuz.", r["stories"], c["bullish"], c["karisik"], c["bearish"])


def context_block() -> dict:
    r = compute()
    keep = ("symbols", "title", "summary", "at", "importance", "label", "url", "articles")
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=headline(r),
                         metrics={"counts": r["counts"], "by_symbol": r["by_symbol"], "top": [{k: x[k] for k in keep} for x in r["top"]], "no_news": r["no_news"]}, next_check=None, missing=r["missing"])


def calibration_block() -> dict:
    r = calibration()
    a, b = r["labels"]["bullish"], r["labels"]["bearish"]
    head = _tr("Haber etiketi isabeti (+1 gün): olumlu %{0} (n={1}, taban %{2}), olumsuz %{3} (n={4}, taban %{5}).", tr_n(a["hit_pct"], 0), a["n"], tr_n(a["base_rate_pct"], 0), tr_n(b["hit_pct"], 0), b["n"],
               tr_n(b["base_rate_pct"], 0)) if r["stock_days"] else _tr("Haber etiketi isabeti için henüz gözlem yok.")
    return signals.block(as_of=r["as_of"], source=r["source"], severity=0, headline=head, metrics=r["labels"], next_check=None, missing=r["missing"], note=r["note"])
