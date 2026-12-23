"""Protection: how risky the market is, how fragile this portfolio is, and what insurance would cost today.

`borsa-radar protect --json`, page /portfolio/koruma. Everything is arithmetic on stored prices and free Yahoo
option quotes. It is a calculation, not an order: nothing is sent to a broker and no trade is suggested.

  market risk  0-100   regime score (50%), VIX level (25%), credit (25%)
  fragility    0-100   top-3 weight, theme weight, volatility vs S&P 500, average correlation, overheated share
A part without data is left out, the remaining weights are scaled up and the part is named in `missing`.
"""

from __future__ import annotations

import json
import logging
import math
import statistics
from datetime import date, datetime, timedelta

from . import config, db, portfolio, prices, signals, stockdata as sd, technicals
from .i18n import N_, _tr
from .util import iso, tr_n, utcnow, utcnow_iso

log = logging.getLogger(__name__)
KIND = "protect"
WINDOW, MIN_OBS = 120, 60
SHOCKS = (-2, -5, -10)
COVERS = (25, 50, 75)
FRAGILE_AT, MARKET_AT, EARNINGS_AT = 70, 60, 15
OTM, EXPIRY_DAYS, EXPIRY_RANGE = 0.95, 45, (25, 80)
SOURCE = N_("radar defteri, Yahoo günlük kapanış ve opsiyon fiyatları, radar rejim")


def lin(v: float | None, lo: float, hi: float) -> float | None:
    """lo → 0, hi → 100, clamped."""
    return None if v is None else max(0.0, min(100.0, (v - lo) / (hi - lo) * 100))


def combine(parts: dict[str, dict], need: int) -> tuple[float | None, list[str]]:
    """Weighted mean over the parts that have a score; None when fewer than `need` do."""
    ok = {k: p for k, p in parts.items() if p["score"] is not None}
    missing = [p["name"] for k, p in parts.items() if k not in ok]
    if len(ok) < need:
        return None, missing
    return sum(p["score"] * p["weight"] for p in ok.values()) / sum(p["weight"] for p in ok.values()), missing


def _part(name: str, value, score, weight: float, unit: str = "") -> dict:
    return {"name": name, "value": None if value is None else round(value, 2), "score": None if score is None else round(score, 1), "weight": weight, "unit": unit}


def market_risk(reg: dict | None, hy_oas: float | None) -> dict:
    comps = (reg or {}).get("comps") or {}
    vix = ((comps.get("vol") or {}).get("levels") or {}).get("vix")
    credit = (comps.get("credit") or {}).get("score")
    c = [x for x in (None if credit is None else 100 - credit, lin(hy_oas, 3, 8)) if x is not None]
    parts = {"regime": _part(_tr("Rejim (100 - puan)"), (reg or {}).get("overall"), None if not reg or reg.get("overall") is None else 100 - reg["overall"], 0.5),
             "vix": _part("VIX", vix, lin(vix, 12, 40), 0.25),
             "credit": _part(_tr("Kredi (HYG/LQD ve HY primi)"), hy_oas if hy_oas is not None else credit, statistics.mean(c) if c else None, 0.25)}
    s, miss = combine(parts, 2)
    return {"score": None if s is None else round(s, 1), "parts": parts, "missing": miss, "as_of": (reg or {}).get("day")}


def fragility(top3: float | None, theme: float | None, vol_ratio: float | None, corr: float | None, hot: float | None) -> dict:
    parts = {"top3": _part(_tr("İlk 3 pozisyonun payı"), top3, lin(top3, 30, 80), 0.25, "%"),
             "theme": _part(_tr("En büyük temanın payı"), theme, lin(theme, 20, 70), 0.25, "%"),
             "vol": _part(_tr("Oynaklık / S&P 500 oynaklığı"), vol_ratio, lin(vol_ratio, 1, 3), 0.2, "x"),
             "corr": _part(_tr("Ortalama korelasyon"), corr, lin(corr, 0.1, 0.7), 0.15),
             "hot": _part(_tr("Aşırı ısınmış pozisyonların payı"), hot, lin(hot, 0, 50), 0.15, "%")}
    s, miss = combine(parts, 3)
    return {"score": None if s is None else round(s, 1), "parts": parts, "missing": miss}


