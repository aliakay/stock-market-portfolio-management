"""Approximate options-positioning map from free Yahoo chains.

All of this is an estimate: Yahoo quotes are delayed, open interest updates
once a day, and dealer positioning is assumed (customers long calls/puts,
dealers short) — the usual simplification behind public "GEX" charts.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta

from . import config, db, stockdata
from .i18n import N_, _tr
from .util import fmt_local, parse_dt, tr_n, us_market_open, utcnow, utcnow_iso

log = logging.getLogger(__name__)

R = 0.04  # risk-free used in Black-Scholes gamma


def _ncdf_pdf(x: float) -> float:
    return math.exp(-x * x / 2) / math.sqrt(2 * math.pi)


def bs_gamma(s: float, k: float, t: float, iv: float) -> float:
    if s <= 0 or k <= 0 or t <= 0 or not iv or iv <= 0:
        return 0.0
    d1 = (math.log(s / k) + (R + iv * iv / 2) * t) / (iv * math.sqrt(t))
    return _ncdf_pdf(d1) / (s * iv * math.sqrt(t))


def max_pain(calls: list[dict], puts: list[dict]) -> float | None:
    strikes = sorted({r["strike"] for r in calls + puts if r["strike"]})
    if not strikes:
        return None
    best, best_cost = None, None
    for k in strikes:
        cost = sum(max(0, k - c["strike"]) * c["oi"] for c in calls) + sum(max(0, p["strike"] - k) * p["oi"] for p in puts)
        if best_cost is None or cost < best_cost:
            best, best_cost = k, cost
    return best


def _mid(r: dict) -> float | None:
    if r.get("bid") and r.get("ask") and r["ask"] >= r["bid"] > 0:
        return (r["bid"] + r["ask"]) / 2
    return r.get("last")


def _years(expiry: str) -> float:
    now = datetime.now(config.NY_TZ)
    close = datetime.fromisoformat(expiry).replace(hour=16, tzinfo=config.NY_TZ)
    return max((close - now).total_seconds() / (365 * 86400), 1 / 365 / 6)


def _gex_at(spot: float, exps: list[dict]) -> float:
    total = 0.0
    for e in exps:
        t = _years(e["expiry"])
        for c in e["calls"]:
            total += bs_gamma(spot, c["strike"], t, c["iv"] or 0) * c["oi"] * 100 * spot * spot * 0.01
        for p in e["puts"]:
            total -= bs_gamma(spot, p["strike"], t, p["iv"] or 0) * p["oi"] * 100 * spot * spot * 0.01
    return total


def analyze(symbol: str) -> dict | None:
    f = stockdata.option_chains(symbol)
    if not f or not f.data.get("expiries"):
        return None
    d = f.data
    spot = d["spot"]
    exps = d["expiries"]
    if not spot:
        return None
    # clean: drop zero-OI noise, cap absurd IVs
    for e in exps:
        for side in ("calls", "puts"):
            e[side] = [r for r in e[side] if r["strike"] and (r["oi"] or r["vol"])]
            for r in e[side]:
                if r["iv"] is not None and (r["iv"] < 0.01 or r["iv"] > 5):
                    r["iv"] = None

    near = exps[0]
    calls_all = [c for e in exps for c in e["calls"]]
    puts_all = [p for e in exps for p in e["puts"]]

    def by_strike(rows):
        agg: dict[float, dict] = {}
        for r in rows:
            a = agg.setdefault(r["strike"], {"oi": 0, "vol": 0})
            a["oi"] += r["oi"]
            a["vol"] += r["vol"]
        return agg

    c_agg, p_agg = by_strike(calls_all), by_strike(puts_all)
    above = {k: v for k, v in c_agg.items() if k >= spot}
    below = {k: v for k, v in p_agg.items() if k <= spot}
    call_wall = max(above, key=lambda k: above[k]["oi"]) if above else None
    put_wall = max(below, key=lambda k: below[k]["oi"]) if below else None

    coi, poi = sum(v["oi"] for v in c_agg.values()), sum(v["oi"] for v in p_agg.values())
    cvol, pvol = sum(v["vol"] for v in c_agg.values()), sum(v["vol"] for v in p_agg.values())

    # ATM IV and expected move from nearest expiry ≥ 2 days out
    em_exp = next((e for e in exps if _years(e["expiry"]) * 365 >= 2), near)
    atm_iv = straddle = None
    if em_exp["calls"] and em_exp["puts"]:
        k_atm = min({c["strike"] for c in em_exp["calls"]} & {p["strike"] for p in em_exp["puts"]} or {spot},
                    key=lambda k: abs(k - spot))
        c = next((r for r in em_exp["calls"] if r["strike"] == k_atm), None)
        p = next((r for r in em_exp["puts"] if r["strike"] == k_atm), None)
        if c and p:
            ivs = [x for x in (c["iv"], p["iv"]) if x]
            atm_iv = sum(ivs) / len(ivs) if ivs else None
            cm, pm = _mid(c), _mid(p)
            straddle = (cm + pm) if cm and pm else None
    em_days = max(1, round(_years(em_exp["expiry"]) * 365))
    exp_move = straddle * 0.85 if straddle else (spot * atm_iv * math.sqrt(em_days / 365) if atm_iv else None)

    # Gamma: total now, and flip level by scanning hypothetical spots
    gex = _gex_at(spot, exps)
    flip = None
    grid = [spot * (0.85 + i * 0.005) for i in range(61)]
    vals = [(s, _gex_at(s, exps)) for s in grid]
    for (s1, g1), (s2, g2) in zip(vals, vals[1:]):
        if g1 == 0 or (g1 < 0) != (g2 < 0):
            flip = s1 + (s2 - s1) * (abs(g1) / (abs(g1) + abs(g2))) if g1 != g2 else s1
            if abs(flip - spot) / spot < 0.15:
                break

    # unusual: volume well above open interest on liquid contracts
    unusual = []
    for e in exps:
        for side, rows in (("CALL", e["calls"]), ("PUT", e["puts"])):
            for r in rows:
                if r["vol"] >= 500 and r["vol"] > 1.5 * max(r["oi"], 1):
                    unusual.append({"expiry": e["expiry"], "type": side, "strike": r["strike"], "vol": r["vol"], "oi": r["oi"],
                                    "ratio": r["vol"] / max(r["oi"], 1), "premium": (_mid(r) or 0) * r["vol"] * 100})
    unusual.sort(key=lambda u: u["premium"], reverse=True)

    # strike profile for the chart (±20% band)
    band = sorted(k for k in set(c_agg) | set(p_agg) if 0.8 * spot <= k <= 1.2 * spot)
    profile = [{"strike": k, "call_oi": c_agg.get(k, {}).get("oi", 0), "put_oi": p_agg.get(k, {}).get("oi", 0)} for k in band]

    today = datetime.now(config.NY_TZ).date().isoformat()
    if atm_iv:
        db.execute("INSERT OR REPLACE INTO iv_history(symbol, day, atm_iv) VALUES (?,?,?)", (symbol.upper(), today, atm_iv))
    hist = [r["atm_iv"] for r in db.query("SELECT atm_iv FROM iv_history WHERE symbol = ? ORDER BY day DESC LIMIT 252", (symbol.upper(),))]
    iv_rank = None
    if len(hist) >= 20 and atm_iv:
        lo, hi = min(hist), max(hist)
        iv_rank = (atm_iv - lo) / (hi - lo) * 100 if hi > lo else None

    return {
        "symbol": symbol.upper(), "spot": spot, "fetched_at": f.fetched_at, "stamp": stockdata.stamp(f),
        "expiries": [e["expiry"] for e in exps], "near_expiry": near["expiry"],
        "call_wall": call_wall, "put_wall": put_wall,
        "max_pain": max_pain(near["calls"], near["puts"]), "max_pain_expiry": near["expiry"],
        "pc_oi": poi / coi if coi else None, "pc_vol": pvol / cvol if cvol else None,
        "call_oi": coi, "put_oi": poi, "call_vol": cvol, "put_vol": pvol,
        "atm_iv": atm_iv, "iv_rank": iv_rank, "iv_hist_n": len(hist),
        "exp_move": exp_move, "exp_move_pct": exp_move / spot * 100 if exp_move else None,
        "exp_move_expiry": em_exp["expiry"], "exp_move_days": em_days,
        "gex": gex, "gamma_sign": "pozitif" if gex > 0 else "negatif", "gamma_flip": flip,
        "unusual": unusual[:8], "profile": profile,
    }


def score(o: dict | None, hv20: float | None) -> tuple[float | None, list[str]]:
    """0-100 options/flow tone with reasons. Bullish = call-heavy flow, positive gamma, price above put wall."""
    if not o:
        return None, []
    pts, why = 50.0, []
    if o["pc_oi"] is not None:
        adj = max(-15, min(15, (1 - o["pc_oi"]) * 20))
        pts += adj
        why.append(f"Put/Call OI {o['pc_oi']:.2f}".replace(".", ","))
    if o["pc_vol"] is not None:
        adj = max(-10, min(10, (1 - o["pc_vol"]) * 15))
        pts += adj
        why.append(_tr("Put/Call hacim {0:.2f}", o['pc_vol']).replace(".", ","))
    pts += 8 if o["gex"] > 0 else -8
    why.append(f"Gamma {o['gamma_sign']}")
    if o["put_wall"] and o["call_wall"]:
        rng = o["call_wall"] - o["put_wall"]
        if rng > 0:
            pos = (o["spot"] - o["put_wall"]) / rng
            pts += 5 if 0.2 <= pos <= 0.8 else -3
    calls_u = sum(u["premium"] for u in o["unusual"] if u["type"] == "CALL")
    puts_u = sum(u["premium"] for u in o["unusual"] if u["type"] == "PUT")
    if calls_u + puts_u > 0:
        tilt = (calls_u - puts_u) / (calls_u + puts_u)
        pts += tilt * 8
        why.append(_tr("olağandışı akış ") + (_tr("call ağırlıklı") if tilt > 0 else _tr("put ağırlıklı")))
    if o["atm_iv"] and hv20:
        prem = o["atm_iv"] / hv20
        if prem > 1.5:
            pts -= 5
            why.append(_tr("IV/HV {0:.1f} (korku primi)", prem).replace(".", ","))
    return round(max(0, min(100, pts)), 1), why


# ── LEAP filter: calls that expire in a year or more ──────
# An educational list, not a recommendation. Delta is Black-Scholes with Yahoo's delayed IV and no dividends, so it is approximate.

LEAP_SOURCE = N_("Yahoo opsiyon zinciri (gecikmeli), delta: Black-Scholes")
LEAP_DAYS = 365
LEAP_DELTA = (0.6, 0.8)
LEAP_OI, LEAP_SPREAD_PCT, LEAP_IV_PCTL = 50, 10.0, 70.0
LEAP_MIN_IV_DAYS = 20
LEAP_ROWS = 12
LEAP_MIN_QUOTED = 0.2     # with fewer contracts quoted on both sides the market is closed (or Yahoo sends no quotes): no list can be built from that


def bs_delta(s: float, k: float, t: float, iv: float) -> float | None:
    """Delta of a European call."""
    if not iv or min(s, k, t, iv) <= 0:
        return None
    d1 = (math.log(s / k) + (R + iv * iv / 2) * t) / (iv * math.sqrt(t))
    return 0.5 * (1 + math.erf(d1 / math.sqrt(2)))


def leap_chain(symbol: str, ttl_hours: float = 1) -> stockdata.Fetched:
    """Calls of every expiry at least LEAP_DAYS away, with the price of the moment."""
    symbol = symbol.upper()

    def fn():
        import yfinance as yf
        clean = stockdata._clean
        with stockdata._yf_lock:
            t = yf.Ticker(symbol)
            today = datetime.now(config.NY_TZ).date()
            exps = [e for e in t.options or [] if (datetime.fromisoformat(e).date() - today).days >= LEAP_DAYS]
            out = {"spot": clean(t.fast_info.last_price), "expiries": []}
            for e in exps:
                df = t.option_chain(e).calls
                out["expiries"].append({"expiry": e, "calls": [{"contract": r.get("contractSymbol"), "strike": clean(r["strike"]), "bid": clean(r.get("bid")), "ask": clean(r.get("ask")), "last": clean(r.get("lastPrice")),
                                                                "oi": clean(r.get("openInterest")) or 0, "iv": clean(r.get("impliedVolatility"))} for _, r in df.iterrows()]})
        return out
    return stockdata._cached(f"yahoo:leaps:{symbol}", _tr("Yahoo opsiyon zinciri"), timedelta(hours=ttl_hours), fn)


def iv_percentile(symbol: str) -> dict:
    """Share of the stored days (at most a year) with a lower at-the-money IV than the newest one."""
    h = [r["atm_iv"] for r in db.query("SELECT atm_iv FROM iv_history WHERE symbol = ? ORDER BY day DESC LIMIT 252", (symbol.upper(),))]
    return {"value": round(sum(x < h[0] for x in h[1:]) / (len(h) - 1) * 100, 1) if len(h) >= LEAP_MIN_IV_DAYS else None, "days": len(h)}


def leap_filter(chain: dict, now_iv_pctl: float | None, *, delta=LEAP_DELTA, min_oi: int = LEAP_OI, max_spread: float = LEAP_SPREAD_PCT, max_iv_pctl: float = LEAP_IV_PCTL) -> dict:
    """Rows passing every filter, and how many each filter dropped (in this order). A contract without a two-sided quote has no
    spread and is dropped, never guessed from its last trade."""
    spot, rows = chain["spot"], []
    dropped = {"no_quote": 0, "delta": 0, "open_interest": 0, "spread": 0, "iv_percentile": 0}
    for e in chain["expiries"]:
        t = _years(e["expiry"])
        for c in e["calls"]:
            if not (c["bid"] and c["ask"] and c["strike"] and c["ask"] >= c["bid"] > 0 and c["iv"] and 0.01 <= c["iv"] <= 5):
                dropped["no_quote"] += 1
                continue
            d, mid = bs_delta(spot, c["strike"], t, c["iv"]), (c["bid"] + c["ask"]) / 2
            spread = (c["ask"] - c["bid"]) / mid * 100
            if d is None or not delta[0] <= d <= delta[1]:
                dropped["delta"] += 1
            elif c["oi"] < min_oi:
                dropped["open_interest"] += 1
            elif spread > max_spread:
                dropped["spread"] += 1
            elif now_iv_pctl is not None and now_iv_pctl > max_iv_pctl:
                dropped["iv_percentile"] += 1
            else:
                be = c["strike"] + c["ask"]
                rows.append({"contract": c["contract"], "expiry": e["expiry"], "days": round(t * 365), "strike": c["strike"], "bid": c["bid"], "ask": c["ask"], "mid": round(mid, 2), "spread_pct": round(spread, 1),
                             "delta": round(d, 2), "oi": int(c["oi"]), "iv_pct": round(c["iv"] * 100, 1), "cost_usd": round(c["ask"] * 100), "breakeven": round(be, 2), "breakeven_pct": round((be / spot - 1) * 100, 1),
                             "time_value_pct": round((c["ask"] - max(0.0, spot - c["strike"])) / spot * 100, 1)})
    rows.sort(key=lambda r: (r["expiry"], r["spread_pct"]))
    return {"rows": rows, "dropped": dropped}


def quoted_share(chain: dict) -> float:
    """Share of the contracts with a bid and an ask."""
    cs = [c for e in chain["expiries"] for c in e["calls"]]
    return sum(bool(c["bid"] and c["ask"]) for c in cs) / len(cs) if cs else 0.0


def market_closed() -> str | None:
    """Why no usable quotes can be expected now, or None. SPY's newest daily bar tells a holiday from a trading day."""
    if not us_market_open():
        return _tr("ABD piyasası kapalı (açık saatler: New York 09:30-16:00)")
    try:
        import yfinance as yf
        with stockdata._yf_lock:
            h = yf.Ticker("SPY").history(period="1d")
    except Exception as exc:  # noqa: BLE001 - unknown is not closed: the quotes themselves decide
        log.warning("market day check: %s", exc)
        return None
    if len(h) and h.index[-1].date() < datetime.now(config.NY_TZ).date():
        return _tr("ABD piyasası bugün tatil")
    return None


