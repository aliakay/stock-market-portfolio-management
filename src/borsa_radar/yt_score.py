"""Speaker scorecard: what happened after the followed YouTube channels were positive or negative on a stock.

`borsa-radar yt karne --json`. Input: the stored video analyses (`yt_videos.analysis`).
  call      tone "olumlu" / "olumsuz" on a stock; "nötr" is no call. The speaker's own trades (aldı / sattı) are a separate table.
  start     the first complete close after the New York day of publication: the close of that day itself is never used
  result    the stock's return minus SPY's over 5 and 20 trading days, seen in the direction of the call; within ±2% = no direction
  repeats   the same channel, stock and direction within 10 trading days of a counted call is the same call
Everything is recomputed from the stored videos and closes; nothing is stored, no signal is written.
"""

from __future__ import annotations

from bisect import bisect_right

from . import config, db, portfolio, prices
from .earnings import complete_bars
from .i18n import N_, _tr
from .news_digest import wilson
from .youtube import _SYM

HORIZONS = (5, 20)
BAND, REPEAT_DAYS, MIN_N = 2.0, 10, 20
SOURCE = N_("YouTube video analizleri, Yahoo kapanış")
DIRECTION = {"olumlu": 1, "olumsuz": -1, "aldı": 1, "sattı": -1}
BENCH = config.CALENDAR_SYMBOL


def verdict(excess: float) -> str:
    """`excess` is already in the direction of the call."""
    return "yonsuz" if abs(excess) <= BAND else "isabet" if excess > 0 else "yanlis"


def calls(cal: list[str]) -> tuple[list[dict], int]:
    """Every counted call in time order, and the number of repeats left out."""
    out, repeats, last = [], 0, {}
    for v in db.query("""SELECT v.video_id, v.url, v.published_at, v.analysis, v.channel_id, c.name channel FROM yt_videos v JOIN yt_channels c USING(channel_id)
                         WHERE v.analysis IS NOT NULL AND v.published_at IS NOT NULL ORDER BY v.published_at, v.video_id"""):
        an, day = db.loads(v["analysis"], {}) or {}, portfolio.ny_day(v["published_at"])
        start = bisect_right(cal, day)                    # index of the first session after the publication day
        said = [("calls", s["symbol"], s.get("tone")) for s in an.get("stocks") or []] + [("own_trades", t["symbol"], t.get("action")) for t in an.get("own_trades") or []]
        for table, sym, what in said:
            if what not in DIRECTION:
                continue
            key = (table, v["channel_id"], sym, DIRECTION[what])
            if key in last and start - last[key] <= REPEAT_DAYS:
                repeats += 1
                continue
            last[key] = start
            out.append({"table": table, "channel": v["channel"], "symbol": sym, "call": what, "published": day, "url": v["url"], "start": start})
    return out, repeats


def _stale_split(sym: str, first: str) -> bool:
    """A split after the call whose older closes were not downloaded again: the stored series mixes two share bases."""
    return any(db.query_one("SELECT 1 FROM prices_daily WHERE symbol = ? AND day >= ? AND day < ? AND substr(updated_at, 1, 10) <= ? LIMIT 1", (sym, first, d, d))
               for d, _ in prices.split_factors(sym) if d > first)


def score(c: dict, cal: list[str], spy: dict[str, float], closes: dict[str, float], usable: bool = True) -> dict:
    """The results of one call per horizon. verdict: isabet | yanlis | yonsuz | bekliyor | fiyat_yok."""
    i, res = c["start"], {}
    a = cal[i] if i < len(cal) else None
    for h in HORIZONS:
        b = cal[i + h] if i + h < len(cal) else None
        x = {"verdict": "bekliyor", "excess_pct": None, "end": b}
        if a and (not usable or a not in closes or (b and b not in closes)):
            x["verdict"] = "fiyat_yok"
        elif b:
            ex = ((closes[b] / closes[a] - 1) - (spy[b] / spy[a] - 1)) * 100
            x |= {"excess_pct": round(ex, 2), "verdict": verdict(ex * DIRECTION[c["call"]])}
        res[str(h)] = x
    return {k: v for k, v in c.items() if k != "start"} | {"start_day": a, "start_close": closes.get(a) if a and usable else None, "results": res}