def theme_group(corr: dict | None, weights_pct: dict[str, float], edge: float) -> tuple[float, str] | tuple[None, None]:
    """The heaviest group around one holding: that holding plus everything correlated with it directly. (Risk clusters chain
    A-B-C together even when A and C are unrelated, which would call almost any growth portfolio one theme.)"""
    best = (None, None)
    for i, s in enumerate((corr or {}).get("symbols") or []):
        g = [t for j, t in enumerate(corr["symbols"]) if i == j or corr["matrix"][i][j] >= edge]
        w = sum(weights_pct.get(t, 0) for t in g)
        if len(g) > 1 and (best[0] is None or w > best[0]):
            best = (w, ", ".join(sorted(g, key=lambda t: -weights_pct.get(t, 0))))
    return best


# ── beta and volatility at today's weights ────────────────

def returns(symbol: str, days: list[str]) -> list[float | None]:
    """Close-to-close returns on `days` (len(days) - 1 values); None where either close is missing on that very day."""
    rows = {b["day"]: b["adj_close"] or b["close"] for b in prices.bars(symbol, days[0]) if b["close"]}
    return [rows[b] / rows[a] - 1 if a in rows and b in rows else None for a, b in zip(days, days[1:])]


def beta(r: list, f: list) -> float | None:
    p = [(a, b) for a, b in zip(r, f) if a is not None and b is not None]
    if len(p) < MIN_OBS:
        return None
    mx, my = statistics.mean(b for _, b in p), statistics.mean(a for a, _ in p)
    var = sum((b - mx) ** 2 for _, b in p)
    return sum((a - my) * (b - mx) for a, b in p) / var if var else None


def exposures(weights: dict[str, float], days: list[str]) -> dict:
    """weights: symbol → fraction of the whole portfolio. Beta to QQQ and SPY = weighted sum of each holding's own 120-day beta.
    A holding with fewer than MIN_OBS days is not guessed: it is listed and lowers `coverage_pct`."""
    rets = {s: returns(s, days) for s in {*weights, "QQQ", "SPY", "^GSPC"}}
    b = {ix: {s: beta(rets[s], rets[ix]) for s in weights} for ix in ("QQQ", "SPY")}
    short = [s for s in weights if b["QQQ"][s] is None]
    known = {s: w for s, w in weights.items() if s not in short}
    tot = sum(weights.values())
    daily = [sum(w * rets[s][i] for s, w in known.items()) for i in range(len(days) - 1) if known and all(rets[s][i] is not None for s in known)]
    vol = statistics.stdev(daily) if len(daily) >= MIN_OBS else None
    spx = [x for x in rets["^GSPC"] if x is not None]
    spx_vol = statistics.stdev(spx) if len(spx) >= MIN_OBS else None
    return {"beta": {ix: sum(w * b[ix][s] for s, w in known.items()) if known and all(b[ix][s] is not None for s in known) else None for ix in b},
            "by_symbol": {s: None if b["QQQ"][s] is None else round(b["QQQ"][s], 2) for s in weights}, "daily_vol": vol, "spx_daily_vol": spx_vol,
            "coverage_pct": round(sum(known.values()) / tot * 100, 1) if tot else None, "short_history": short, "days": len(daily)}


# ── option hedges ─────────────────────────────────────────

def pick_expiry(expiries: list[str], today: date, target: int = EXPIRY_DAYS) -> str | None:
    ok = [(abs((date.fromisoformat(e) - today).days - target), e) for e in expiries
          if EXPIRY_RANGE[0] <= (date.fromisoformat(e) - today).days <= EXPIRY_RANGE[1]]
    return min(ok)[1] if ok else None


def index_chain(symbol: str, ttl_minutes: float = 60) -> sd.Fetched:
    """One expiry about 45 days out (QQQ/SPY list daily expiries, so the shared chain helper would stop within two weeks)."""
    def fn():
        import yfinance as yf
        with sd._yf_lock:
            t = yf.Ticker(symbol)
            exp = pick_expiry(list(t.options or []), datetime.now(config.NY_TZ).date())
            if not exp:
                return None
            ch, spot = t.option_chain(exp), t.fast_info.last_price

        def rows(df):
            return [{"strike": sd._clean(r["strike"]), "bid": sd._clean(r.get("bid")), "ask": sd._clean(r.get("ask")), "last": sd._clean(r.get("lastPrice")),
                     "iv": sd._clean(r.get("impliedVolatility"))} for _, r in df.iterrows()]
        return {"spot": sd._clean(spot), "expiry": exp, "calls": rows(ch.calls), "puts": rows(ch.puts)}
    return sd._cached(f"yahoo:hedge:{symbol}", _tr("Yahoo opsiyon zinciri"), timedelta(minutes=ttl_minutes), fn)


def quote(r: dict) -> tuple[float | None, str | None]:
    """(price, basis): the ask is what a buyer pays and the bid what a seller gets, so the mid is only the middle of a real market."""
    if r.get("bid") and r.get("ask") and r["ask"] >= r["bid"] > 0:
        return (r["bid"] + r["ask"]) / 2, "mid"
    return (r["last"], "last") if r.get("last") else (None, None)


