"""AI supply chain board (AiPulse): eight links from lithography to cooling. `borsa-radar ai-chain --json`, page /piyasa/temalar#zincir.

It shows where the market sees the bottleneck, not where it physically is: a link whose shares outrun the others usually has the
pricing power. Score 0-100 per link = 1-month return against SPY (35%), share above the 200-day average (25%), 1-year return (20%),
analyst changes of the last 30 days (20%, from the ratings the radar already collects). A part without data is left out, the
weights are scaled up and the part is named in `missing`.
"""

from __future__ import annotations

from datetime import timedelta

from . import db, signals, themes
from .i18n import N_, _tr
from .protect import combine, lin
from .util import iso, tr_n, utcnow, utcnow_iso

KIND = "ai_chain"
SOURCE = N_("themes.yaml yapay zekâ zinciri, Yahoo günlük kapanış, radar analist notları")
YEAR = 252
RATING_DAYS = 30


def ratings(symbols: list[str]) -> dict:
    """Upgrades and downgrades (notes and price targets) per link. Ratings are collected for followed stocks only."""
    q = ",".join("?" * len(symbols))
    followed = [r["symbol"] for r in db.query(f"SELECT symbol FROM tickers WHERE active = 1 AND symbol IN ({q})", symbols)]
    rows = db.query(f"SELECT symbol, direction FROM events WHERE type = 'rating' AND published_at >= ? AND symbol IN ({q})", [iso(utcnow() - timedelta(days=RATING_DAYS)), *symbols])
    up, down = sum((r["direction"] or 0) > 0 for r in rows), sum((r["direction"] or 0) < 0 for r in rows)
    return {"up": up, "down": down, "net": round((up - down) / (up + down), 2) if up + down else None, "covered": followed, "members": len(symbols)}


def link(key: str, t: dict, df) -> dict:
    b = themes.basket(key, t, df)
    year = themes.mean([themes._ret(df[s], YEAR) for s in t["symbols"] if s in df.columns], b["n"])
    r = ratings(t["symbols"])
    part = lambda name, v, s, w: {"name": name, "value": v, "score": None if s is None else round(s, 1), "weight": w}  # noqa: E731
    parts = {"momentum": part(_tr("1 ay, S&P 500'e göre"), b["vs_spy"]["1m"], lin(b["vs_spy"]["1m"], -15, 15), 0.35), "trend": part(_tr("200 günlük ortalama üstü oran"), b["above_200d_pct"], b["above_200d_pct"], 0.25),
             "year": part(_tr("1 yıllık getiri"), year, lin(year, -20, 100), 0.2), "ratings": part(_tr("analist değişimleri (30 gün)"), r["net"], lin(r["net"], -1, 1), 0.2)}
    score, missing = combine(parts, 3)
    return {k: b[k] for k in ("key", "name", "n", "no_data", "quadrant", "prev_quadrant", "above_200d_pct")} | {
        "symbols": t["symbols"], "ret_1m": b["returns"]["1m"], "ret_1y": year, "vs_spy_1m": b["vs_spy"]["1m"], "ratings": r, "score": None if score is None else round(score), "parts": parts, "missing": missing}


def compute() -> dict | None:
    df = themes.frame(themes.symbols())
    day = themes.common_day(df) if not df.empty else None
    if not day:
        return None
    df = df.loc[:day]
    links = [link(k, t, df) for k, t in themes.baskets("ai_chain").items()]
    held, own = themes.positions(), []
    for x in links:
        x["held"] = {s: round(held[s], 1) for s in x["symbols"] if s in held}
        own += x["held"]
    ranked = sorted((x for x in links if x["score"] is not None), key=lambda x: -x["score"])
    missing = [_tr("{0}: eksik bileşen {1}", x["name"], ", ".join(x["missing"])) for x in links if x["missing"]]
    missing += [_tr("{0}: fiyatı eksik üyeler {1}", x["name"], ", ".join(x["no_data"])) for x in links if x["no_data"]]
    missing.append(_tr("analist notları yalnız izlenen hisselerde toplanır ({0} / {1} üye)", sum(len(x["ratings"]["covered"]) for x in links), sum(x["n"] for x in links)))
    return {"as_of": day, "created_at": utcnow_iso(), "source": _tr(SOURCE), "links": links, "ranking": [x["key"] for x in ranked],
            "tightest": {k: ranked[0][k] for k in ("key", "name", "score")} if ranked else None, "weakest": {k: ranked[-1][k] for k in ("key", "name", "score")} if ranked else None,
            "portfolio_pct": round(sum(held[s] for s in set(own)), 1), "missing": missing,
            "note": _tr("Skor piyasanın darboğazı nerede gördüğünü ölçer (fiyat, trend, analist); fiziksel arz ölçümü ve öneri değildir.")}


def run() -> dict | None:
    r = compute()
    if not r:
        return None
    themes.save(KIND, r)
    if r["tightest"]:
        t = r["tightest"]          # a note, not a warning: the link's key is part of `crossed`, so a new leader is reported once
        signals.sync(KIND, [{"symbol": None, "key": "tightest", "severity": 1, "value": t["score"], "crossed": f"tightest={t['key']}",
                             "headline": _tr("Yapay zekâ zincirinde en güçlü halka: {0} ({1}/100).", t["name"], t["score"])}], as_of=r["as_of"])
    return r


def headline(r: dict) -> str:
    if not r["tightest"]:
        return _tr("Yapay zekâ zinciri: skor için yeterli veri yok.")
    return _tr("Yapay zekâ zincirinde en güçlü halka {0} ({1}/100), en zayıf {2} ({3}/100); portföyün %{4} kadarı zincirde.", themes.name(r["tightest"]["key"], "ai_chain"), r["tightest"]["score"],
               themes.name(r["weakest"]["key"], "ai_chain"),
               r["weakest"]["score"], tr_n(r["portfolio_pct"], 0))


def context_block() -> dict:
    r, nxt = themes.latest(KIND), signals.next_run((1, 2, 3, 4, 5), 4, 15)
    if not r:
        return signals.empty_block(_tr(SOURCE), "ai-chain --json", nxt)
    keep = ("key", "name", "score", "ret_1m", "ret_1y", "vs_spy_1m", "above_200d_pct", "quadrant", "ratings", "held")
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=headline(r),
                         metrics={"links": [{k: x[k] for k in keep} for x in r["links"]], "ranking": r["ranking"], "portfolio_pct": r["portfolio_pct"]}, next_check=nxt, missing=r["missing"], note=r["note"])
