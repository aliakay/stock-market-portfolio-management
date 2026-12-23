"""Piyasa Nabzı: daily market snapshot at one as-of day T.

Index cards (trend, Weinstein-style stage, RSI), macro tiles, realized vs
implied volatility with 1-year percentiles, momentum-factor stress,
distribution days, watchlist/portfolio movers, the macro calendar, Fed-related
prediction markets and the monthly options-expiry countdown.

`borsa-radar vol --json` / context block `volatility`: the VIX term structure, VVIX and the index IV Rank (vol_* below).
"""

from __future__ import annotations

import calendar
import logging
import math
from datetime import date, datetime, timedelta

import pandas as pd

from . import config, db, portfolio, prices, signals, technicals
from .collectors import kalshi, macro
from .util import parse_dt, tr_n
from .i18n import N_, _tr

log = logging.getLogger(__name__)
YIELDS = {"^TNX", "^IRX"}


def _num(v):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def _chg(s: pd.Series, n: int) -> float | None:
    s = s.dropna()
    if len(s) <= n or not s.iloc[-n - 1]:
        return None
    return float((s.iloc[-1] / s.iloc[-n - 1] - 1) * 100)


def stage(px: float, ma150: float, ma150_prev: float, ma150_long: float) -> tuple[int, str]:
    """Weinstein-style stage from the 30-week (≈150-day) average and its 20-day slope."""
    slope = (ma150 / ma150_prev - 1) * 100
    if px > ma150 and slope > 0.5:
        return 2, _tr("Yükseliş")
    if px < ma150 and slope < -0.5:
        return 4, _tr("Düşüş")
    if ma150 >= ma150_long:
        return 3, _tr("Tepe / dengelenme")
    return 1, _tr("Taban")


def hv_series(closes: pd.Series, n: int) -> pd.Series:
    lr = (closes / closes.shift(1)).apply(lambda x: math.log(x) if x and x > 0 else float("nan"))
    return lr.rolling(n).std() * math.sqrt(252) * 100


def pctile(s: pd.Series) -> float | None:
    s = s.dropna().iloc[-252:]
    if len(s) < 60:
        return None
    return float((s < s.iloc[-1]).sum() / (len(s) - 1) * 100)


def distribution_days(close: pd.Series, vol: pd.Series, n: int = 25) -> int | None:
    df = pd.DataFrame({"c": close, "v": vol}).dropna()
    if len(df) < n + 1:
        return None
    d = df.iloc[-(n + 1):]
    down = (d["c"] / d["c"].shift(1) - 1) <= -0.002
    heavier = d["v"] > d["v"].shift(1)
    return int((down & heavier).iloc[1:].sum())


def third_friday(y: int, m: int) -> date:
    c = calendar.Calendar()
    fridays = [d for d in c.itermonthdates(y, m) if d.month == m and d.weekday() == 4]
    return fridays[2]


def next_opex(today: date) -> dict:
    d = third_friday(today.year, today.month)
    if d < today:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        d = third_friday(y, m)
    bdays = sum(1 for k in range(1, (d - today).days + 1) if (today + timedelta(days=k)).weekday() < 5)
    return {"date": d.isoformat(), "triple": d.month in (3, 6, 9, 12), "t_minus": bdays}


def index_cards(m, i: int) -> list[dict]:
    out = []
    for sym, name in config.INDEX_ETFS.items():
        if sym not in m.close.columns:
            out.append({"symbol": sym, "name": name, "missing": True})
            continue
        s = m.close[sym].iloc[: i + 1].dropna()
        if len(s) < 200:
            out.append({"symbol": sym, "name": name, "missing": True})
            continue
        xs = list(s)
        px = xs[-1]
        s50, s200 = technicals.sma(xs, 50), technicals.sma(xs, 200)
        ma150, ma150p, ma150l = sum(xs[-150:]) / 150, sum(xs[-170:-20]) / 150, sum(xs[-250:-100]) / 150 if len(xs) >= 250 else sum(xs[:150]) / 150
        st, stl = stage(px, ma150, ma150p, ma150l)
        hi = max(xs[-252:])
        r = technicals.rsi(xs)
        trend = "BOĞA" if px > s200 and s50 > s200 else "AYI" if px < s200 and s50 < s200 else _tr("DİKKAT")
        read = (_tr("{0}; 30 haftalık ortalamaya göre %{1:+.1f}.", '50G ve 200G üstünde' if px > s50 and px > s200 else '50G altında, 200G üstünde' if px > s200 else '50G üstünde, 200G altında' if px > s50 else '50G ve 200G altında', (px / ma150 - 1) * 100))
        out.append({"symbol": sym, "name": name, "price": px, "chg1": technicals.ret(xs, 1), "chg5": technicals.ret(xs, 5),
                    "chg20": technicals.ret(xs, 20), "sma50": s50, "sma200": s200, "hi52": hi, "from_hi": (px / hi - 1) * 100,
                    "rsi": r, "stage": st, "stage_label": stl, "trend": trend, "read": read,
                    "tone": "pos" if trend == "BOĞA" else "neg" if trend == "AYI" else "warn"})
    return out