def summary(rows: list[dict], h: int) -> dict:
    xs = [(r["results"][str(h)], DIRECTION[r["call"]]) for r in rows]
    n = {v: sum(x["verdict"] == v for x, _ in xs) for v in ("isabet", "yanlis", "yonsuz", "bekliyor", "fiyat_yok")}
    done, sure = [x["excess_pct"] * d for x, d in xs if x["excess_pct"] is not None], n["isabet"] + n["yanlis"]
    return {"n": len(done)} | n | {"hit_pct": round(n["isabet"] / sure * 100, 1) if sure else None, "ci95": wilson(n["isabet"], sure),
                                   "avg_excess_pct": round(sum(done) / len(done), 2) if done else None, "status": "yetersiz" if len(done) < MIN_N else "yeterli"}


def _table(rows: list[dict]) -> list[dict]:
    """Per channel. Only channels with enough results on the longest horizon get a rank; the rest follow by name."""
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["channel"], []).append(r)
    out = [{"channel": ch, "rank": None, "calls": len(rs), "horizons": {str(h): summary(rs, h) for h in HORIZONS}} for ch, rs in by.items()]
    main = lambda x: x["horizons"][str(HORIZONS[-1])]  # noqa: E731
    enough = sorted((x for x in out if main(x)["status"] == "yeterli"), key=lambda x: -main(x)["avg_excess_pct"])
    for i, x in enumerate(enough, start=1):
        x["rank"] = i
    return enough + sorted((x for x in out if x["rank"] is None), key=lambda x: x["channel"])


def report() -> dict:
    bars = complete_bars(BENCH)
    cal, spy = [b["day"] for b in bars], {b["day"]: b["close"] for b in bars}
    found, repeats = calls(cal)
    rows, split = [], set()
    odd = sorted({c["symbol"] for c in found if not _SYM.match(c["symbol"])})      # own trades are free text: options, coins ...
    bench = [c for c in found if c["symbol"] == BENCH]
    for sym in sorted({c["symbol"] for c in found} - {BENCH, *odd}):
        mine, s = [c for c in found if c["symbol"] == sym], prices.series(sym)
        first = next((cal[c["start"]] for c in mine if c["start"] < len(cal)), None)
        if first and _stale_split(sym, first):
            split.add(sym)
        rows += [score(c, cal, spy, dict(zip(s.days, s.closes)), sym not in split) for c in mine]
    rows.sort(key=lambda r: (r["published"], r["symbol"]), reverse=True)
    missing = []
    if not cal:
        missing.append(_tr("SPY fiyatı yok"))
    missing += [_tr("{0}: bölünmeden önceki kapanışlar eski hisse adedine göre, ölçülmedi", s) for s in sorted(split)]
    missing += [_tr("{0}: fiyat bulunamadı", s) for s in sorted({r["symbol"] for r in rows if any(x["verdict"] == "fiyat_yok" for x in r["results"].values())} - split)]
    missing += [_tr("{0}: hisse sembolü değil, ölçülmedi", s) for s in odd]
    if bench:
        missing.append(_tr("{0} için {1} çağrı ölçülemez: kıyasın kendisi", BENCH, len(bench)))
    tables = {t: _table([r for r in rows if r["table"] == t]) for t in ("calls", "own_trades")}
    few = [x["channel"] for x in tables["calls"] if x["rank"] is None]
    if few:
        missing.append(_tr("{0} günlük sonucu {1} altında olan kanallar sıralanmaz: {2}", HORIZONS[-1], MIN_N, ", ".join(few)))
    return {"as_of": cal[-1] if cal else None, "source": _tr(SOURCE), "horizons_trading_days": list(HORIZONS), "neutral_band_pct": BAND, "min_n": MIN_N, "repeats_not_counted": repeats,
            "channels": tables["calls"], "own_trades": tables["own_trades"], "calls": rows, "missing": missing,
            "notes": [_tr("Fazla getiri hissenin getirisi eksi SPY'nin getirisidir; ortalamalar çağrının yönüne göredir (olumsuz çağrıda düşen hisse artı sayılır). Temettü hariç."),
                      _tr("İsabet yüzdesi yönsüz sonuçları saymaz; n hepsini sayar."), _tr("Geçmişin ölçümüdür; öneri değildir.")]}


def refresh_missing() -> list[str]:
    """Nightly: closes for the stocks whose calls still wait for a result or have no price. Returns what was asked for."""
    r = report()
    need = {c["symbol"] for c in r["calls"] if any(x["verdict"] in ("bekliyor", "fiyat_yok") for x in c["results"].values())}
    need = sorted(s for s in need if not (last := prices.last_update(s)) or last["day"] < (r["as_of"] or ""))
    if need:
        prices.refresh(need)
    return need
