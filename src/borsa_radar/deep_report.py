"""Deep report for one stock: `borsa-radar report SYM --json`, page /h/{SYM}/derin.

Order of work:
  1. packet      the server collects and computes every number (SEC, Yahoo, FMP cache, radar database)
  2. author      a model writes the commentary for each section from the packet
  3. red team    a separate model call attacks that text: five objections
  4. answer      a third call answers each objection
  5. audit       every sentence is checked: a number that is not in the packet rejects the text (field becomes null, listed in `audit`)

Without a model the report is complete except for the commentary. Figures that cannot be found are listed in
`missing` and shown as "doğrulanamadı"; nothing is estimated in their place.
"""

from __future__ import annotations

import json
import logging
import re
import statistics
from datetime import date, datetime, timedelta

from . import config, db, prices, signals, stockdata as sd, technicals
from .i18n import N_, _tr, render_deep
from .karar import ALLOW_NUMS, BANNED
from .util import fmt_local, iso, tr_n, utcnow, utcnow_iso

log = logging.getLogger(__name__)
KIND = "deep_report"
NA = N_("doğrulanamadı")
VERSION = 1
DISCOUNT, TERMINAL, YEARS = 0.10, 0.03, 10       # reverse DCF assumptions
REDLINE_PCT = 3.0