def macro_tiles(m, i: int) -> list[dict]:
    out = []
    for sym, name in config.MACRO_PROXIES.items():
        if sym not in m.close.columns:
            out.append({"symbol": sym, "name": name, "value": None})
            continue
        s = m.close[sym].iloc[: i + 1].dropna()
        if s.empty:
            out.append({"symbol": sym, "name": name, "value": None})
            continue
        row = {"symbol": sym, "name": name, "value": float(s.iloc[-1]), "yield": sym in YIELDS}
        if sym in YIELDS and len(s) > 20:
            row.update(d1=float((s.iloc[-1] - s.iloc[-2]) * 100), d5=float((s.iloc[-1] - s.iloc[-6]) * 100), d20=float((s.iloc[-1] - s.iloc[-21]) * 100))
        else:
            row.update(d1=_chg(s, 1), d5=_chg(s, 5), d20=_chg(s, 20))
        out.append(row)
    return out


def volatility(m, i: int) -> dict:
    rows = []
    implied = {"SPY": "^VIX", "QQQ": "^VXN"}
    for sym in ("SPY", "QQQ", "SMH"):
        if sym not in m.close.columns:
            continue
        c = m.close[sym].iloc[: i + 1].dropna()
        h10, h20 = hv_series(c, 10), hv_series(c, 20)
        if h20.dropna().empty:
            continue
        r = {"symbol": sym, "hv10": _num(h10.iloc[-1]), "hv20": _num(h20.iloc[-1]), "hv20_5d": _num(h20.iloc[-6]) if len(h20) > 6 else None,
             "hv20_pct": pctile(h20), "hv20_lo": _num(h20.iloc[-252:].min()), "hv20_hi": _num(h20.iloc[-252:].max())}
        iv = implied.get(sym)
        if iv and iv in m.close.columns:
            v = m.close[iv].iloc[: i + 1].dropna()
            r.update(iv_sym=iv.lstrip("^"), iv=_num(v.iloc[-1]), iv_5d=_num(v.iloc[-6]) if len(v) > 6 else None, iv_pct=pctile(v))
        r["hot"] = r["hv10"] is not None and r["hv20"] is not None and r["hv10"] > r["hv20"]
        rows.append(r)
    stress = None
    if {"MTUM", "SPY"} <= set(m.close.columns):
        mt = hv_series(m.adj["MTUM"].iloc[: i + 1].dropna(), 60)
        sp = hv_series(m.adj["SPY"].iloc[: i + 1].dropna(), 60)
        ratio = (mt / sp).dropna()
        vr = None
        if {"^VXN", "^VIX"} <= set(m.close.columns):
            vr = _num((m.close["^VXN"].iloc[i]) / m.close["^VIX"].iloc[i])
        if not ratio.empty:
            rv = float(ratio.iloc[-1])
            stress = {"ratio": rv, "pct": pctile(ratio), "mtum_vol": _num(mt.iloc[-1]), "spy_vol": _num(sp.iloc[-1]), "vxn_vix": vr,
                      "level": _tr("AŞIRI STRES") if rv > 1.9 else _tr("Norm üstü") if rv > 1.6 else "Normal" if rv >= 1.2 else "Sakin"}
    hot = sum(r["hot"] for r in rows)
    result = (_tr("{0} fonun {1}'ünde son 10 gün, son 20 günden sert.", len(rows), hot) if rows else _tr("Oynaklık doğrulanamadı."))
    spy = next((r for r in rows if r["symbol"] == "SPY"), None)
    if spy and spy.get("iv") is not None and spy["hv20"] is not None:
        result += (_tr(" Opsiyon piyasası önümüzdeki ayı son 20 günden sakin fiyatlıyor (VIX < HV20).") if spy["iv"] < spy["hv20"]
                   else _tr(" Opsiyon piyasası önümüzdeki ayı son 20 günden oynak fiyatlıyor (VIX > HV20)."))
    return {"rows": rows, "stress": stress, "result": result}