def leaps(symbol: str, **filters) -> dict:
    """`usable` is False when there were no fresh quotes to judge: an empty list then says nothing about the contracts."""
    sym, f = symbol.upper(), leap_chain(symbol)
    if f and f.data.get("expiries") and quoted_share(f.data) < LEAP_MIN_QUOTED and utcnow() - parse_dt(f.fetched_at) > timedelta(minutes=5):
        f = leap_chain(symbol, 0)                    # a copy cached before the open must not hide today's quotes
    base = {"symbol": sym, "as_of": f.fetched_at, "source": _tr(LEAP_SOURCE), "stale": f.stale, "usable": False, "last_try": None,
            "filters": {"min_days": LEAP_DAYS, "delta": list(filters.get("delta", LEAP_DELTA)), "min_open_interest": filters.get("min_oi", LEAP_OI),
                        "max_spread_pct": filters.get("max_spread", LEAP_SPREAD_PCT), "max_iv_percentile": filters.get("max_iv_pctl", LEAP_IV_PCTL)}, "spot": None, "iv_percentile": None, "rows": [], "dropped": {}, "missing": [],
            "note": _tr("Eğitim amaçlı liste; öneri değildir. Uzun vadeli call primin tamamını kaybettirebilir.")}
    if not f or not f.data.get("spot"):
        return base | {"missing": [_tr("{0}: opsiyon zinciri alınamadı", sym)]}
    if not f.data["expiries"]:
        return base | {"usable": not f.stale, "spot": f.data["spot"], "missing": [_tr("{0}: 12 aydan uzun vadeli opsiyon yok", sym)]}
    iv, share = iv_percentile(sym), quoted_share(f.data)
    r = base | {"usable": share >= LEAP_MIN_QUOTED and not f.stale, "spot": round(f.data["spot"], 2), "iv_percentile": iv} | leap_filter(f.data, iv["value"], **filters)
    if share < LEAP_MIN_QUOTED:
        r["missing"].append(_tr("{0}: sözleşmelerin yalnız %{1} kadarında alış-satış fiyatı geldi; piyasa kapalı ya da Yahoo fiyat vermiyor", sym, tr_n(share * 100, 0)))
    if iv["value"] is None:
        r["missing"].append(_tr("{0}: IV yüzdeliği için {1} gün kayıt var, en az {2} gerekir; bu filtre uygulanmadı", sym, iv["days"], LEAP_MIN_IV_DAYS))
    if f.stale:
        r["missing"].append(_tr("{0}: opsiyon fiyatları eski", sym))
    return r


