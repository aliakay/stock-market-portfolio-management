"""Fair value board: every followed stock placed by valuation and trend, week by week.

Nothing is valued here: the fair value and the trend score come from the stock's scorecard (scorecard.fair_value, dim_trend). This module
keeps the last card of each week in `fair_value_weekly` and reports what moved. Cheap = the fair value is at or above the price; strong =
trend score of 50 or more. A stock without a fair value (ETF, loss-making without a price target) or with an old card is named in `missing`.
A fair value of low confidence, or one more than 100% away from the price, is shown as unverified (`verified` is false): it is in no
quadrant, no average and no quadrant signal.
"""

from __future__ import annotations

from datetime import date, timedelta

from . import db, scorecard, signals
from .i18n import N_, _tr
from .util import tr_n, utcnow_iso

KIND = "fairvalue"
STRONG = 50
UPSIDE_MOVE = 15.0      # points in a week
STALE_DAYS = 10
FAR = 100.0             # beyond this distance from the price a fair value counts as unverified
WEEKS = 12              # weeks of stored cards folded into the table on each run
QUADRANTS = {"ucuz_guclu": N_("Ucuz ve Güçlü"), "pahali_guclu": N_("Pahalı ama Güçlü"), "ucuz_kirik": N_("Ucuz ama Kırık"), "pahali_kirik": N_("Pahalı ve Kırık")}
SOURCE = N_("Borsa Radar karnesi (adil değer: analist hedefi, tarihsel F/K, büyüme ayarlı F/K medyanı; trend: Yahoo günlük kapanış)")


def quadrant(upside: float, trend: float) -> str:
    return ("ucuz" if upside >= 0 else "pahali") + ("_guclu" if trend >= STRONG else "_kirik")


def verified(upside: float, confidence: str | None) -> bool:
    return confidence in ("orta", "yüksek") and abs(upside) <= FAR


def week_of(day: str) -> str:
    """Monday of the week."""
    d = date.fromisoformat(day[:10])
    return (d - timedelta(days=d.weekday())).isoformat()


def book() -> tuple[set[str], set[str]]:
    """(held stocks and ETFs, everything followed)."""
    from . import portfolio
    held = {p["symbol"] for p in portfolio.positions() if p["asset"] != "option" and p["value"] > 1}
    return held, held | {t["symbol"] for t in db.active_tickers()}


def point(card: dict) -> dict | None:
    """The row of one scorecard, or None when it has no fair value or no trend score."""
    f = card.get("fair") or {}
    trend = next((d["score"] for d in card.get("dims") or [] if d["key"] == "trend"), None)
    if f.get("fair") is None or f.get("upside") is None or trend is None or not card["price"] or not card["as_of"]:
        return None
    return {"symbol": card["symbol"], "week": week_of(card["as_of"]), "day": card["as_of"][:10], "price": round(card["price"], 2), "fair": round(f["fair"], 2),
            "upside": round(f["upside"], 1), "trend": round(trend, 1), "confidence": f.get("confidence"), "quadrant": quadrant(f["upside"], trend)}


def store(symbols: set[str], today: date) -> None:
    rows = {}
    since = (today - timedelta(weeks=WEEKS)).isoformat()
    for s in symbols:
        for r in db.query("SELECT * FROM scorecards WHERE symbol = ? AND as_of >= ? ORDER BY as_of, id", (s, since)):
            p = point(scorecard.load(r))
            if p:
                rows[(s, p["week"])] = p                              # the last usable card of the week wins
    with db.tx() as c:
        c.executemany("INSERT INTO fair_value_weekly(symbol, week, day, price, fair, upside, trend, confidence, quadrant, created_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(symbol, week) DO UPDATE SET day=excluded.day, price=excluded.price, fair=excluded.fair, upside=excluded.upside, "
                      "trend=excluded.trend, confidence=excluded.confidence, quadrant=excluded.quadrant",
                      [(p["symbol"], p["week"], p["day"], p["price"], p["fair"], p["upside"], p["trend"], p["confidence"], p["quadrant"], utcnow_iso()) for p in rows.values()])


def average(xs: list[float]) -> dict:
    return {"n": len(xs), "upside": round(sum(xs) / len(xs), 1) if xs else None}


def history(symbols, weeks: int = WEEKS, today: date | None = None) -> dict:
    """The weekly course: every stock's stored weeks, and the average over the verified values of each week."""
    first = week_of(((today or date.today()) - timedelta(weeks=weeks - 1)).isoformat())
    by, per_week = {}, {}
    for r in db.query("SELECT * FROM fair_value_weekly WHERE week >= ? ORDER BY week", (first,)):
        if r["symbol"] not in symbols:
            continue
        ok = verified(r["upside"], r["confidence"])
        by.setdefault(r["symbol"], []).append({k: r[k] for k in ("week", "price", "fair", "upside", "trend", "quadrant")} | {"verified": ok})
        per_week.setdefault(r["week"], []).extend([r["upside"]] if ok else [])
    return {"weeks": sorted(per_week), "by_symbol": by, "average": [{"week": w} | average(per_week[w]) for w in sorted(per_week)]}