def movers(day: str) -> list[dict]:
    syms = {p["symbol"] for p in portfolio.positions() if p["asset"] == "stock"} | {t["symbol"] for t in db.active_tickers()}
    held = {p["symbol"] for p in portfolio.positions()}
    out = []
    for s in syms:
        bs = [b for b in prices.bars(s, (date.fromisoformat(day) - timedelta(days=40)).isoformat()) if b["day"] <= day and b["close"]]
        if len(bs) < 6 or bs[-1]["day"] != day:
            continue
        c = [b["close"] for b in bs]
        v = [b["volume"] or 0 for b in bs]
        avgv = sum(v[-21:-1]) / max(1, len(v[-21:-1]))
        out.append({"symbol": s, "price": c[-1], "chg1": (c[-1] / c[-2] - 1) * 100, "chg5": (c[-1] / c[-6] - 1) * 100,
                    "vol_x": v[-1] / avgv if avgv else None, "held": s in held})
    return sorted(out, key=lambda r: -abs(r["chg1"]))


def calendar_rows(days: int = 10) -> list[dict]:
    out = []
    for r in macro.upcoming(24 * days):
        if (r["importance"] or 0) >= 3:
            out.append({"name": r["name"], "key": r["key"], "at": parse_dt(r["release_at"]).astimezone(config.LOCAL_TZ), "importance": r["importance"]})
    return out


def fed_context() -> dict:
    nxt = db.query_one("SELECT release_at FROM macro_calendar WHERE key = 'fomc' AND release_at >= ? ORDER BY release_at LIMIT 1",
                       (datetime.now(config.LOCAL_TZ).astimezone().isoformat()[:10],))
    groups = [g for g in kalshi.overview() if g["series"] in ("KXFEDDECISION", "KXRATECUTCOUNT")]
    return {"next_fomc": parse_dt(nxt["release_at"]).astimezone(config.LOCAL_TZ) if nxt else None, "kalshi": groups[:3]}


def build(m, i: int | None = None) -> dict:
    i = len(m.days) - 1 if i is None else i
    day = m.days[i]
    idx = index_cards(m, i)
    up = [c for c in idx if not c.get("missing") and c["stage"] == 2]
    top = [c for c in idx if not c.get("missing") and c["stage"] == 3]
    dist = {}
    for s in ("SPY", "QQQ"):
        if s in m.close.columns and s in m.volume.columns:
            dist[s] = distribution_days(m.close[s].iloc[: i + 1], m.volume[s].iloc[: i + 1])
    spy = next((c for c in idx if c["symbol"] == "SPY" and not c.get("missing")), None)
    if spy:
        result = (_tr("S&P 500 (SPY) {0:.2f}, günlük %{1:+.2f}, 200 günlük ortalamanın %{2:+.1f} {3}; {4} endeks fonunun {5}'i yükseliş, {6}'i tepe evresinde.", spy['price'], spy['chg1'], (spy['price'] / spy['sma200'] - 1) * 100, 'üstünde' if spy['price'] > spy['sma200'] else 'altında', len(idx), len(up), len(top)))
    else:
        result = _tr("Endeks verisi doğrulanamadı.")
    return {"day": day, "indices": idx, "macro": macro_tiles(m, i), "vol": volatility(m, i), "dist": dist,
            "term": vol_compute(), "movers": movers(day), "calendar": calendar_rows(10), "fed": fed_context(),
            "opex": next_opex(date.fromisoformat(day) + timedelta(days=1)), "result": result}


def facts_for_summary(day: str) -> dict:
    """Small fact set the regime summary sentence may use."""
    from . import regime
    m = regime.load()
    if day not in m.days:
        return {}
    i = m.days.index(day)
    p = {c["symbol"]: c for c in index_cards(m, i) if not c.get("missing")}
    out = {k: round(p[k]["chg1"], 2) for k in ("SPY", "QQQ", "IWM") if k in p and p[k]["chg1"] is not None}
    return {"gunluk_degisim_yuzde": out}


