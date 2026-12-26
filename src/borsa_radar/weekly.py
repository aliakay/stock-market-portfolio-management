"""Sunday "Haftaya bakış": template-only weekly Telegram digest (no LLM).

Last week: portfolio vs S&P 500, best/worst holdings, regime now vs a week
ago, setups decided, price alerts fired. Next week: theses to review,
holdings' earnings with options-implied moves, important macro releases.
Every number comes from the radar's own tables; missing → "doğrulanamadı".
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from . import config, db, notifier
from .i18n import N_, _tr
from .notifier import esc
from .util import iso, to_local, tr_n, utcnow

log = logging.getLogger(__name__)

KIND = "weekly"
MAX_CHARS = 3500
NA = "doğrulanamadı"
DAYS3 = ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]


def _pct(v, d: int = 1) -> str:
    return NA if v is None else "%" + tr_n(v, d, sign=True)


def _usd(v, sign: bool = True) -> str:
    if v is None:
        return NA
    s = tr_n(abs(v), 0)
    return (("+" if v >= 0 else "−") if sign else ("−" if v < 0 else "")) + s + "$"


def _dm(day: str) -> str:
    d = date.fromisoformat(day[:10])
    return f"{DAYS3[d.weekday()]} {d:%d.%m}"


# ── gather: every number once; the text and `data` are both made from this ──

FAILED = {"error": True}           # a section that raised; an empty one has its own shape


def _safe(label: str, fn, default=None):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        log.warning("weekly %s failed: %s", label, exc)
        return default


def _g_portfolio() -> dict:
    from . import portfolio, prices
    perf = portfolio.total_perf()
    w = (perf.get("periods") or {}).get("week")
    if not w:
        return {"week": None, "moves": []}
    as_of = perf["as_of"]
    spx = (w.get("bench") or {}).get("SPX")
    diff = w["pct"] - spx if w.get("pct") is not None and spx is not None else None
    moves = []
    for p in portfolio.positions():
        if p["asset"] not in ("stock", "etf"):
            continue
        s = prices.series(p["symbol"], (date.fromisoformat(w["from"]) - timedelta(days=10)).isoformat())
        c0, c1 = s.at(w["from"]), s.at(as_of)
        if c0 and c1:
            moves.append({"symbol": p["symbol"], "pct": (c1 / c0 - 1) * 100, "usd": p["qty"] * p["multiplier"] * (c1 - c0)})
    moves.sort(key=lambda m: m["pct"], reverse=True)
    return {"week": {"from": w["from"], "as_of": as_of, "pct": w.get("pct"), "pnl": w.get("pnl"), "spx_pct": spx, "diff": diff}, "moves": moves,
            "best": [m for m in moves[:3] if m["pct"] > 0], "worst": [m for m in reversed(moves[-3:]) if m["pct"] < 0]}


def _g_regime() -> dict:
    from . import regime
    hist = regime.history((date.today() - timedelta(days=30)).isoformat())
    if not hist:
        return {"now": None, "then": None}
    now = hist[-1]
    ref_day = (date.fromisoformat(now["day"]) - timedelta(days=7)).isoformat()
    return {"now": now, "then": next((r for r in reversed(hist) if r["day"] <= ref_day), None)}


def _g_setups(since: str) -> dict:
    from . import setups
    rows = [setups.load(r) for r in db.query(
        "SELECT * FROM setups WHERE source = 'live' AND exit_day IS NOT NULL AND exit_day > ? ORDER BY exit_day", (since,))]
    return {"rows": rows, "record": setups.track_record()["all"]}


def _g_alerts() -> dict:
    from .alerts import label
    since = iso(utcnow() - timedelta(days=7))
    return {"rows": [dict(r) | {"label": label(dict(r))} for r in
                     db.query("SELECT * FROM price_alerts WHERE fired_at IS NOT NULL AND fired_at >= ? ORDER BY fired_at", (since,))]}


def _g_theses() -> dict:
    from . import thesis
    horizon = (date.today() + timedelta(days=7)).isoformat()
    return {"rows": [t for t in thesis.all_(include_closed=False)
                     if t["triggered"] or t["review_due"] or (t["next_review"] and t["next_review"] <= horizon)]}


def _g_earnings() -> dict:
    from . import earnings
    u = earnings.upcoming(7, quick=True)
    rows = []
    for b in u["soon"]:
        live = b
        if b["held"]:   # fresh chain for holdings
            live = _safe(f"earnings {b['symbol']}", lambda s=b["symbol"]: earnings.build(s), None) or b
        n, im, st = live["next"] or b["next"], live["implied"], live["stats"]
        rows.append({"symbol": b["symbol"], "held": b["held"], "date": n["date"], "timing": n.get("timing"), "timing_tr": n["timing_tr"],
                     "eps_est": live["est"]["eps"] if live["est"]["eps"] is not None else n.get("eps"), "implied_pct": im["pct"] if im else None,
                     "implied_usd": live["exposure"].get("risk_implied") if im else None, "past_avg_abs_pct": st["avg_abs"] if st["n_moves"] else None})
    return {"rows": rows, "unknown": u["unknown"]}


def _g_macro() -> dict:
    from .collectors import macro
    return {"rows": [dict(r) for r in macro.upcoming(24 * 7) if (r["importance"] or 0) >= 3 and not str(r["key"]).startswith("earnings:")]}


def _g_virtual(since: str) -> dict:
    """The separate paper portfolios over the same week, each against the same money in SPY. One that started inside
    the week is measured from its start."""
    from . import portfolio, portfolios

    def change(points: list[dict]) -> float | None:
        if not points:
            return None
        base = next((x["value"] for x in reversed(points) if x["time"] <= since), 0.0)      # cumulative %, 0 before the start
        return ((100 + points[-1]["value"]) / (100 + base) - 1) * 100 if base > -100 else None

    def trade(t: dict) -> dict:
        return {"id": t["id"], "day": portfolio.ny_day(t["ts"])} | {k: t.get(k) for k in ("type", "symbol", "qty", "price", "currency", "reason", "realized", "realized_pct")}

    rows = []
    for p in portfolios.list_():
        if p["kind"] != "virtual":
            continue
        r = portfolios.report(p["code"])
        pts = r["chart"]["portfolio"]
        pct, spy = change(pts), change(r["chart"]["bench"])
        rows.append({"code": r["code"], "name": r["name"], "currency": r["currency"], "from": max(since, pts[0]["time"]) if pts else None, "as_of": r["as_of"],
                     "started_this_week": bool(pts) and pts[0]["time"] > since, "pct": pct, "spy_pct": spy, "diff": pct - spy if pct is not None and spy is not None else None,
                     "trades": [t for t in map(trade, r["trades"]) if t["day"] > since],
                     "sells_without_postmortem": [trade(t) for t in r["trades"] if t["type"] == "sell" and not t["postmortems"]]})
    return {"rows": rows}


def _g_lab(since: str) -> dict:
    from . import strateji
    return {"rows": [t for t in strateji.closed_trades(1000) if t["exit_day"] and t["exit_day"] > since]}


def gather() -> dict:
    pf = _safe("portfolio", _g_portfolio, FAILED)
    since = (pf.get("week") or {}).get("from") or (date.today() - timedelta(days=7)).isoformat()
    return {"since": since, "portfolio": pf, "regime": _safe("regime", _g_regime, FAILED), "setups": _safe("setups", lambda: _g_setups(since), FAILED),
            "alerts": _safe("alerts", _g_alerts, FAILED), "theses": _safe("theses", _g_theses, FAILED), "earnings": _safe("earnings", _g_earnings, FAILED),
            "macro": _safe("macro", _g_macro, FAILED), "virtual": _safe("virtual", lambda: _g_virtual(since), FAILED), "lab": _safe("lab", lambda: _g_lab(since), FAILED)}


# ── text sections (each returns a list of lines; first line is the heading) ──

def _portfolio(g: dict) -> list[str]:
    if g is FAILED:
        return ["<b>Geçen hafta</b>", f"Portföy {NA}."]
    w = g["week"]
    if not w:
        return ["<b>Geçen hafta</b>", f"Portföy performansı {NA}."]
    diff = w["diff"]
    lines = [f"<b>Geçen hafta</b> ({esc(_dm(w['from']))} → {esc(_dm(w['as_of']))} kapanışı)"]
    verdict = "" if diff is None else (f" → endeksin {tr_n(abs(diff), 1)} puan {'önünde' if diff >= 0 else 'gerisinde'}")
    lines.append(f"Portföy {_pct(w['pct'])} ({_usd(w['pnl'])}) · S&amp;P 500 {_pct(w['spx_pct'])}{verdict}")
    if not g["moves"]:
        return lines + [f"Pozisyon bazında haftalık değişim {NA}."]
    for head, rows in (("En iyi", g["best"]), ("En kötü", g["worst"])):
        if rows:
            lines.append(f"{head}: " + ", ".join(f"{esc(m['symbol'])} {_pct(m['pct'])} ({_usd(m['usd'])})" for m in rows))
    return lines


def _regime(g: dict) -> list[str]:
    if g is FAILED or not g["now"]:
        return [f"Rejim {NA}."]
    now, then = g["now"], g["then"]
    s = f"Rejim: <b>{esc(now['label'])}</b> {tr_n(now['overall'], 0)} ({esc(_dm(now['day']))})"
    if then:
        d = now["overall"] - then["overall"] if now["overall"] is not None and then["overall"] is not None else None
        same = then["label"] == now["label"]
        s += (f" · bir hafta önce {esc(then['label'])} {tr_n(then['overall'], 0)}"
              + (f" ({tr_n(d, 0, sign=True)} puan{'' if same else ', etiket değişti'})" if d is not None else ""))
    else:
        s += f" · bir hafta önceki değer {NA}"
    return [s]


def _setups(g: dict) -> list[str]:
    if g is FAILED:
        return [f"Setup {NA}."]
    rows, tr = g["rows"], g["record"]
    rec = (f"genel isabet %{tr_n(tr['hit'], 0)} ({tr['hits']}/{tr['decided']}), ort. {tr_n(tr['avg_r'], 2, sign=True)}R"
           if tr.get("decided") else f"henüz sonuçlanan setup yok ({tr.get('open', 0)} açık)")
    if not rows:
        return [f"Setup: bu hafta sonuçlanan yok · {rec}"]
    lines = [f"Setup: bu hafta {len(rows)} sonuçlandı · {rec}"]
    for r in rows[:5]:
        rm = f" {tr_n(r['r_mult'], 2, sign=True)}R" if r.get("r_mult") is not None else ""
        lines.append(f"• {esc(r['symbol'])} {esc(r['name_tr'])} → {esc(r['status_tr'])}{rm} ({esc(_dm(r['exit_day']))})")
    return lines


def _alerts(g: dict) -> list[str]:
    rows = g.get("rows")
    if not rows:
        return []
    lines = [f"Fiyat alarmları: {len(rows)} tetiklendi"]
    for r in rows[:5]:
        val = f" (değer {tr_n(r['fired_value'])})" if r.get("fired_value") is not None else ""
        lines.append(f"• {esc(r['label'])}{val} · {esc(to_local(r['fired_at']).strftime('%d.%m'))}")
    return lines


def _theses(g: dict) -> list[str]:
    due = []
    for t in g.get("rows") or []:
        why = []
        if t["triggered"]:
            why.append("kural tetiklendi: " + ", ".join(r["label"] for r in t["triggered"][:2]))
        if t["review_due"]:
            why.append("gözden geçirme zamanı geçti")
        elif t["next_review"] and t["next_review"] <= (date.today() + timedelta(days=7)).isoformat():
            why.append(f"gözden geçirme {_dm(t['next_review'])}")
        due.append(f"• {esc(t['symbol'])}: {esc('; '.join(why))}")
    return [f"<b>Tezler</b> ({len(due)})"] + due[:6] if due else []


def _earnings(g: dict) -> list[str]:
    lines = ["<b>Bu hafta bilançolar</b>"]
    if g is FAILED:
        return lines + [NA]
    held, watch = ([r for r in g["rows"] if bool(r["held"]) is h] for h in (True, False))
    if not held and not watch:
        return lines + ["Portföy ve izleme listesinde bilanço yok."]
    for r in held:
        parts = [f"• <b>{esc(r['symbol'])}</b> {esc(_dm(r['date']))} {esc(r['timing_tr'])}"]
        if r["eps_est"] is not None:
            parts.append(f"EPS bekl. {tr_n(r['eps_est'])}$")
        if r["implied_pct"] is not None:
            risk = f", pozisyonda ±{tr_n(r['implied_usd'], 0)}$" if r["implied_usd"] is not None else ""
            parts.append(f"opsiyon ±%{tr_n(r['implied_pct'], 1)}{risk}")
        else:
            parts.append(f"opsiyon hareketi {NA}")
        if r["past_avg_abs_pct"] is not None:
            parts.append(f"geçmiş ort. ±%{tr_n(r['past_avg_abs_pct'], 1)}")
        lines.append(" · ".join(parts))
    if watch:
        lines.append("İzleme listesi: " + ", ".join(f"{esc(r['symbol'])} {esc(_dm(r['date']))}" for r in watch[:8]))
    return lines


def _macro(g: dict) -> list[str]:
    rows = g.get("rows")
    if not rows:
        return []
    lines = ["<b>Makro takvim</b>"]
    for r in rows[:8]:
        loc = to_local(r["release_at"])
        star = "🔥" if r["importance"] >= 5 else "⭐" if r["importance"] >= 4 else "·"
        lines.append(f"{star} {DAYS3[loc.weekday()]} {loc:%d.%m %H:%M} {esc(r['name'])}")
    if len(rows) > 8:
        lines.append(f"… ve {len(rows) - 8} veri daha")
    return lines


# ── data (the same numbers for a machine reader) ──────────

SECTION_TR = {"portfolio": N_("Portföy"), "regime": N_("Rejim"), "setups": N_("Setup'lar"), "alerts": N_("Fiyat alarmları"), "theses": N_("Tezler"), "earnings": N_("Bilançolar"),
              "macro": N_("Makro takvim"), "virtual": N_("Sanal portföyler"), "lab": N_("Strateji laboratuvarı")}


def _rnd(v):
    if isinstance(v, dict):
        return {k: _rnd(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_rnd(x) for x in v]
    return round(v, 2) if isinstance(v, float) else v


def _pick(rows: list[dict] | None, *keys: str) -> list[dict] | None:
    return None if rows is None else [{k: r.get(k) for k in keys} for r in rows]


def _missing(g: dict) -> list[str]:
    out = [_tr("{0}: hesaplanamadı", _tr(SECTION_TR[k])) for k in SECTION_TR if g[k] is FAILED]
    pf, rg = g["portfolio"], g["regime"]
    if pf is not FAILED:
        if not pf["week"]:
            out.append(_tr("portföyde işlem yok"))
        else:
            out += [_tr("S&P 500 haftalık değişimi")] if pf["week"]["spx_pct"] is None else []
            out += [_tr("pozisyon bazında haftalık değişim")] if not pf["moves"] else []
    if rg is not FAILED:
        out += [_tr("rejim hesaplanmadı")] if not rg["now"] else [_tr("bir hafta önceki rejim")] if not rg["then"] else []
    er = g["earnings"]
    if er is not FAILED:
        out += [_tr("{0}: opsiyonların fiyatladığı bilanço hareketi", r["symbol"]) for r in er["rows"] if r["held"] and r["implied_pct"] is None]
        if er["unknown"]:
            out.append(_tr("sıradaki bilanço tarihi bilinmeyenler: {0}", ", ".join(er["unknown"])))
    for v in g["virtual"].get("rows") or []:
        if v["diff"] is None:
            out.append(_tr("{0}: haftalık getiri ya da SPY kıyası yok", v["code"]))
    return out


def _data(g: dict) -> dict:
    pf, rg, today = g["portfolio"], g["regime"], date.today()
    w = pf.get("week")
    reg = lambda r: r and {"day": r["day"], "label": r["label"], "score": r["overall"]}  # noqa: E731
    theses = g["theses"].get("rows")
    return _rnd({
        "period": {"from": g["since"], "as_of": w and w["as_of"], "next_from": today.isoformat(), "next_to": (today + timedelta(days=7)).isoformat()},
        "portfolio": w and {k: w[k] for k in ("pct", "pnl", "spx_pct", "diff")}, "best": pf.get("best", []), "worst": pf.get("worst", []),
        "regime": {"now": reg(rg.get("now")), "week_ago": reg(rg.get("then"))},
        "setups_closed": _pick(g["setups"].get("rows"), "symbol", "name_tr", "day", "status", "status_tr", "r_mult", "exit_day"),
        "alerts_fired": _pick(g["alerts"].get("rows"), "id", "symbol", "label", "level", "fired_value", "fired_at", "note"),
        "theses_due": None if theses is None else [{"symbol": t["symbol"], "status": t["status"], "rules_triggered": [r["label"] for r in t["triggered"]], "review_due": t["review_due"],
                                                    "next_review": t["next_review"]} for t in theses],
        "earnings_next_week": _pick(g["earnings"].get("rows"), "symbol", "held", "date", "timing", "timing_tr", "eps_est", "implied_pct", "implied_usd", "past_avg_abs_pct"),
        "macro_next_week": _pick(g["macro"].get("rows"), "release_at", "name", "importance"),
        "virtual": g["virtual"].get("rows"),
        "lab_closed": _pick(g["lab"].get("rows"), "strategy", "strategy_name", "symbol", "entry_day", "entry_px", "exit_day", "exit_px", "ret", "held", "why", "in_book"),
        "missing": _missing(g)})


# ── assemble ──────────────────────────────────────────────

def report() -> dict:
    """{text, chars, data}: what `borsa-radar haftalik --json` prints. A section that failed is null in `data` and named in `missing`."""
    g = gather()
    text = _text(g)
    return {"text": text, "chars": len(text), "data": _data(g)}


def build() -> str:
    return _text(gather())


def _text(g: dict) -> str:
    today = datetime.now(config.LOCAL_TZ)
    blocks = [_portfolio(g["portfolio"]) + _regime(g["regime"]) + _setups(g["setups"]) + _alerts(g["alerts"]), _theses(g["theses"]), _earnings(g["earnings"]), _macro(g["macro"])]
    head = f"<b>🗓 Haftaya bakış · {today:%d.%m.%Y}</b>"
    foot = f"🔗 {config.PUBLIC_BASE_URL}/bilancolar · {config.PUBLIC_BASE_URL}/portfolio"

    def render(bs):
        return "\n\n".join([head] + ["\n".join(b) for b in bs if b] + [foot])

    text = render(blocks)
    # keep under the limit: trim the longest lists first (macro, earnings watch lines, setups detail)
    order = [3, 2, 1, 0]
    while len(text) > MAX_CHARS:
        for i in order:
            if len(blocks[i]) > 2:
                blocks[i] = blocks[i][:-1]
                break
        else:
            text = text[:MAX_CHARS - 1] + "…"
            break
        text = render(blocks)
    return text


def send(force: bool = False) -> bool:
    day = datetime.now(config.LOCAL_TZ).strftime("%Y-%m-%d")
    if not force and db.query_one("SELECT 1 FROM digests WHERE kind = ? AND day = ?", (KIND, day)):
        return False
    text = build()
    db.execute("INSERT INTO digests(kind, day, content, created_at) VALUES (?, ?, ?, ?) "
               "ON CONFLICT(kind, day) DO UPDATE SET content = excluded.content, created_at = excluded.created_at",
               (KIND, day, text, iso(utcnow())))
    return notifier.send_now(text, kind="digest")
