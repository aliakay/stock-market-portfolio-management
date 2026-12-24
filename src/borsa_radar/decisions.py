"""Decision journal with a 30-day verdict. `borsa-radar karar-gunluk add|list|score --json`, page /tez/gunluk.

Written by the user: what I did (aldım, sattım) or only watch (izliyorum), and why. After 30 trading days the price answers:
bought = right above +2%, wrong below -2%; sold = the other way round; in between = no direction. "izliyorum" makes no claim, so it
gets the price change but no verdict. Prices are split-adjusted; the verdict is computed when read, never stored.
It does not touch the trades: writing "aldım" here records a reason, not a trade.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from . import config, db, prices, signals
from .i18n import N_, _tr
from .util import tr_n, utcnow_iso

KIND = "decisions"
SOURCE = N_("karar günlüğü, Yahoo günlük kapanış")
ACTIONS = {"aldım": N_("aldım"), "sattım": N_("sattım"), "izliyorum": N_("izliyorum")}
ALIAS = {"aldim": "aldım", "al": "aldım", "bought": "aldım", "buy": "aldım", "sattim": "sattım", "sat": "sattım", "sold": "sattım", "sell": "sattım", "izle": "izliyorum", "watch": "izliyorum", "watching": "izliyorum"}
HORIZON, BAND = 30, 2.0
MIN_N = 20
RECENT = 10                # trading days a fresh verdict stays an open signal
VERDICT_TR = {"isabet": N_("isabet"), "yanlis": N_("yanlış"), "yonsuz": N_("yönsüz (±%2)"), "bekliyor": N_("bekliyor"), "iddia_yok": N_("iddia yok"), "fiyat_yok": N_("fiyat yok")}


def _day(day: str | None) -> str:
    today = datetime.now(config.NY_TZ).date()
    try:
        d = date.fromisoformat(day) if day else today
    except ValueError:
        raise ValueError(_tr("tarih okunamadı: {0}", day)) from None
    if d > today:
        raise ValueError(_tr("tarih gelecekte olamaz"))
    return d.isoformat()


def _close(symbol: str, day: str) -> float | None:
    """The close as quoted on that day (stored closes are split-adjusted, so later splits are undone)."""
    s = prices.series(symbol)
    v = s.at(day) if s else None
    return v * prices.split_factor_after(symbol, day) if v else None


def add(symbol: str, action: str, reason: str, day: str | None = None, price: float | None = None) -> dict:
    symbol, action, reason = symbol.strip().upper(), action.strip().lower(), (reason or "").strip()
    action = ALIAS.get(action, action)
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-=^]{0,14}", symbol):
        raise ValueError(_tr("geçersiz sembol"))
    if action not in ACTIONS:
        raise ValueError(_tr("karar şunlardan biri olmalı: {0}", ", ".join(ACTIONS)))
    if not reason:
        raise ValueError(_tr("gerekçe boş olamaz"))
    if price is not None and price <= 0:
        raise ValueError(_tr("fiyat 0'dan büyük olmalı"))
    day = _day(day)
    if price is None:
        if not prices.series(symbol).days:
            prices.refresh([symbol])
        price = _close(symbol, day)
    rid = db.execute("INSERT INTO decisions(day, symbol, action, reason, price_at, created_at) VALUES (?,?,?,?,?,?)", (day, symbol, action, reason, price, utcnow_iso()))
    return score(db.query_one("SELECT * FROM decisions WHERE id = ?", (rid,)))


def delete(rid: int) -> bool:
    signals.resolve(KIND, "", f"score:{rid}")
    return db.execute("DELETE FROM decisions WHERE id = ?", (rid,)) > 0


def verdict(action: str, ret: float) -> str:
    if action == "izliyorum":
        return "iddia_yok"
    if abs(ret) <= BAND:
        return "yonsuz"
    return "isabet" if (ret > 0) == (action == "aldım") else "yanlis"


def score(r) -> dict:
    d = dict(r) | {"action_tr": _tr(ACTIONS[r["action"]]), "price_at": None if r["price_at"] is None else round(r["price_at"], 4)}
    cal = [x for x in prices.series(config.CALENDAR_SYMBOL).days if x > r["day"]]
    out = {"trading_days": len(cal), "verdict": "bekliyor", "return_pct": None, "spy_pct": None, "score_day": None, "days_left": max(0, HORIZON - len(cal)), "scored_ago": None}
    if r["price_at"] is None:
        out["verdict"] = "fiyat_yok"
    else:
        base = r["price_at"] / prices.split_factor_after(r["symbol"], r["day"])
        end = cal[HORIZON - 1] if len(cal) >= HORIZON else cal[-1] if cal else None
        s = prices.series(r["symbol"])
        v = s.at(end) if end and s else None
        if v and s.days[-1] >= end:
            out["return_pct"] = round((v / base - 1) * 100, 2)
            spy = prices.series(config.CALENDAR_SYMBOL)
            a, b = spy.at(r["day"]), spy.at(end)
            out["spy_pct"] = round((b / a - 1) * 100, 2) if a and b else None
            if len(cal) >= HORIZON:
                out |= {"verdict": verdict(r["action"], out["return_pct"]), "score_day": end, "scored_ago": len(cal) - HORIZON}
        elif len(cal) >= HORIZON:
            out["verdict"] = "fiyat_yok"
    return d | out | {"verdict_tr": _tr(VERDICT_TR[out["verdict"]])}


def list_(symbol: str | None = None) -> list[dict]:
    w, p = ("WHERE symbol = ?", [symbol.upper()]) if symbol else ("", [])
    return [score(r) for r in db.query(f"SELECT * FROM decisions {w} ORDER BY day DESC, id DESC", p)]


def summary(rows: list[dict]) -> dict:
    from .news_digest import wilson
    out = {}
    for a in ("aldım", "sattım"):
        done = [r for r in rows if r["action"] == a and r["verdict"] in ("isabet", "yanlis", "yonsuz")]
        hit, miss = (sum(r["verdict"] == v for r in done) for v in ("isabet", "yanlis"))
        out[a] = {"scored": len(done), "isabet": hit, "yanlis": miss, "yonsuz": len(done) - hit - miss, "hit_pct": round(hit / (hit + miss) * 100, 1) if hit + miss else None, "ci95": wilson(hit, hit + miss),
                  "avg_return_pct": round(sum(r["return_pct"] for r in done) / len(done), 2) if done else None}
    return out


def report(symbol: str | None = None) -> dict:
    rows = list_(symbol)
    s = summary(rows)
    missing = [_tr("{0} {1}: fiyat yok", r["symbol"], r["day"]) for r in rows if r["verdict"] == "fiyat_yok"]
    n = sum(x["isabet"] + x["yanlis"] for x in s.values())
    if rows and n < MIN_N:
        missing.append(_tr("isabet oranı için {0} sonuçlanmış karar var; {1} altında sonuç kanıt sayılmaz", n, MIN_N))
    return {"as_of": (prices.last_update() or {}).get("day"), "source": _tr(SOURCE), "horizon_trading_days": HORIZON, "neutral_band_pct": BAND, "summary": s, "decisions": rows, "missing": missing}


def run(fetch: bool = True) -> dict:
    """Nightly: fresh prices for the journal's stocks (they need not be followed); a verdict that became known is a note for a few days."""
    if fetch:
        prices.refresh([r["symbol"] for r in db.query("SELECT DISTINCT symbol FROM decisions WHERE day >= ?", ((date.today() - timedelta(days=90)).isoformat(),))])
    r = report()
    f = [{"symbol": "", "key": f"score:{x['id']}", "severity": 1, "value": x["return_pct"], "crossed": x["verdict"], "as_of": x["score_day"],
          "headline": _tr("{0} kararının 30 günlük sonucu ({1}, {2}): %{3}, {4}.", x["symbol"], x["action_tr"], x["day"], tr_n(x["return_pct"], 1, True), x["verdict_tr"])}
         for x in r["decisions"] if x["verdict"] in ("isabet", "yanlis", "yonsuz") and x["scored_ago"] <= RECENT]
    signals.sync(KIND, f)
    return r


def context_block() -> dict:
    nxt = signals.next_run((1, 2, 3, 4, 5), 1, 0)
    r = report()
    if not r["decisions"]:
        return signals.block(as_of=r["as_of"], source=r["source"], severity=0, headline=_tr("Karar günlüğü boş."), metrics={}, next_check=nxt, missing=[_tr("kayıtlı karar yok")])
    keep = ("id", "day", "symbol", "action", "reason", "price_at", "return_pct", "spy_pct", "verdict", "days_left")
    wait = sum(x["verdict"] == "bekliyor" for x in r["decisions"])
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=_tr("Karar günlüğü: {0} kayıt, {1} tanesi 30 günü bekliyor.", len(r["decisions"]), wait),
                         metrics={"summary": r["summary"], "recent": [{k: x[k] for k in keep} for x in r["decisions"][:15]]}, next_check=nxt, missing=r["missing"])