# ── volatility: VIX term structure, VVIX, index IV Rank ───

VOL_KIND = "volatility"
VOL_SOURCE = N_("Yahoo günlük kapanış (VIX9D, VIX, VIX3M, VIX6M, VVIX) ve SPY opsiyon zinciri")
VVIX_AT, VIX_AT = 100, 20
RANK_DAYS, RANK_MIN, IV_MIN = 252, 200, 20
IV_KEY = "SPY@45D"      # iv_history row: at-the-money IV about 45 days out. Plain "SPY" there is the nearest expiry (stock hub), a different number.
CURVES = {"contango": N_("contango (sakin yapı: yakın vade uzak vadeden ucuz)"), "backwardation": N_("backwardation (ters yapı: yakın vade uzak vadeden pahalı)"),
          "karisik": N_("karışık (vadeler tek yönde sıralı değil)")}


def curve_label(v9: float, v30: float, v3m: float) -> str:
    return "backwardation" if v9 > v30 > v3m else "contango" if v9 < v30 < v3m else "karisik"


def iv_rank(xs: list[float]) -> float | None:
    """Where the last value sits between the lowest and highest of the window (0-100)."""
    lo, hi = min(xs), max(xs)
    return round((xs[-1] - lo) / (hi - lo) * 100, 1) if hi > lo else None


def atm_iv(chain: dict) -> float | None:
    """Mean of the call and put IV at the strike nearest to the price; an absurd quote is no quote."""
    iv = {k: {r["strike"]: r["iv"] for r in chain[k] if r["strike"] and r["iv"] and 0.01 <= r["iv"] <= 5} for k in ("calls", "puts")}
    both = set(iv["calls"]) & set(iv["puts"])
    if not both or not chain.get("spot"):
        return None
    k = min(both, key=lambda x: abs(x - chain["spot"]))
    return (iv["calls"][k] + iv["puts"][k]) / 2 if abs(k / chain["spot"] - 1) <= 0.02 else None


def store_index_iv() -> float | None:
    """One value a day for the SPY IV Rank (network: free Yahoo chain)."""
    from . import protect
    f = protect.index_chain("SPY")
    v = atm_iv(f.data) if f and not f.stale else None
    if v is not None:
        db.execute("INSERT OR REPLACE INTO iv_history(symbol, day, atm_iv) VALUES (?,?,?)", (IV_KEY, parse_dt(f.fetched_at).astimezone(config.NY_TZ).date().isoformat(), v))
    return v


def vol_compute() -> dict:
    """From stored closes only. The three points of the curve must come from the same day."""
    since = (date.today() - timedelta(days=400)).isoformat()
    xs = {s: {b["day"]: b["close"] for b in prices.bars(s, since) if b["close"]} for s in config.VOL_TERM}
    missing, days = [], sorted(set(xs["^VIX9D"]) & set(xs["^VIX"]) & set(xs["^VIX3M"]))
    out = {"as_of": days[-1] if days else max(xs["^VIX"], default=None), "source": _tr(VOL_SOURCE), "points": {}, "curve": None, "curve_tr": None, "ratio_vix_vix3m": None,
           "vix": None, "vvix": None, "vix_rank_1y": None, "spy_iv_rank": None}
    day = out["as_of"]
    for s, name in config.VOL_TERM.items():
        v = xs[s].get(day) if day else None
        out["points"][s.lstrip("^").lower()] = None if v is None else round(v, 2)
        if v is None:
            missing.append(_tr("{0}: {1} kapanışı yok", _tr(name), day or "—"))
    p = out["points"]
    out["vix"], out["vvix"] = p["vix"], p["vvix"]
    if days:
        out["curve"] = curve_label(p["vix9d"], p["vix"], p["vix3m"])
        out["curve_tr"] = _tr(CURVES[out["curve"]])
        out["ratio_vix_vix3m"] = round(p["vix"] / p["vix3m"], 3)
        prev = days[-2] if len(days) > 1 else None
        out["previous"] = {"day": prev, "curve": curve_label(*(xs[s][prev] for s in ("^VIX9D", "^VIX", "^VIX3M"))), "vix": round(xs["^VIX"][prev], 2)} if prev else None
    vix = [v for d, v in sorted(xs["^VIX"].items()) if day and d <= day][-RANK_DAYS:]
    if len(vix) >= RANK_MIN:
        out["vix_rank_1y"] = {"rank": iv_rank(vix), "days": len(vix), "note": _tr("VIX'in son bir yıldaki en düşük ve en yüksek değeri arasındaki yeri (S&P 500 opsiyonlarının IV Rank karşılığı)")}
    else:
        missing.append(_tr("VIX sırası: {0} gün veri var, en az {1} gerekir", len(vix), RANK_MIN))
    iv = db.query("SELECT day, atm_iv FROM iv_history WHERE symbol = ? ORDER BY day DESC LIMIT ?", (IV_KEY, RANK_DAYS))[::-1]
    if len(iv) >= IV_MIN:
        out["spy_iv_rank"] = {"rank": iv_rank([r["atm_iv"] for r in iv]), "iv_pct": round(iv[-1]["atm_iv"] * 100, 1), "day": iv[-1]["day"], "days": len(iv)}
        if len(iv) < RANK_MIN:
            missing.append(_tr("SPY IV Rank yalnız {0} günlük geçmişle", len(iv)))
    else:
        missing.append(_tr("SPY IV Rank: {0} gün kayıt var, en az {1} gerekir (her gece bir kayıt eklenir)", len(iv), IV_MIN))
    out["missing"] = missing
    return out