def _leap_empty(sym: str) -> dict:
    return {"symbol": sym, "as_of": None, "source": _tr(LEAP_SOURCE), "stale": False, "usable": False, "last_try": None,
            "filters": {"min_days": LEAP_DAYS, "delta": list(LEAP_DELTA), "min_open_interest": LEAP_OI, "max_spread_pct": LEAP_SPREAD_PCT, "max_iv_percentile": LEAP_IV_PCTL},
            "spot": None, "iv_percentile": None, "rows": [], "dropped": {}, "missing": [], "note": _tr("Eğitim amaçlı liste; öneri değildir. Uzun vadeli call primin tamamını kaybettirebilir.")}


def leaps_run() -> list[dict]:
    """The held stocks, on weekdays while the US market is open. A run without usable quotes never replaces a list: the last one
    stays with its own date (`as_of`), and `last_try` says when and why the newer attempt failed."""
    from .collectors.f13 import held
    out, syms, closed = [], held(), market_closed()
    for s in syms:
        r, why = None, closed
        if not closed:
            try:
                r = leaps(s)
                why = None if r["usable"] else "; ".join(r["missing"]) or _tr("{0}: opsiyon zinciri alınamadı", s)
            except Exception as exc:  # noqa: BLE001 - one symbol must not stop the others
                log.warning("leaps %s: %s", s, exc)
                why = _tr("{0}: opsiyon zinciri alınamadı", s)
        if why:
            old = next(iter(leaps_stored(s)), None)
            r = (old if old and old["rows"] else _leap_empty(s)) | {"last_try": {"at": utcnow_iso(), "reason": why}}
        db.execute("INSERT INTO leap_runs(symbol, created_at, body) VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET created_at = excluded.created_at, body = excluded.body", (s, utcnow_iso(), json.dumps(r, ensure_ascii=False, default=str)))
        out.append(r)
    db.execute(f"DELETE FROM leap_runs WHERE symbol NOT IN ({','.join('?' * len(syms))})", syms)
    return out