def hedge(symbol: str, chain: dict, exposure_usd: float, total: float, stock_value: float) -> dict | None:
    """Puts about 5% out of the money for 25 / 50 / 75% of the index-equivalent exposure, a collar and the plain alternative."""
    spot = chain["spot"]
    puts = [r | {"px": quote(r)[0], "basis": quote(r)[1]} for r in chain["puts"] if r["strike"] and r["strike"] <= spot]
    puts = [r for r in puts if r["px"]]
    if not puts or exposure_usd <= 0:
        return None
    put = min(puts, key=lambda r: abs(r["strike"] - OTM * spot))
    calls = [r | {"px": quote(r)[0]} for r in chain["calls"] if r["strike"] and r["strike"] > spot * 1.005]
    calls = [r for r in calls if r["px"]]
    call = min(calls, key=lambda r: abs(r["px"] - put["px"])) if calls else None
    out = []
    for c in COVERS:
        exact = exposure_usd * c / 100 / (spot * 100)
        n = round(exact)
        cost = n * put["px"] * 100
        row = {"cover_pct": c, "contracts": n, "contracts_exact": round(exact, 2), "feasible": n >= 1,
               "cost_usd": round(cost) if n else None, "cost_pct": round(cost / total * 100, 2) if n else None,
               "real_cover_pct": round(n * spot * 100 / exposure_usd * 100) if n else None,
               "collar": None, "reduce_instead": {"usd": round(stock_value * c / 100), "note": _tr("Aynı duyarlılık düşüşü için her pozisyonu bu oranda küçültmek gerekirdi; opsiyon primi yok, vergi etkisi olabilir.")}}
        if n >= 1:
            drop = {s: exposure_usd * s / 100 for s in SHOCKS}
            row["at_expiry"] = [{"index_pct": s, "unhedged_usd": round(v), "hedged_usd": round(v + max(0.0, put["strike"] - spot * (1 + s / 100)) * 100 * n - cost)} for s, v in drop.items()]
            if row["real_cover_pct"] > 1.25 * c:
                row["note"] = _tr("Tam sayı kontrat istenen %{0} yerine %{1} koruma verir.", c, row["real_cover_pct"])
            if call:
                net = (put["px"] - call["px"]) * 100 * n
                row["collar"] = {"call_strike": call["strike"], "call_price": round(call["px"], 2), "net_cost_usd": round(net), "net_cost_pct": round(net / total * 100, 2),
                                 "upside_capped_above_pct": round((call["strike"] / spot - 1) * 100, 1)}
        else:
            row["note"] = _tr("Bu oran 1 kontratın yarısından küçük; tam sayı kontratla kurulamaz.")
        out.append(row)
    return {"index": symbol, "spot": round(spot, 2), "expiry": chain["expiry"], "strike": put["strike"], "put_price": round(put["px"], 2), "price_basis": put["basis"],
            "strike_vs_spot_pct": round((put["strike"] / spot - 1) * 100, 1), "exposure_usd": round(exposure_usd),
            "one_contract_covers_pct": round(spot * 100 / exposure_usd * 100), "options": out}


# ── events ────────────────────────────────────────────────

def events(weights_pct: dict[str, float], days: int = 14) -> tuple[list[dict], dict]:
    """Next 14 days: big macro releases and the holdings' earnings with their weight; and the earnings weight of the next 7 days."""
    now = utcnow()
    out = []
    for r in db.query("SELECT key, name, release_at, importance FROM macro_calendar WHERE release_at >= ? AND release_at <= ? ORDER BY release_at",
                      (iso(now), iso(now + timedelta(days=days)))):
        sym = r["key"].split(":", 1)[1] if r["key"].startswith("earnings:") else None
        if sym and sym not in weights_pct or not sym and r["importance"] < 4:
            continue
        out.append({"at": r["release_at"], "what": r["name"], "kind": "earnings" if sym else "macro", "symbol": sym,
                    "weight_pct": round(weights_pct[sym], 1) if sym else None})
    limit = iso(now + timedelta(days=7))
    week = {e["symbol"]: e["weight_pct"] for e in out if e["symbol"] and e["at"] <= limit}
    return out, {"weight_pct": round(sum(week.values()), 1), "symbols": sorted(week, key=lambda s: -week[s])}


# ── all together ──────────────────────────────────────────