def vol_found(r: dict) -> tuple[list[dict], set]:
    out, checked, p = [], set(), r["points"]
    if r["curve"]:
        checked.add(("", "curve"))
        if r["curve"] == "backwardation":
            out.append({"symbol": None, "key": "curve", "severity": 3, "value": r["ratio_vix_vix3m"], "threshold": 1, "crossed": "vix9d>vix>vix3m",
                        "headline": _tr("VIX vade yapısı terse döndü: 9 gün {0}, 30 gün {1}, 3 ay {2}.", tr_n(p["vix9d"], 1), tr_n(p["vix"], 1), tr_n(p["vix3m"], 1))})
    if r["vvix"] is not None:
        checked.add(("", "vvix"))
        if r["vvix"] > VVIX_AT:
            out.append({"symbol": None, "key": "vvix", "severity": 2, "value": r["vvix"], "threshold": VVIX_AT, "crossed": f"vvix>{VVIX_AT}",
                        "headline": _tr("VVIX {0} (eşik {1}): VIX'in kendisi oynak.", tr_n(r["vvix"], 1), VVIX_AT)})
    if r["vix"] is not None:
        checked.add(("", "vix20"))
        if r["vix"] > VIX_AT:
            out.append({"symbol": None, "key": "vix20", "severity": 2, "value": r["vix"], "threshold": VIX_AT, "crossed": f"vix>{VIX_AT}",
                        "headline": _tr("VIX {0} üstüne çıktı: {1}.", VIX_AT, tr_n(r["vix"], 1))})
    return out, checked


def vol_run(fetch: bool = True) -> dict:
    if fetch:
        try:
            prices.refresh(list(config.VOL_TERM))
            store_index_iv()
        except Exception as exc:  # noqa: BLE001 - the stored closes still give the last picture
            log.warning("volatility refresh failed: %s", exc)
    r = vol_compute()
    f, checked = vol_found(r)
    signals.sync(VOL_KIND, f, checked, as_of=r["as_of"])
    return r


def vol_headline(r: dict) -> str:
    if not r["curve"]:
        return _tr("VIX vade yapısı doğrulanamadı.")
    s = _tr("VIX {0}, vade yapısı {1}", tr_n(r["vix"], 1), r["curve_tr"])
    return s + (_tr("; VVIX {0}.", tr_n(r["vvix"], 1)) if r["vvix"] is not None else ".")


def vol_context_block() -> dict:
    nxt = signals.next_run((1, 2, 3, 4, 5), 0, 50)
    r = vol_compute()
    if not r["as_of"]:
        return signals.empty_block(_tr(VOL_SOURCE), "vol --json", nxt)
    m = {k: r.get(k) for k in ("points", "curve", "ratio_vix_vix3m", "vix_rank_1y", "spy_iv_rank", "previous")}
    return signals.block(kinds=VOL_KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=vol_headline(r), metrics=m, next_check=nxt, missing=r["missing"])