def leap_notes(rows: list[dict]) -> list[str]:
    """Why the newest attempt brought nothing, each reason once."""
    out = []
    for r in rows:
        t = r.get("last_try")
        if t:
            out.append(_tr("yeni liste alınamadı ({0}): {1}", fmt_local(t["at"]), t["reason"]) + (_tr(" Son dolu liste gösteriliyor.") if r["rows"] else ""))
    return list(dict.fromkeys(out))


def leaps_stored(symbol: str | None = None) -> list[dict]:
    w, p = ("WHERE symbol = ?", [symbol.upper()]) if symbol else ("", [])
    return [json.loads(r["body"]) for r in db.query(f"SELECT body FROM leap_runs {w} ORDER BY symbol", p)]


def leaps_block() -> dict:
    from . import signals
    rows, nxt = leaps_stored(), signals.next_run((0, 1, 2, 3, 4), 17, 0)
    if not rows:
        return signals.empty_block(_tr(LEAP_SOURCE), "leap --json", nxt)
    keep = ("contract", "expiry", "strike", "delta", "ask", "spread_pct", "oi", "iv_pct", "breakeven_pct")
    n = sum(len(r["rows"]) for r in rows)
    return signals.block(as_of=min((r["as_of"] for r in rows if r["as_of"]), default=None), source=_tr(LEAP_SOURCE), severity=0,
                         headline=_tr("LEAP filtresi: {0} hissede {1} sözleşme bütün ölçütleri geçti.", sum(bool(r["rows"]) for r in rows), tr_n(n, 0)),
                         metrics=[{"symbol": r["symbol"], "as_of": r["as_of"], "spot": r["spot"], "iv_percentile": r["iv_percentile"], "n": len(r["rows"]), "rows": [{k: x[k] for k in keep} for x in r["rows"][:3]]} for r in rows],
                         next_check=nxt, missing=leap_notes(rows) + [m for r in rows for m in r["missing"]], note=rows[0]["note"])