def _n(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def _r(v, d: int = 1):
    return round(v, d) if _n(v) else None


def _pct(a, b):
    return (a / b - 1) * 100 if _n(a) and _n(b) and b > 0 else None


def _ratio(a, b, k: float = 100):
    return a / b * k if _n(a) and _n(b) and b else None


def _safe(name: str, missing: list, fn, *a, default=None):
    """One broken source must not lose the report; it is named in `missing`."""
    try:
        return fn(*a)
    except Exception as exc:  # noqa: BLE001
        log.warning("deep report %s failed: %s", name, exc)
        missing.append(name)
        return default


# ── quarterly numbers ─────────────────────────────────────

_YAHOO_ROWS = {
    "quarterly_income_stmt": {"revenue": "Total Revenue", "gross_profit": "Gross Profit", "op_income": "Operating Income",
                              "net_income": "Net Income", "shares": "Basic Average Shares", "rnd": "Research And Development"},
    "quarterly_cashflow": {"ocf": "Operating Cash Flow", "capex": "Capital Expenditure", "sbc": "Stock Based Compensation", "fcf": "Free Cash Flow"},
    "quarterly_balance_sheet": {"cash": "Cash And Cash Equivalents", "short_inv": "Other Short Term Investments", "debt_long": "Long Term Debt",
                                "debt_short": "Current Debt", "equity": "Stockholders Equity"},
}
_FIELDS = ("revenue", "gross_profit", "op_income", "net_income", "ocf", "capex", "sbc", "rnd", "cash", "short_inv", "debt_long",
           "debt_short", "equity", "shares", "fcf")


def yahoo_quarters(sym: str) -> list[dict]:
    """Fallback for companies without quarterly XBRL (foreign filers on 6-K): the ~5 quarters Yahoo shows."""
    rows: dict[str, dict] = {}
    for kind, names in _YAHOO_ROWS.items():
        recs = sd.yahoo(kind, sym, 24).data or []
        have = {rec.get("index") for rec in recs}
        if "Total Revenue" not in have:                     # Yahoo leaves it out for some foreign filers
            names = {f: "Operating Revenue" if n == "Total Revenue" else n for f, n in names.items()}
        for rec in recs:
            field = next((f for f, n in names.items() if n == rec.get("index")), None)
            if not field:
                continue
            for col, v in rec.items():
                if col != "index" and _n(v):
                    rows.setdefault(col[:10], {})[field] = abs(v) if field == "capex" else v
    return [{"end": e, "filed": None} | {f: r.get(f) for f in _FIELDS} for e, r in sorted(rows.items(), reverse=True) if r.get("revenue") is not None]


def ttm(rows: list[dict], field: str, at: int = 0) -> float | None:
    """Sum of four consecutive quarters starting at row `at` (newest first); None when one is missing."""
    w = rows[at:at + 4]
    if len(w) < 4 or not all(_n(r.get(field)) for r in w):
        return None
    span = (date.fromisoformat(w[0]["end"]) - date.fromisoformat(w[3]["end"])).days
    return sum(r[field] for r in w) if 250 <= span <= 300 else None


def year_ago(rows: list[dict], i: int) -> dict | None:
    d = date.fromisoformat(rows[i]["end"])
    return next((r for r in rows[i + 1:] if 350 <= (d - date.fromisoformat(r["end"])).days <= 380), None)


def financials(rows: list[dict], source: str) -> dict:
    out = []
    for i, r in enumerate(rows[:20]):
        y = year_ago(rows, i)
        out.append({"period_end": r["end"], "revenue": r["revenue"], "revenue_yoy_pct": _r(_pct(r["revenue"], y and y["revenue"])),
                    "gross_margin_pct": _r(_ratio(r["gross_profit"], r["revenue"])), "op_margin_pct": _r(_ratio(r["op_income"], r["revenue"])),
                    "net_income": r["net_income"], "fcf": r["fcf"], "fcf_margin_pct": _r(_ratio(r["fcf"], r["revenue"])),
                    "cash": liquid(r), "debt": debt(r), "shares": _r(r["shares"], 0), "shares_yoy_pct": _r(_pct(r["shares"], y and y["shares"]))})
    return {"quarters": out, "n": len(out), "source": source, "ttm": {f: ttm(rows, f) for f in ("revenue", "op_income", "net_income", "fcf", "sbc")}}


def liquid(r: dict) -> float | None:
    """Cash plus short-term investments: the one definition used everywhere in the report."""
    return r["cash"] + (r["short_inv"] or 0) if _n(r.get("cash")) else None


def debt(r: dict) -> float | None:
    parts = [r.get(k) for k in ("debt_long", "debt_short")]
    return sum(p for p in parts if _n(p)) if any(_n(p) for p in parts) else None


def quality(rows: list[dict], financial: bool) -> dict:
    """Quality figures of the last four quarters next to the four before."""
    if not rows:
        return {"metrics": {}, "missing": [_tr("çeyreklik tablolar")]}
    rev, prev = ttm(rows, "revenue"), ttm(rows, "revenue", 4)
    last, y = rows[0], year_ago(rows, 0)
    d, cash = debt(last), liquid(last)
    fcf = None if financial else ttm(rows, "fcf")
    m = {
        "gross_margin_ttm_pct": _r(_ratio(ttm(rows, "gross_profit"), rev)), "gross_margin_prev_pct": _r(_ratio(ttm(rows, "gross_profit", 4), prev)),
        "op_margin_ttm_pct": _r(_ratio(ttm(rows, "op_income"), rev)), "op_margin_prev_pct": _r(_ratio(ttm(rows, "op_income", 4), prev)),
        "fcf_margin_ttm_pct": _r(_ratio(fcf, rev)), "cash_conversion_pct": _r(_ratio(fcf, ttm(rows, "net_income"))) if (ttm(rows, "net_income") or 0) > 0 else None,
        "sbc_pct_revenue": _r(_ratio(ttm(rows, "sbc"), rev)), "rnd_pct_revenue": _r(_ratio(ttm(rows, "rnd"), rev)),
        "dilution_yoy_pct": _r(_pct(last["shares"], y and y["shares"])), "cash": cash, "debt": d,
        "net_cash": cash - d if _n(cash) and _n(d) else None,
        "roe_ttm_pct": _r(_ratio(ttm(rows, "net_income"), last["equity"])) if (last["equity"] or 0) > 0 else None,
        "runway_quarters": _r(cash / (-fcf / 4)) if _n(cash) and _n(fcf) and fcf < 0 else None,
    }
    out = {"as_of": last["end"], "metrics": m, "missing": [k for k in ("gross_margin_ttm_pct", "fcf_margin_ttm_pct", "debt") if m[k] is None]}
    if financial:
        out["note"] = _tr("Finans şirketi: kredi hacmi nakit akışına karıştığı için serbest nakit akışı yorumlanmaz.")
    return out


# ── valuation ─────────────────────────────────────────────

def long_history(sym: str) -> sd.Fetched:
    """Ten years of month-end closes (split adjusted) and all splits."""
    def fn():
        import yfinance as yf
        with sd._yf_lock:
            h = yf.Ticker(sym).history(period="max", interval="1d", auto_adjust=False, actions=True)
        closes: dict[str, tuple[str, float]] = {}
        for ts, c in h["Close"].items():
            if c == c:
                closes[f"{ts:%Y-%m}"] = (ts.date().isoformat(), float(c))
        start = f"{date.today().year - 10}-{date.today():%m}"
        return {"months": [list(v) for k, v in sorted(closes.items()) if k >= start],
                "splits": [[ts.date().isoformat(), float(x)] for ts, x in h.get("Stock Splits", {}).items() if x and x != 1]}
    return sd._cached(f"yahoo:hist10y:{sym}", "Yahoo", timedelta(hours=24 * 5), fn)


def percentile(xs: list[float], v: float) -> float:
    return sum(x <= v for x in xs) / len(xs) * 100


def valuation_band(rows: list[dict], months: list, mcap: float | None) -> dict:
    """Month-end P/E, P/S and P/FCF over up to ten years. A quarter counts from the day it was filed (or 60 days
    after its end), so no month uses results nobody knew yet. History uses the quarter's average share count, today the
    current market value."""
    asc = sorted(range(len(rows)), key=lambda i: rows[i]["end"])
    known = [(rows[i]["filed"] if rows[i]["filed"] and rows[i]["filed"] <= (date.fromisoformat(rows[i]["end"]) + timedelta(days=120)).isoformat()
              else (date.fromisoformat(rows[i]["end"]) + timedelta(days=60)).isoformat(), i) for i in asc]
    fields = {"pe": "net_income", "ps": "revenue", "pfcf": "fcf"}
    hist: dict[str, list[float]] = {k: [] for k in fields}
    days: dict[str, list[str]] = {k: [] for k in fields}

    def mult(i: int, px: float, field: str):
        t, sh = ttm(rows, field, i), rows[i]["shares"]
        return px * sh / t if _n(t) and t > 0 and _n(sh) and sh > 0 else None
    for day, px in months:
        i = next((i for k, i in reversed(known) if k <= day), None)
        if i is None:
            continue
        for k, f in fields.items():
            v = mult(i, px, f)
            if v is not None:
                hist[k].append(v)
                days[k].append(day)
    out = {}
    for k, f in fields.items():
        t = ttm(rows, f) if rows else None
        now = mcap / t if _n(mcap) and _n(t) and t > 0 else None
        xs = hist[k]
        if len(xs) < 12:
            out[k] = {"now": _r(now), "n_months": len(xs), "median": None, "percentile": None, "note": _tr("en az 12 ay geçmiş gerekir")}
            continue
        q = statistics.quantiles(xs, n=4)
        out[k] = {"now": _r(now), "min": _r(min(xs)), "p25": _r(q[0]), "median": _r(q[1]), "p75": _r(q[2]), "max": _r(max(xs)),
                  "percentile": _r(percentile(xs, now), 0) if now is not None else None, "n_months": len(xs), "since": days[k][0]}
    return out


def reverse_dcf(ev: float | None, fcf: float | None) -> dict:
    """The yearly FCF growth over ten years that today's enterprise value already assumes."""
    base = {"discount_pct": DISCOUNT * 100, "terminal_growth_pct": TERMINAL * 100, "years": YEARS, "ev": ev, "fcf_ttm": fcf}
    if not (_n(ev) and _n(fcf)) or ev <= 0 or fcf <= 0:
        return base | {"implied_growth_pct": None, "note": _tr("Son 12 ay serbest nakit akışı pozitif değil ya da eksik; ters DCF hesaplanamaz.")}

    def value(g: float) -> float:
        cf, v = fcf, 0.0
        for t in range(1, YEARS + 1):
            cf *= 1 + g
            v += cf / (1 + DISCOUNT) ** t
        return v + cf * (1 + TERMINAL) / (DISCOUNT - TERMINAL) / (1 + DISCOUNT) ** YEARS
    lo, hi = -0.5, 1.5
    if not value(lo) <= ev <= value(hi):
        return base | {"implied_growth_pct": None, "note": _tr("Fiyatın varsaydığı büyüme -%50 ile %150 aralığının dışında.")}
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if value(mid) < ev else (lo, mid)
    return base | {"implied_growth_pct": _r((lo + hi) / 2 * 100)}


def scenarios(price: float | None, eps: dict, rev: dict, shares: float | None, band: dict, trend: float | None, regime: float | None) -> dict:
    """Bull / base / bear one-year values: next fiscal year's analyst low / average / high × a multiple between today's
    and the stock's own history. Probabilities are a fixed rule (25 / 50 / 25, tilted by trend and regime), not measured odds."""
    out = {"horizon": "12m", "price": price, "items": None, "method": None}
    if not price:
        return out | {"note": NA}
    if all(_n(eps.get(k)) and eps[k] > 0 for k in ("low", "avg", "high")):
        per, b, label = eps, band.get("pe") or {}, _tr("gelecek yıl EPS tahmini × F/K")
        cur = price / eps["avg"]
    elif all(_n(rev.get(k)) and rev[k] > 0 for k in ("low", "avg", "high")) and _n(shares) and shares > 0:
        per, b, label = {k: rev[k] / shares for k in ("low", "avg", "high")}, band.get("ps") or {}, _tr("gelecek yıl hisse başı gelir tahmini × F/S")
        cur = price / per["avg"]
    else:
        return out | {"note": _tr("Gelecek yıl için pozitif EPS ya da gelir tahmini yok; hedef hesaplanamaz.")}
    p25, med, p75 = b.get("p25"), b.get("median"), b.get("p75")
    if med is None:                 # no usable history: only the spread of the estimates, at today's multiple ±25%
        mult = {"bear": cur * 0.75, "base": cur, "bull": cur * 1.25}
        how = _tr("yeterli geçmiş çarpan yok: bugünkü çarpan ve ±%25")
    else:
        mult = {"bear": max(0.4 * cur, min(cur, p25)), "base": min(1.25 * cur, max(0.6 * cur, (cur + med) / 2)), "bull": min(1.5 * cur, max(cur, p75))}
        mult["bear"] = min(mult["bear"], mult["base"])
        how = _tr("ayı: bugünkü ile geçmişin %25'lik diliminden düşük olanı; baz: bugünkü ile medyanın ortası; boğa: bugünkü ile %75'lik dilimden yüksek olanı (bugünkünün 0,4-1,5 katı içinde). Bugünkü çarpan gelecek yıl tahminine, geçmiş çarpanlar son 12 aya göredir")
    tilt = 0.0
    for v in (trend, regime):
        if _n(v):
            tilt += (v - 50) / 50 * 7.5
    tilt = int(5 * round(max(-15.0, min(15.0, tilt)) / 5))
    prob = {"bull": 25 + tilt, "base": 50, "bear": 25 - tilt}
    items = {}
    for k, e in (("bull", "high"), ("base", "avg"), ("bear", "low")):
        t = per[e] * mult[k]
        items[k] = {"probability_pct": prob[k], "target": _r(t, 2), "return_pct": _r((t / price - 1) * 100), "input_per_share": _r(per[e], 2),
                    "multiple": _r(mult[k])}
    ev = sum(items[k]["target"] * prob[k] for k in items) / 100
    return out | {"items": items, "method": label, "multiple_rule": how, "expected_value": _r(ev, 2), "expected_return_pct": _r((ev / price - 1) * 100),
                  "probability_note": _tr("Olasılıklar sabit kuraldır (25/50/25, trend ve rejime göre en fazla 15 puan kayar); ölçülmüş olasılık değildir.")}


# ── CAN SLIM, Weinstein stage, watch board ────────────────

def canslim(rows: list[dict], tech: dict | None, info: dict, regime: dict | None) -> dict:
    y = year_ago(rows, 0) if rows else None
    c = _pct(rows[0]["net_income"], y["net_income"]) if y else None
    if c is None and y and _n(rows[0]["net_income"]) and _n(y["net_income"]):       # from a loss: only "turned to profit" can be judged
        c_ok, c_txt = rows[0]["net_income"] > 0 >= y["net_income"], _tr("bir yıl önce zarar; bu çeyrek {0}", _tr("kâr") if rows[0]["net_income"] > 0 else _tr("zarar"))
    else:
        c_ok, c_txt = (c >= 25 if c is not None else None), None if c is None else _tr("çeyreklik kâr büyümesi %{0}", tr_n(c, 0, True))
    a = _pct(ttm(rows, "net_income"), ttm(rows, "net_income", 4)) if rows else None
    t = tech or {}
    inst = info.get("heldPercentInstitutions")
    items = [
        ("C", _tr("Son çeyrek kârı"), c, 25, c_ok, c_txt),
        ("A", _tr("Yıllık kâr (son 4 çeyrek)"), a, 25, a >= 25 if a is not None else None, None),
        ("N", _tr("52 hafta zirvesine uzaklık"), t.get("from_hi52"), -15, t["from_hi52"] >= -15 if _n(t.get("from_hi52")) else None, None),
        ("S", _tr("Hacim / 20 gün ortalaması"), t.get("vol_ratio"), 1.2, t["vol_ratio"] >= 1.2 if _n(t.get("vol_ratio")) else None, None),
        ("L", _tr("63 günde S&P 500'e göre güç"), t.get("rs63_vs_spy"), 0, t["rs63_vs_spy"] > 0 if _n(t.get("rs63_vs_spy")) else None, None),
        ("I", _tr("Kurumsal sahiplik %"), inst * 100 if _n(inst) else None, 30, inst >= 0.3 if _n(inst) else None, None),
        ("M", _tr("Piyasa rejimi puanı"), (regime or {}).get("overall"), 55, regime["overall"] >= 55 if regime and _n(regime.get("overall")) else None, None),
    ]
    known = [i for i in items if i[4] is not None]
    return {"items": [{"letter": k, "name": n, "value": _r(v), "threshold": th, "pass": None if ok is None else bool(ok), "text": tx} for k, n, v, th, ok, tx in items],
            "passed": sum(bool(i[4]) for i in known), "checked": len(known), "missing": [i[0] for i in items if i[4] is None]}


STAGES = {1: N_("1. evre: taban"), 2: N_("2. evre: yükseliş"), 3: N_("3. evre: tepe"), 4: N_("4. evre: düşüş")}


def weinstein(closes: list[float]) -> dict:
    """Stage from the 30-week (150-day) average: its slope over 20 sessions and which side the price is on."""
    if len(closes) < 171:
        return {"stage": None, "label": None, "note": _tr("30 haftalık ortalama için yeterli geçmiş yok")}
    now, before = technicals.sma(closes, 150), technicals.sma(closes[:-20], 150)
    slope, above = (now / before - 1) * 100, closes[-1] > now
    if slope > 1:
        stage = 2 if above else 3
    elif slope < -1:
        stage = 4 if not above else 1
    else:                 # flat average: it is a base after a fall and a top after a rise
        older = technicals.sma(closes[:-100], 150) if len(closes) >= 250 else None
        stage = 3 if older and now > older else 1
    return {"stage": stage, "label": _tr(STAGES[stage]), "ma150": _r(now, 2), "slope20_pct": _r(slope, 2), "above": above}


def watch_board(tech: dict | None, rows: list[dict], q: dict, est: dict, insider: dict) -> list[dict]:
    """Indicators with fixed yellow / red limits. An indicator without data is listed with status None."""
    m, t = q.get("metrics") or {}, tech or {}
    y = year_ago(rows, 0) if rows else None
    yoy = _pct(rows[0]["revenue"], y["revenue"]) if y else None
    gm = m["gross_margin_ttm_pct"] - m["gross_margin_prev_pct"] if _n(m.get("gross_margin_ttm_pct")) and _n(m.get("gross_margin_prev_pct")) else None
    rev30 = _pct(est.get("current"), est.get("30daysAgo"))
    sma200 = _pct(t.get("price"), t.get("sma200"))
    defs = [  # key, name, value, yellow, red, direction (+1: lower is worse), unit
        ("sma200", _tr("Fiyatın 200 günlük ortalamaya uzaklığı"), sma200, 5, 0, 1, "%"),
        ("drawdown", _tr("52 hafta zirvesinden uzaklık"), t.get("from_hi52"), -25, -40, 1, "%"),
        ("rev_yoy", _tr("Gelir büyümesi (yıllık)"), yoy, 10, 0, 1, "%"),
        ("gross_margin", _tr("Brüt marj değişimi (4 çeyrek, puan)"), gm, -2, -5, 1, _tr("puan")),
        ("eps_revision", _tr("Yıl EPS tahmini, 30 günlük değişim"), rev30, -1, -5, 1, "%"),
        ("dilution", _tr("Hisse sayısı artışı (yıllık)"), m.get("dilution_yoy_pct"), 5, 10, -1, "%"),
        ("runway", _tr("Nakit kaç çeyrek yeter"), m.get("runway_quarters"), 8, 4, 1, _tr("çeyrek")),
        ("insider", _tr("90 günlük yönetici satışı / piyasa değeri"), insider.get("sells_90d_pct_mcap"), 0.2, 0.5, -1, "%"),
    ]
    out = []
    for key, name, v, ye, rd, sgn, unit in defs:
        st = None if not _n(v) else "red" if (v - rd) * sgn < 0 else "yellow" if (v - ye) * sgn < 0 else "green"
        if key == "runway" and v is None and _n(m.get("fcf_margin_ttm_pct")):
            continue                                      # generates cash: the indicator does not apply
        out.append({"key": key, "name": name, "value": _r(v, 2), "yellow": ye, "red": rd, "worse": "below" if sgn > 0 else "above", "unit": unit, "status": st})
    return out


def red_lines(tech: dict | None, thesis: dict | None) -> list[dict]:
    """Price levels below which the case changes: the 200-day average (or the 52-week low when already under it) and the thesis stops."""
    t = tech or {}
    px, out = t.get("price"), []
    if not px:
        return out
    if t.get("sma200") and px >= t["sma200"]:
        out.append({"key": "sma200", "name": _tr("200 günlük ortalama"), "level": t["sma200"]})
    elif t.get("lo52"):
        out.append({"key": "lo52", "name": _tr("52 hafta dibi"), "level": t["lo52"]})
    for r in (thesis or {}).get("rules") or []:
        if r["kind"] == "price_below":
            try:
                out.append({"key": f"thesis{r['id']}", "name": _tr("tez defterindeki stop"), "level": float(r["param"])})
            except (TypeError, ValueError):
                continue
    return [x | {"level": _r(x["level"], 2), "distance_pct": _r((px / x["level"] - 1) * 100)} for x in out if x["level"]]


# ── packet ────────────────────────────────────────────────

def _dates(sym: str, days: int = 120) -> list[dict]:
    now = utcnow()
    out = []
    for r in db.query("SELECT key, name, release_at, importance FROM macro_calendar WHERE release_at >= ? AND release_at <= ? "
                      "AND (key = ? OR (importance >= 5 AND key NOT LIKE 'earnings:%')) ORDER BY release_at",
                      (iso(now), iso(now + timedelta(days=days)), f"earnings:{sym}")):
        out.append({"date": r["release_at"][:10], "what": r["name"], "kind": "earnings" if r["key"].startswith("earnings") else "macro"})
    return out[:8]


def _moat(sym: str) -> dict:
    from . import peers
    s = peers.suggest(sym, 4)
    names = [p["symbol"] for p in s["peers"]][:4]
    if not names:
        return {"peers": [], "source": s["source"], "metrics": {}, "label": None}
    c = peers.compare([sym, *names])
    keep = ("target", "median", "premium_pct", "diff_pts", "percentile", "n_peers")
    return {"peers": names, "source": s["source"], "label": (c.get("label") or {}).get("label") or (c.get("label") or {}).get("short"),
            "metrics": {k: {"name": m["label"]} | {f: _r(m[f]) for f in keep} for k, m in c["metrics"].items() if _n(m["target"]) or _n(m["median"])}}


def packet(symbol: str) -> dict:
    """Every number of the report, with sources and what is missing. May take a minute on a cold cache."""
    from . import context, hub, portfolio, regime, scorecard, thesis
    from .collectors import filings, sec
    sym = symbol.upper().strip()
    missing: list[str] = []
    x = hub.fetch(sym, with_options=False)
    tech = x.get("tech")
    if not tech:
        raise ValueError(_tr("{0}: fiyat verisi bulunamadı", sym))
    price = tech["price"]
    info, prof = x.d("y_info", {}), x.d("profile", {})
    sector = prof.get("sector") or info.get("sector")
    financial = (sector or "") in ("Financial Services", "Financials")
    hist = _safe(_tr("10 yıllık fiyat"), missing, lambda: long_history(sym).data) or {"months": [], "splits": []}
    qf = _safe(_tr("SEC XBRL çeyrekleri"), missing, filings.quarters, sym, hist["splits"])
    rows, qsrc = (qf.data if qf else None) or [], "SEC XBRL"
    if len(rows) < 4:
        rows, qsrc = _safe(_tr("Yahoo çeyrekleri"), missing, yahoo_quarters, sym, default=[]), "Yahoo"
    if financial:
        rows = [r | {"fcf": None} for r in rows]
    if len(rows) < 20:
        missing.append(_tr("20 çeyrek istenir, {0} çeyrek bulundu", len(rows)))
    shares = rows[0]["shares"] if rows else None
    shares = info.get("sharesOutstanding") or shares
    mcap = price * shares if shares else info.get("marketCap")
    if rows and rows[0]["short_inv"] is None:
        missing.append(_tr("kısa vadeli yatırımlar (nakit tutarına dahil değil)"))
    if financial:
        missing.append(_tr("serbest nakit akışı (finans şirketi)"))

    seg_f = _safe(_tr("gelir segmentleri"), missing, filings.segments, sym)
    seg = (seg_f.data if seg_f else None) or None
    if seg and not any(seg.get(k) for k in ("segment", "product", "region")):
        seg = None
    if not seg:
        missing.append(_tr("gelir segmentleri"))
    guid = _safe(_tr("şirket rehberliği"), missing, filings.guidance, sym, rows, default=[])
    scored = [g for g in guid if g["result"] in ("üstünde", "aralıkta", "altında")]
    if not any(g["low"] for g in guid):
        missing.append(_tr("şirket gelir rehberliği"))

    reg = regime.latest()
    q = quality(rows, financial)
    band = valuation_band(rows, hist["months"], mcap)
    d = debt(rows[0]) if rows else None
    ev = mcap + (d or 0) - (q["metrics"].get("cash") or 0) if mcap and rows else None
    est = {r["period"]: r for r in x.d("y_earnings_estimate", [])}
    rest = {r["period"]: r for r in x.d("y_revenue_estimate", [])}
    trend_rows = {r["period"]: r for r in x.d("y_eps_trend", [])}
    if not est.get("+1y"):
        missing.append(_tr("gelecek yıl analist tahmini"))
    card = scorecard.latest(sym)
    sc = scenarios(price, est.get("+1y") or {}, rest.get("+1y") or {}, shares, band, tech.get("trend_score"), (reg or {}).get("overall"))
    ins = hub.insiders(sym, x)["data"]
    insider = {"days": 365, "buys_usd": ins["buys"], "sells_usd": ins["sells"], "sells_90d_usd": ins["sells90"],
               "sells_90d_pct_mcap": _r(_ratio(ins["sells90"], mcap), 3), "transactions": [t for t in ins["tx"] if t["kind"] in ("al", "sat")][:12],
               "source": x.stamp("y_insider_transactions", "Yahoo")}
    if not x.d("y_insider_transactions"):
        insider |= {"buys_usd": None, "sells_usd": None, "sells_90d_usd": None, "sells_90d_pct_mcap": None}
        missing.append(_tr("yönetici işlemleri"))
    th = thesis.for_symbol(sym)
    led = portfolio.build()
    pos = [p for p in portfolio.positions(led=led) if p["symbol"] == sym and p["asset"] in ("stock", "etf")]
    value, cost = sum(p["value"] for p in pos), sum(p["cost"] for p in pos)
    closes = [b["close"] for b in prices.bars(sym) if b["close"] is not None]
    news = context.events_block(hours=24 * 45, min_imp=3, symbol=sym, limit=12)
    dates = _dates(sym)
    if not any(e["kind"] == "earnings" for e in dates):
        missing.append(_tr("sıradaki bilanço tarihi"))
    sg = (seg or {}).get("segment") or []
    main = "segment" if len(sg) > 1 else "product" if (seg or {}).get("product") else "segment"
    fair = (card or {}).get("fair") or {}
    dcf = reverse_dcf(ev, None if financial else ttm(rows, "fcf"))
    rev_hist = [r["revenue"] for r in rows]
    dcf["revenue_growth_ttm_pct"] = _r(_pct(ttm(rows, "revenue"), ttm(rows, "revenue", 4)))
    board = watch_board(tech, rows, q, trend_rows.get("0y") or {}, insider)
    missing += [_tr("izleme göstergesi: {0}", w["name"]) for w in board if w["status"] is None]
    return {
        "symbol": sym, "name": info.get("longName") or prof.get("companyName") or sym, "sector": sector, "industry": prof.get("industry") or info.get("industry"),
        "snapshot": {"as_of": tech["as_of"], "price": _r(price, 2), "market_cap": _r(mcap, 0), "enterprise_value": _r(ev, 0), "shares": shares,
                     "chg_1m_pct": _r(tech["chg_20d"]), "chg_3m_pct": _r(tech["chg_63d"]), "chg_1y_pct": _r(tech["chg_252d"]),
                     "from_52w_high_pct": _r(tech["from_hi52"]), "rsi14": _r(tech["rsi14"], 0), "trend_score": _r(tech["trend_score"], 0),
                     "last_quarter": rows[0]["end"] if rows else None,
                     "position": {"qty": _r(sum(p["qty"] for p in pos), 4), "value_usd": _r(value, 0), "weight_pct": _r(sum(p["weight"] or 0 for p in pos)),
                                  "unreal_pct": _r(_pct(value, cost))} if pos else None},
        "dates_to_watch": dates,
        "business": {"description": info.get("longBusinessSummary"), "segments": seg, "main_split": main if seg else None,
                     "status": "ok" if seg else NA},
        "why_now": {"events": [{k: n[k] for k in ("at", "title", "summary", "importance", "direction", "id")} for n in news]},
        "moat_peers": _safe(_tr("akran karşılaştırması"), missing, _moat, sym, default={"peers": [], "metrics": {}}),
        "management": {"executives": [{"name": e.get("name"), "title": e.get("title")} for e in ins["execs"][:5]], "insider": insider,
                       "guidance_track": {"releases": guid, "compared": len(scored), "above": sum(g["result"] == "üstünde" for g in scored),
                                          "within": sum(g["result"] == "aralıkta" for g in scored), "below": sum(g["result"] == "altında" for g in scored),
                                          "status": "ok" if scored else NA}},
        "canslim": canslim(rows, tech, info, reg),
        "financials": financials(rows, qsrc) if any(rev_hist) else {"quarters": [], "n": 0, "source": NA, "ttm": {}},
        "quality": q,
        "valuation": {"band_10y": band, "reverse_dcf": dcf, "fair_value": {k: fair.get(k) if isinstance(fair.get(k), str) else _r(fair.get(k)) for k in ("fair", "upside", "confidence")} | {"as_of": (card or {}).get("as_of")},
                      "estimates": {"eps_next_year": {k: (est.get("+1y") or {}).get(k) for k in ("low", "avg", "high", "numberOfAnalysts")},
                                    "revenue_next_year": {k: (rest.get("+1y") or {}).get(k) for k in ("low", "avg", "high", "numberOfAnalysts")}}},
        "scenarios": sc,
        "watch": {"weinstein": weinstein(closes), "red_lines": red_lines(tech, th), "board": board,
                  "thesis": thesis.brief(th) if th else None},
        "sources": [s for s in dict.fromkeys([
            _tr("Yahoo günlük kapanış · T {0}", tech["as_of"]), f"{qsrc} · {rows[0]['end']}" if rows else None,
            f"SEC {seg['form']} · {seg['filed']} · {seg['url']}" if seg else None,
            *(f"SEC 8-K Ex-99.1 · {g['filed']} · {g['url']}" for g in guid if g["url"]),
            x.stamp("y_earnings_estimate", "Yahoo"), x.stamp("y_insider_transactions", "Yahoo"), x.stamp("profile")]) if s],
        "missing": list(dict.fromkeys(missing)), "cik": sec.cik_for(sym),
    }


# ── model text ────────────────────────────────────────────

_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def _values(tok: str) -> set[float]:
    """Every way to read a number token: '1.234,5', '1,234.5', '12,5'. A lone separator before three digits is ambiguous, so both count."""
    out = set()
    for dec, grp in ((".", ","), (",", ".")):
        t = tok.replace(grp, "")
        if t.count(dec) <= 1 and (grp not in tok or re.fullmatch(rf"\d{{1,3}}(?:\{grp}\d{{3}})+(?:\{dec}\d+)?", tok)):
            out.add(round(float(t.replace(dec, ".")), 6))
    return out


def numbers_in(obj) -> set[float]:
    """All numbers of the packet (the text form, so dates and numbers inside sentences count too)."""
    out: set[float] = set()
    for tok in _NUM.findall(json.dumps(render_deep(obj, "tr"), ensure_ascii=False, default=str)):
        out |= _values(tok)
    return out


def check(text, allowed: set[float], max_words: int) -> tuple[str | None, list[str]]:
    """(clean text, []) or (None, reasons). Numbers must be in the packet; no order verbs; no markdown walls."""
    if not isinstance(text, str) or not text.strip():
        return None, ["boş"]
    text = " ".join(text.split())
    base = allowed | {float(n) for n in ALLOW_NUMS}
    bad = [t for t in _NUM.findall(text) if not (_values(t) & base)]
    if bad:
        return None, [f"girdide olmayan sayı: {t}" for t in dict.fromkeys(bad)]
    if m := BANNED.search(text):
        return None, [f"emir kipi: {m.group(0)}"]
    if len(text.split()) > max_words:
        return None, ["çok uzun"]
    return text, []


def model_packet(p: dict) -> dict:
    """The packet as the model sees it: large amounts in million $, so the text can quote them as they are."""
    def conv(o):
        if isinstance(o, dict):
            return {k: conv(v) for k, v in o.items() if k not in ("url", "id", "cik", "sources")}
        if isinstance(o, list):
            return [conv(v) for v in o]
        if _n(o) and abs(o) >= 1e5:
            return (f"{o / 1e9:.1f} milyar" if abs(o) >= 1e9 else f"{o / 1e6:.1f} milyon" if abs(o) >= 1e6 else f"{o / 1e3:.1f} bin").replace(".", ",")
        return round(o, 2) if isinstance(o, float) else o
    out = conv(render_deep(p, "tr"))
    out["financials"] = dict(out["financials"], quarters=out["financials"]["quarters"][:9])
    return out


RULES = ("Kurallar: Türkçe, düz metin (markdown yok). YALNIZCA verideki sayıları kullan (ondalık ayırıcı virgül: 2.8 → 2,8); _pct ile biten alanlar yüzdedir. Hesap yapma, yuvarlama, yeni sayı, tarih, "
         "yıl veya yüzde ekleme (sayısı olmayan bir şeyi sözle anlat). Veride olmayan olgu yazma; eksikse 'doğrulanamadı' de. "
         "al/sat/ekle/azalt gibi alım-satım talimatı verme. Yanıt yalnızca istenen JSON olsun.\n")
TEXTS = {"one_liner": 40, "business": 110, "why_now": 110, "moat_peers": 110, "management": 100, "financials": 110, "quality": 100, "valuation": 120}


def author_prompt(mp: dict) -> str:
    return ("Bir hisse için derin rapor yazıyorsun. Bütün sayıları sunucu hesapladı ve aşağıda veriyor; sen yorumu yazıyorsun.\n" + RULES +
            "JSON şeması: {" + ", ".join(f'"{k}": "en fazla {int(v * 0.8)} kelime"' for k, v in TEXTS.items()) + ", "
            '"scenarios": {"bull": {"story": "≤50 kelime", "early_sign": "bu senaryonun başladığını gösterecek ilk gözlenebilir işaret, ≤30 kelime"}, "base": {...}, "bear": {...}}, '
            '"risks": [{"title": "≤8 kelime", "text": "≤50 kelime", "evidence": "veriden dayanak, ≤30 kelime"} 5 adet, en büyüğü ilk], '
            '"pre_mortem": "Bir yıl sonra bu yatırım kötü sonuçlandı: en olası hikâye, ≤110 kelime", '
            '"questions": ["araştırılması gereken açık soru, ≤25 kelime" 5 adet]}\n\nVERİ:\n' + json.dumps(mp, ensure_ascii=False, default=str))


def redteam_prompt(mp: dict, text: dict) -> str:
    return ("Sen bağımsız kırmızı takımsın. Aşağıda bir hisse raporunun metni ve dayandığı veri var. Metnin en zayıf yerlerine, verideki sayılara dayanan "
            "tam 5 güçlü itiraz yaz: atlanan veri, fazla iyimser ya da kötümser yorum, verinin desteklemediği iddia.\n" + RULES +
            '{"objections": [{"claim": "itiraz edilen iddia, ≤25 kelime", "objection": "≤60 kelime", "severity": 1-5}]}\n\nRAPOR:\n' +
            json.dumps(text, ensure_ascii=False) + "\n\nVERİ:\n" + json.dumps(mp, ensure_ascii=False, default=str))


def answer_prompt(mp: dict, text: dict, obj: list[dict]) -> str:
    return ("Bir hisse raporunun yazarısın. Kırmızı takımın itirazlarına aynı sırayla cevap ver. Haklıysa kabul et ve neyin değiştiğini söyle; savunmaya geçme.\n" + RULES +
            '{"answers": [{"verdict": "haklı | kısmen | haksız", "answer": "≤60 kelime"}]}\n\nİTİRAZLAR:\n' + json.dumps(obj, ensure_ascii=False) +
            "\n\nRAPOR:\n" + json.dumps(text, ensure_ascii=False) + "\n\nVERİ:\n" + json.dumps(mp, ensure_ascii=False, default=str))


def _complete(prompt: str) -> tuple[str, str]:
    from . import llm
    routes = [(db.get_setting("karar_llm_provider"), db.get_setting("karar_llm_model"))] + llm.default_routes()
    return llm.complete(prompt, routes=routes, budget="daily", timeout=420)


def write_text(p: dict, completer=None) -> dict:
    """Author → red team → answers, each checked against the packet. Returns the text blocks and the audit."""
    from . import llm
    completer = completer or _complete
    mp = model_packet(p)
    allowed = numbers_in(mp)
    audit = {"checked": 0, "accepted": 0, "rejected": [], "calls": 0, "model": None, "status": "ok", "numbers_in_packet": len(allowed)}

    def ok(path: str, text, words: int):
        audit["checked"] += 1
        t, why = check(text, allowed, words)
        if t is None:
            audit["rejected"].append({"field": path, "why": why})
        else:
            audit["accepted"] += 1
        return t

    def call(prompt: str) -> dict:
        audit["calls"] += 1
        raw, audit["model"] = completer(prompt)
        d = llm.parse_json(raw)
        return d if isinstance(d, dict) else {}

    def items(v) -> list[dict]:
        return [i for i in v if isinstance(i, dict)] if isinstance(v, list) else []
    out = {"texts": {k: None for k in TEXTS}, "scenarios": {}, "risks": [], "pre_mortem": None, "questions": [], "red_team": []}
    try:
        d = call(author_prompt(mp))
        out["texts"] = {k: ok(k, d.get(k), int(w * 1.3)) for k, w in TEXTS.items()}
        sc = d.get("scenarios") if isinstance(d.get("scenarios"), dict) else {}
        for k in ("bull", "base", "bear"):
            s = sc.get(k) if isinstance(sc.get(k), dict) else {}
            out["scenarios"][k] = {f: ok(f"scenarios.{k}.{f}", s.get(f), w) for f, w in (("story", 70), ("early_sign", 45))}
        for i, r in enumerate(items(d.get("risks"))[:5]):
            t = {f: ok(f"risks[{i}].{f}", r.get(f), w) for f, w in (("title", 14), ("text", 70), ("evidence", 45))}
            if t["title"] and t["text"]:
                out["risks"].append(t)
        out["pre_mortem"] = ok("pre_mortem", d.get("pre_mortem"), 150)
        qs = d.get("questions") if isinstance(d.get("questions"), list) else []
        out["questions"] = [q for i, q in enumerate(ok(f"questions[{i}]", q, 40) for i, q in enumerate(qs[:5])) if q]
        clean = {k: v for k, v in out.items() if k != "red_team"}
        obj = []
        for i, o in enumerate(items(call(redteam_prompt(mp, clean)).get("objections"))[:5]):
            t = {f: ok(f"red_team[{i}].{f}", o.get(f), w) for f, w in (("claim", 40), ("objection", 85))}
            if t["objection"]:
                sev = o.get("severity")
                obj.append(t | {"severity": sev if isinstance(sev, int) and 1 <= sev <= 5 else None})
        if obj:
            ans = items(call(answer_prompt(mp, clean, obj)).get("answers"))
            for i, o in enumerate(obj):
                a = ans[i] if i < len(ans) else {}
                o["answer"] = ok(f"red_team[{i}].answer", a.get("answer"), 85)
                o["verdict"] = a.get("verdict") if a.get("verdict") in ("haklı", "kısmen", "haksız") else None
        out["red_team"] = obj
    except llm.LLMError as exc:
        log.warning("deep report text incomplete: %s", exc)
        audit["status"] = "model_unavailable" if audit["model"] is None else "incomplete"
    return out | {"audit": audit}


# ── assemble, store, read ─────────────────────────────────

def rule_risks(p: dict) -> list[dict]:
    """Risks the numbers show by themselves (always present, also without a model)."""
    out = [{"title": w["name"], "text": _tr("{0}: {1} (kırmızı eşik {2})", w["name"], tr_n(w["value"], 1), tr_n(w["red"], 1)), "source": "watch"}
           for w in p["watch"]["board"] if w["status"] == "red"]
    for k, name in (("pe", "F/K"), ("ps", "F/S")):
        b = p["valuation"]["band_10y"].get(k) or {}
        if (b.get("percentile") or 0) >= 90:
            out.append({"title": _tr("Çarpan kendi geçmişinin tepesinde"), "source": "valuation",
                        "text": _tr("{0} {1}, geçmişinin {2}. yüzdeliğinde (medyan {3})", name, tr_n(b["now"], 1), tr_n(b["percentile"], 0), tr_n(b["median"], 1))})
            break
    return out


def assemble(p: dict, t: dict) -> dict:
    tx, sc = t["texts"], p["scenarios"]
    if sc.get("items"):
        sc = sc | {"items": {k: v | (t["scenarios"].get(k) or {"story": None, "early_sign": None}) for k, v in sc["items"].items()}}
    rr = rule_risks(p)
    band = [sc["items"]["bear"]["target"], sc["items"]["bull"]["target"]] if sc.get("items") else None
    top = t["risks"][0]["title"] if t["risks"] else rr[0]["title"] if rr else None
    miss = list(p["missing"])
    if t["audit"]["status"] != "ok":
        miss.append(_tr("model yorumu"))
    sec = {k: p[k] | {"comment": tx.get(k)} for k in ("business", "why_now", "moat_peers", "management", "financials", "quality", "valuation")}
    return {"symbol": p["symbol"], "name": p["name"], "sector": p["sector"], "industry": p["industry"], "version": VERSION, "created_at": utcnow_iso(),
            "as_of": p["snapshot"]["as_of"], "one_liner": tx.get("one_liner"), "snapshot": p["snapshot"],
            "strip": {"canslim": f"{p['canslim']['passed']}/{p['canslim']['checked']}", "scenario_band": band,
                      "expected_return_pct": sc.get("expected_return_pct"), "biggest_risk": top, "red_team_count": len(t["red_team"]),
                      "red_indicators": sum(w["status"] == "red" for w in p["watch"]["board"])},
            "dates_to_watch": p["dates_to_watch"], **{k: sec[k] for k in ("business", "why_now", "moat_peers", "management")}, "canslim": p["canslim"],
            **{k: sec[k] for k in ("financials", "quality", "valuation")}, "scenarios": sc,
            "risks": {"items": t["risks"], "rule_based": rr, "pre_mortem": t["pre_mortem"]}, "red_team": t["red_team"], "watch": p["watch"],
            "questions": t["questions"], "sources": p["sources"], "missing": miss, "audit": t["audit"],
            "note": _tr("Kural ve veri çıktısı; alım/satım önerisi değildir.")}


def save(r: dict) -> int:
    return db.execute("INSERT INTO deep_reports(symbol, created_at, as_of, quarter, model, status, body) VALUES (?,?,?,?,?,?,?)",
                      (r["symbol"], r["created_at"], r["as_of"], r["snapshot"]["last_quarter"], r["audit"]["model"], r["audit"]["status"],
                       json.dumps(r, ensure_ascii=False, default=str)))


def latest(symbol: str) -> dict | None:
    r = db.query_one("SELECT body FROM deep_reports WHERE symbol = ? ORDER BY id DESC LIMIT 1", (symbol.upper().strip(),))
    return json.loads(r["body"]) if r else None


def build(symbol: str, use_llm: bool = True, completer=None) -> dict:
    p = packet(symbol)
    if use_llm:
        t = write_text(p, completer)
    else:
        t = {"texts": {}, "scenarios": {}, "risks": [], "pre_mortem": None, "questions": [], "red_team": [],
             "audit": {"checked": 0, "accepted": 0, "rejected": [], "calls": 0, "model": None, "status": "no_model"}}
    prev = latest(symbol)
    r = assemble(p, t)
    r["changes_since_last"] = diff(prev, r)
    save(r)
    sync_signals([r])
    return r


def diff(prev: dict | None, r: dict) -> list[dict]:
    """What moved against the previous report of the same stock."""
    if not prev:
        return []
    out = []
    for k, name in (("bear", _tr("ayı hedefi")), ("base", _tr("baz hedef")), ("bull", _tr("boğa hedefi"))):
        a, b = (((x["scenarios"].get("items") or {}).get(k) or {}).get("target") for x in (prev, r))
        if _n(a) and _n(b) and a and abs(b / a - 1) >= 0.05:
            out.append({"what": name, "from": a, "to": b})
    old = {w["key"]: w["status"] for w in prev["watch"]["board"]}
    out += [{"what": w["name"], "from": old[w["key"]], "to": w["status"]} for w in r["watch"]["board"] if w["key"] in old and old[w["key"]] != w["status"]]
    a, b = prev["watch"]["weinstein"].get("stage"), r["watch"]["weinstein"].get("stage")
    if a != b:
        out.append({"what": _tr("Weinstein evresi"), "from": a, "to": b})
    if prev["snapshot"]["last_quarter"] != r["snapshot"]["last_quarter"]:
        out.append({"what": _tr("son çeyrek"), "from": prev["snapshot"]["last_quarter"], "to": r["snapshot"]["last_quarter"]})
    return out


# ── signals and jobs ──────────────────────────────────────

def report_signals(r: dict) -> tuple[list[dict], set]:
    sym, found, checked = r["symbol"], [], set()
    for w in r["watch"]["board"]:
        if w["status"] is None:
            continue
        checked.add((sym, "watch:" + w["key"]))
        if w["status"] == "red":
            found.append({"symbol": sym, "key": "watch:" + w["key"], "severity": 3, "value": w["value"], "threshold": w["red"],
                          "crossed": f"{w['key']}{'<' if w['worse'] == 'below' else '>'}{w['red']}", "as_of": r["as_of"],
                          "headline": _tr("{0}: {1} kırmızı eşiği geçti ({2}, eşik {3}).", sym, w["name"], tr_n(w["value"], 1), tr_n(w["red"], 1))})
    lines = r["watch"]["red_lines"]
    checked |= {(sym, "redline:" + k) for k in ("sma200", "lo52", *(x["key"] for x in lines))}
    for x in lines:
        if x["distance_pct"] is not None and x["distance_pct"] <= REDLINE_PCT:
            under = x["distance_pct"] < 0
            found.append({"symbol": sym, "key": "redline:" + x["key"], "severity": 3 if under else 2, "value": x["distance_pct"], "threshold": 0 if under else REDLINE_PCT,
                          "crossed": f"{x['key']}<0%" if under else f"{x['key']}<=3%", "as_of": r["as_of"],
                          "headline": _tr("{0}: fiyat kırmızı çizginin altında ({1} {2}$).", sym, x["name"], tr_n(x["level"], 2)) if under else
                          _tr("{0}: fiyat kırmızı çizgiye %{1} uzakta ({2} {3}$).", sym, tr_n(x["distance_pct"], 1), x["name"], tr_n(x["level"], 2))})
    return found, checked


def sync_signals(reports: list[dict]) -> dict:
    found, checked = [], set()
    for r in reports:
        f, c = report_signals(r)
        found += f
        checked |= c
    return signals.sync(KIND, found, checked)


def held() -> list[str]:
    """Stocks in the portfolio (largest first). ETFs have no company report."""
    from . import portfolio
    out: dict[str, float] = {}
    for p in portfolio.positions():
        if p["asset"] == "stock" and p["value"] > 1:
            out[p["symbol"]] = out.get(p["symbol"], 0) + p["value"]
    return sorted(out, key=lambda s: -out[s])


def refresh_watch() -> dict:
    """Nightly, cheap: new prices against the stored red lines and price indicators; the rest of the report stays."""
    out = []
    for sym in held():
        r = latest(sym)
        t = _safe("technicals", [], technicals.snapshot, sym) if r else None
        if not t:
            continue
        from . import thesis
        w = r["watch"]
        px = {"sma200": _pct(t["price"], t["sma200"]), "drawdown": t["from_hi52"]}
        for b in w["board"]:
            if b["key"] in px and _n(px[b["key"]]):
                v = px[b["key"]]
                b["value"], b["status"] = _r(v, 2), "red" if v < b["red"] else "yellow" if v < b["yellow"] else "green"
        w["red_lines"] = red_lines(t, thesis.for_symbol(sym))
        out.append(r | {"as_of": t["as_of"]})
    return sync_signals(out)


def due_after_earnings() -> list[str]:
    """Held stocks that reported (or filed a new quarter) after their last report was written."""
    out = []
    now = utcnow()
    for sym in held():
        r = db.query_one("SELECT created_at, quarter FROM deep_reports WHERE symbol = ? ORDER BY id DESC LIMIT 1", (sym,))
        if not r:
            out.append(sym)
            continue
        reported = db.query_one("SELECT 1 FROM macro_calendar WHERE key = ? AND release_at > ? AND release_at <= ?",
                                (f"earnings:{sym}", r["created_at"], iso(now - timedelta(hours=3))))
        q = db.query_one("SELECT MAX(period_end) m FROM fundamentals WHERE symbol = ?", (sym,))["m"]
        if reported or (q and r["quarter"] and q > r["quarter"]):
            out.append(sym)
    return out


def run(symbols: list[str], use_llm: bool = True) -> dict:
    done, failed = [], []
    for s in symbols:
        try:
            build(s, use_llm)
            done.append(s)
        except Exception:  # noqa: BLE001 - one stock must not stop the others
            log.exception("deep report %s failed", s)
            failed.append(s)
    # stocks that left the portfolio: their signals are over
    gone = {r["symbol"] for r in db.query("SELECT DISTINCT symbol FROM signals WHERE kind = ? AND state != 'resolved'", (KIND,))} - set(held()) - set(symbols)
    for r in db.query("SELECT symbol, key FROM signals WHERE kind = ? AND state != 'resolved'", (KIND,)):
        if r["symbol"] in gone:
            signals.resolve(KIND, r["symbol"], r["key"])
    return {"done": done, "failed": failed}


def weekly_job() -> None:
    run(held())


def nightly_job() -> None:
    run(due_after_earnings())
    refresh_watch()


def brief(r: dict) -> dict:
    s = r["scenarios"].get("items") or {}
    return {"symbol": r["symbol"], "as_of": r["as_of"], "created_at": fmt_local(r["created_at"]), "one_liner": r["one_liner"], "strip": r["strip"],
            "targets": {k: {f: v.get(f) for f in ("probability_pct", "target", "return_pct")} for k, v in s.items()},
            "stage": r["watch"]["weinstein"].get("label"), "red": [w["name"] for w in r["watch"]["board"] if w["status"] == "red"],
            "changes": r.get("changes_since_last") or [], "missing_n": len(r["missing"]), "audit_status": r["audit"]["status"]}


def next_weekly(now: datetime | None = None) -> str:
    now = now or datetime.now(config.LOCAL_TZ)
    d = now.replace(hour=3, minute=0, second=0, microsecond=0) + timedelta(days=(6 - now.weekday()) % 7)
    return (d if d > now else d + timedelta(days=7)).isoformat(timespec="minutes")


def context_block() -> dict:
    rows = db.query("SELECT body FROM deep_reports WHERE id IN (SELECT MAX(id) FROM deep_reports GROUP BY symbol)")
    own = held()
    reps = sorted((json.loads(r["body"]) for r in rows), key=lambda r: own.index(r["symbol"]) if r["symbol"] in own else 99)
    reps = [r for r in reps if r["symbol"] in own]
    src = "SEC XBRL / 8-K, Yahoo, FMP"
    if not reps:
        return signals.empty_block(src, "report SYM --refresh", next_weekly())
    red = [r["symbol"] for r in reps if r["strip"]["red_indicators"]]
    return signals.block(kinds=KIND, as_of=min(r["as_of"] for r in reps), source=src, severity=0,
                         headline=_tr("{0} pozisyonun derin raporu var; {1} tanesinde kırmızı gösterge var.", len(reps), len(red)),
                         metrics=[brief(r) for r in reps], next_check=next_weekly(),
                         missing=[_tr("{0}: rapor yok", s) for s in own if s not in {r["symbol"] for r in reps}])