def compute(with_options: bool = True) -> dict | None:
    from . import karar, regime, risk as risk_mod
    led = portfolio.build()
    pos = [p for p in portfolio.positions(led=led) if p["value"] > 1] if led.days else []
    if not pos:
        return None
    total, missing = led.total[-1]["value"], []
    w: dict[str, float] = {}
    opts = [p for p in pos if p["asset"] == "option"]
    for p in pos:
        if p["asset"] != "option":
            w[p["symbol"]] = w.get(p["symbol"], 0) + p["value"] / total
    if opts:
        missing.append(_tr("{0} opsiyon pozisyonu hesaba katılmadı", len(opts)))
    stock_value = sum(w.values()) * total
    cal = [d for d in prices.series(config.CALENDAR_SYMBOL).days if d <= led.days[-1]]
    x = exposures(w, cal[-(WINDOW + 1):])
    if x["short_history"]:
        missing.append(_tr("{0} günden kısa fiyat geçmişi: {1} (beta ve oynaklık dışında)", MIN_OBS, ", ".join(x["short_history"])))
    risk = karar._risk_offline(led) or {}
    group = theme_group(risk.get("corr"), {s: v * 100 for s, v in w.items()}, risk_mod.CORR_EDGE)
    themes = ([group] if group[0] is not None else []) + [(v, k) for k, v in risk.get("industries") or [] if k != "—"]
    theme = max(themes, default=(None, None))
    hot, judged = [], 0.0
    for s, wi in w.items():
        t = technicals.snapshot(s)
        if t and t["rsi14"] is not None:
            judged += wi
            if t["rsi14"] > 70 or (t["sma50"] and t["price"] > 1.25 * t["sma50"]):
                hot.append(s)
    hot_pct = sum(w[s] for s in hot) / judged * 100 if judged else None
    ratio = x["daily_vol"] / x["spx_daily_vol"] if x["daily_vol"] and x["spx_daily_vol"] else None
    top3 = sum(sorted(w.values(), reverse=True)[:3]) * 100
    frag = fragility(top3, theme[0], ratio, risk.get("avg_corr"), hot_pct)
    frag["theme"], frag["overheated"] = theme[1], hot
    hy = db.query_one("SELECT value FROM macro_series WHERE series = 'BAMLH0A0HYM2' ORDER BY day DESC LIMIT 1")
    mkt = market_risk(regime.latest(), hy["value"] if hy else None)
    missing += frag["missing"] + mkt["missing"]
    bq = x["beta"]["QQQ"]
    losses = [{"qqq_pct": s, "usd": round(total * bq * s / 100), "pct": round(bq * s, 1)} for s in SHOCKS] if bq is not None else None
    band = None
    if x["daily_vol"]:
        one = x["daily_vol"] * total
        band = {"typical_usd": round(one), "wide_usd": round(2 * one), "typical_pct": round(x["daily_vol"] * 100, 2),
                "note": _tr("Günlerin yaklaşık üçte ikisi ± tipik, yüzde 95'i ± geniş bandın içinde kalır (120 gün, bugünkü ağırlıklar).")}
    ev, week = events({s: v * 100 for s, v in w.items()})
    hedges, stamps = {}, []
    if with_options:
        for ix in ("QQQ", "SPY"):
            f = index_chain(ix)
            b = x["beta"][ix]
            h = hedge(ix, f.data, total * b, total, stock_value) if f and b else None
            if h:
                hedges[ix] = h | {"quoted_at": f.fetched_at, "stale": f.stale}
                stamps.append(sd.stamp(f, f"Yahoo {ix}"))
            else:
                missing.append(_tr("{0} opsiyon fiyatları", ix))
    else:
        missing.append(_tr("opsiyon fiyatları"))
    return {"as_of": led.days[-1], "created_at": utcnow_iso(), "source": _tr(SOURCE), "sources": stamps, "portfolio_usd": round(total), "stock_pct": round(stock_value / total * 100, 1),
            "market_risk": mkt, "fragility": frag, "beta_qqq_120d": None if bq is None else round(bq, 2),
            "beta_spy_120d": None if x["beta"]["SPY"] is None else round(x["beta"]["SPY"], 2), "beta_by_symbol": x["by_symbol"], "beta_coverage_pct": x["coverage_pct"],
            "loss_if_qqq": losses, "daily_band": band, "events_14d": ev, "earnings_7d": week, "hedges": hedges, "missing": list(dict.fromkeys(missing)),
            "note": _tr("Hesaptır, emir ya da öneri değildir. Kayıp tahminleri ortalama ilişkiye dayanır; sert düşüşte gerçek kayıp daha büyük olabilir.")}