def compute(today: date | None = None) -> dict:
    """The board from the stored weeks; reads only."""
    today = today or date.today()
    held, followed = book()
    items, missing = [], []
    for s in sorted(followed):
        card = scorecard.latest(s)
        if card is None:
            missing.append(_tr("{0}: karne yok", s))
            continue
        now = point(card)
        if now is None:
            missing.append(_tr("{0}: adil değer ya da trend puanı hesaplanamıyor", s))
            continue
        if (today - date.fromisoformat(now["day"])).days > STALE_DAYS:
            missing.append(_tr("{0}: karne eski ({1})", s, now["day"]))
            continue
        rows = db.query("SELECT * FROM fair_value_weekly WHERE symbol = ? AND week <= ? ORDER BY week DESC LIMIT 2", (s, now["week"]))
        if not rows or rows[0]["week"] != now["week"]:
            missing.append(_tr("{0}: bu haftanın kaydı yok", s))
            continue
        cur = {k: rows[0][k] for k in ("symbol", "week", "day", "price", "fair", "upside", "trend", "confidence", "quadrant")}
        prev = rows[1] if len(rows) > 1 and (date.fromisoformat(cur["week"]) - date.fromisoformat(rows[1]["week"])).days == 7 else None
        items.append(cur | {"held": s in held, "quadrant_tr": _tr(QUADRANTS[cur["quadrant"]]),
                            "verified": verified(cur["upside"], cur["confidence"]),
                            "borderline": abs(cur["upside"]) < 3 or abs(cur["trend"] - STRONG) < 3,
                            "prev": {k: prev[k] for k in ("week", "price", "fair", "upside", "trend", "quadrant", "confidence")} if prev else None,
                            "upside_change": round(cur["upside"] - prev["upside"], 1) if prev else None})
        if not items[-1]["verified"]:
            missing.append(_tr("{0}: adil değer doğrulanamadı (güven {1}, uzaklık %{2})", s, _tr(cur["confidence"] or "—"), tr_n(cur["upside"], 0, True)))
    items.sort(key=lambda x: (not x["verified"], list(QUADRANTS).index(x["quadrant"]), -x["upside"]))
    return {"as_of": max((x["day"] for x in items), default=None), "source": _tr(SOURCE), "items": items,
            "quadrants": {q: [x["symbol"] for x in items if x["verified"] and x["quadrant"] == q] for q in QUADRANTS},
            "unverified": [x["symbol"] for x in items if not x["verified"]],
            "average": average([x["upside"] for x in items if x["verified"]]), "missing": missing,
            "note": _tr("Adil değer bir tahmindir. Güveni düşük ya da fiyattan %100'den uzak olanlar doğrulanamadı sayılır; kadrana ve ortalamaya girmez. Öneri değildir.")}


def found(r: dict) -> tuple[list[dict], set]:
    out, checked = [], set()
    for x in r["items"]:
        s, p = x["symbol"], x["prev"]
        if p is None:
            continue                                                  # no week to compare with: neither a change nor "no change"
        checked |= {(s, "quadrant"), (s, "upside")}
        base = {"symbol": s, "as_of": x["day"], "payload": {k: x[k] for k in ("week", "price", "fair", "trend", "confidence", "verified", "held", "borderline", "prev")}}
        if x["verified"] and verified(p["upside"], p["confidence"]) and x["quadrant"] != p["quadrant"]:
            out.append(base | {"key": "quadrant", "severity": 3 if x["quadrant"] == "pahali_kirik" else 2, "value": x["upside"], "threshold": None,
                               "crossed": f"{p['quadrant']}->{x['quadrant']}",
                               "headline": _tr("{0} kadran değiştirdi: {1} → {2} (adil değere uzaklık %{3}, trend {4}).", s, _tr(QUADRANTS[p["quadrant"]]),
                                               _tr(QUADRANTS[x["quadrant"]]), tr_n(x["upside"], 0, True), tr_n(x["trend"], 0))})
        if abs(x["upside_change"]) >= UPSIDE_MOVE:
            up = x["upside_change"] > 0
            out.append(base | {"key": "upside", "severity": 2 if x["verified"] else 1,      # a jump in an unverified value is a note, not a warning
                               "value": x["upside_change"], "threshold": UPSIDE_MOVE if up else -UPSIDE_MOVE,
                               "crossed": f"upside_1w{'>=+' if up else '<=-'}{UPSIDE_MOVE:g}pt @{x['week']}",      # the week: a second jump is news again
                               "headline": _tr("{0} adil değere uzaklığı bir haftada {1} puan değişti (%{2} → %{3}).", s, tr_n(x["upside_change"], 0, True),
                                               tr_n(p["upside"], 0, True), tr_n(x["upside"], 0, True))})
    return out, checked


def run(today: date | None = None) -> dict:
    today = today or date.today()
    followed = book()[1]
    store(followed, today)
    r = compute(today)
    f, checked = found(r)
    signals.sync(KIND, f, checked, as_of=r["as_of"])
    signals.drop_symbols(KIND, followed)
    return r


def context_block() -> dict:
    nxt = signals.next_run((5,), 2, 40)
    r = compute()
    if not r["items"]:
        return signals.empty_block(_tr(SOURCE), "fairvalue --json", nxt)
    keep = ("symbol", "day", "price", "fair", "upside", "upside_change", "trend", "confidence", "verified", "quadrant", "borderline")
    q = r["quadrants"]
    hist = history({x["symbol"] for x in r["items"]})
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0,
                         headline=_tr("{0} hisse: {1} ucuz ve güçlü, {2} pahalı ama güçlü, {3} ucuz ama kırık, {4} pahalı ve kırık, {5} doğrulanamadı.", len(r["items"]), *(len(q[k]) for k in QUADRANTS),
                                      len(r["unverified"])),
                         metrics={"quadrants": q, "unverified": r["unverified"], "average": r["average"], "average_by_week": hist["average"], "held": [{k: x[k] for k in keep} for x in r["items"] if x["held"]]}, next_check=nxt, missing=r["missing"])