def found(r: dict) -> tuple[list[dict], set]:
    out, checked = [], set()
    f, m, e = r["fragility"]["score"], r["market_risk"]["score"], r["earnings_7d"]
    if f is not None:
        checked.add(("", "fragility"))
        if f >= FRAGILE_AT:
            out.append({"symbol": None, "key": "fragility", "severity": 2, "value": f, "threshold": FRAGILE_AT, "crossed": f"fragility>={FRAGILE_AT}",
                        "headline": _tr("Portföy kırılganlığı {0}/100 (eşik {1}).", tr_n(f, 0), FRAGILE_AT)})
    if m is not None:
        checked.add(("", "market_risk"))
        if m >= MARKET_AT:
            out.append({"symbol": None, "key": "market_risk", "severity": 3, "value": m, "threshold": MARKET_AT, "crossed": f"market_risk>={MARKET_AT}",
                        "headline": _tr("Piyasa riski {0}/100 (eşik {1}).", tr_n(m, 0), MARKET_AT)})
    checked.add(("", "earnings_week"))
    if e["weight_pct"] > EARNINGS_AT:
        out.append({"symbol": None, "key": "earnings_week", "severity": 2, "value": e["weight_pct"], "threshold": EARNINGS_AT, "crossed": f"earnings_7d>{EARNINGS_AT}%",
                    "headline": _tr("7 gün içinde bilanço açıklayacakların ağırlığı %{0}: {1}.", tr_n(e["weight_pct"], 1), ", ".join(e["symbols"])), "payload": e})
    return out, checked


def run(with_options: bool = True) -> dict | None:
    r = compute(with_options)
    if not r:                                   # no positions: nothing to protect, nothing left to warn about
        signals.sync(KIND, [])
        return None
    prev = db.query_one("SELECT body FROM protect_history WHERE day < ? ORDER BY day DESC LIMIT 1", (r["as_of"],))
    if prev:
        p = json.loads(prev["body"])
        r["previous"] = {"as_of": p["as_of"], "fragility": p["fragility"]["score"], "market_risk": p["market_risk"]["score"], "beta_qqq_120d": p["beta_qqq_120d"]}
    db.execute("INSERT INTO protect_history(day, market_risk, fragility, beta_qqq, created_at, body) VALUES (?,?,?,?,?,?) "
               "ON CONFLICT(day) DO UPDATE SET market_risk=excluded.market_risk, fragility=excluded.fragility, beta_qqq=excluded.beta_qqq, "
               "created_at=excluded.created_at, body=excluded.body",
               (r["as_of"], r["market_risk"]["score"], r["fragility"]["score"], r["beta_qqq_120d"], r["created_at"], json.dumps(r, ensure_ascii=False, default=str)))
    f, checked = found(r)
    signals.sync(KIND, f, checked, as_of=r["as_of"])
    return r


def latest() -> dict | None:
    r = db.query_one("SELECT body FROM protect_history ORDER BY day DESC LIMIT 1")
    return json.loads(r["body"]) if r else None


def headline(r: dict) -> str:
    f, m, loss = r["fragility"]["score"], r["market_risk"]["score"], next((x for x in r["loss_if_qqq"] or [] if x["qqq_pct"] == -5), None)
    s = _tr("Piyasa riski {0}/100, portföy kırılganlığı {1}/100.", tr_n(m, 0), tr_n(f, 0))
    return s + (_tr(" QQQ %5 düşerse tahmini etki {0}$.", tr_n(loss["usd"], 0)) if loss else "")


def context_block() -> dict:
    r, nxt = latest(), signals.next_run((1, 2, 3, 4, 5), 2, 0)
    if not r:
        return signals.empty_block(_tr(SOURCE), "protect --json", nxt)
    hedges = {k: {"expiry": h["expiry"], "strike": h["strike"], "quoted_at": h["quoted_at"],
                  "options": [{f: o[f] for f in ("cover_pct", "contracts", "contracts_exact", "cost_usd", "cost_pct", "feasible")} for o in h["options"]]} for k, h in r["hedges"].items()}
    m = {"market_risk": r["market_risk"]["score"], "fragility": r["fragility"]["score"], "fragility_parts": {k: p["value"] for k, p in r["fragility"]["parts"].items()},
         "theme": r["fragility"]["theme"], "beta_qqq_120d": r["beta_qqq_120d"], "loss_if_qqq": r["loss_if_qqq"], "daily_band": r["daily_band"],
         "earnings_7d": r["earnings_7d"], "events_14d": r["events_14d"], "hedges": hedges, "previous": r.get("previous")}
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=headline(r), metrics=m, next_check=nxt, missing=r["missing"], note=r["note"])
