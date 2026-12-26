"""Scoreboard: did the ideas of the radar and of Claude work? One table over records that already exist.

`borsa-radar skor --json`. Three groups, never merged into one ranking because they are measured differently:
  portfolios  the main portfolio and every virtual one: closed positions and time-weighted return in %, next to SPY
  lab         the lab strategies: live paper signals in %, next to the `test` window of the last lab run (never `train`)
  setups      the setup scanner: results in R, live next to the backtest, all together and per setup type
Health compares only what has a live and a test record. The nightly job stores the result; the context reads the stored one.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from . import config, db, portfolio, portfolios, prices, setups, signals, strateji
from .i18n import N_, _tr
from .news_digest import wilson
from .util import tr_n, utcnow_iso

log = logging.getLogger(__name__)
KIND = "scoreboard"
CURSOR = "scoreboard"                 # the stored result (`cursors` table)
MIN_N, MIN_REGIME_N = 20, 10
Z90 = 1.6449                          # two-sided 90%
MIN_QUALITY = 50                      # the default of setups.track_record
SOURCE = N_("radar defteri, sanal defterler, laboratuvar ve setup kayıtları, Yahoo kapanış")
HEALTH_TR = {"yetersiz": N_("yetersiz veri"), "testin_altinda": N_("testin altında"), "uyumlu": N_("testle uyumlu")}


# ── pure helpers ──────────────────────────────────────────

def _r(v, d: int = 2):
    return None if v is None else round(v, d)


def max_drawdown(index: list[float]) -> float | None:
    """Deepest fall from a running peak in percent (≤ 0). `index` is a return index that started at 1."""
    if not index:
        return None
    peak, worst = 1.0, 0.0
    for v in index:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1)
    return worst * 100


def health(live_n: int, live_win: float | None, test_n: int, test_win: float | None) -> dict:
    """Live win rate against the test's. Under MIN_N closed trades nothing is said; status None = there is no test record."""
    upper = wilson(round(live_win * live_n / 100), live_n, Z90, digits=6)[1] if live_n and live_win is not None else None
    status = None if not test_n or test_win is None else "yetersiz" if live_n < MIN_N or upper is None else "testin_altinda" if upper < test_win else "uyumlu"
    return {"status": status, "live_n": live_n, "live_win_pct": _r(live_win, 1), "live_wilson90_upper_pct": _r(upper, 1), "test_n": test_n, "test_win_pct": _r(test_win, 1)}


def by_regime(items: list[tuple], labels: dict[str, str]) -> tuple[dict, int]:
    """items: (entry day, won or None, result or None). Returns the groups and how many trades have no regime that day.
    n counts the trades with a win / loss verdict; the average uses the trades with a result."""
    groups: dict[str, list] = {}
    unknown = 0
    for day, won, value in items:
        lab = labels.get(day)
        if lab is None:
            unknown += 1
        else:
            groups.setdefault(lab, []).append((won, value))
    out = {}
    for lab, rs in groups.items():
        wins, vals = [w for w, _ in rs if w is not None], [v for _, v in rs if v is not None]
        out[lab] = {"n": len(wins), "win_pct": _r(sum(wins) / len(wins) * 100, 1) if wins else None, "avg": _r(sum(vals) / len(vals)) if vals else None,
                    "status": "az" if len(wins) < MIN_REGIME_N else "yeterli"}
    return out, unknown


# ── rows ──────────────────────────────────────────────────

def _spy(start: str | None, end: str | None, spy: prices.Series) -> float | None:
    a, b = (spy.at(start), spy.at(end)) if start and end else (None, None)
    return (b / a - 1) * 100 if a and b else None


def _row(id_: str, name: str, record: str, unit: str, missing: list[str], **v) -> dict:
    """One line of the table; every field is present, what cannot be computed is None and named in `missing`."""
    total, spy = v.get("total_pct"), v.get("spy_pct")
    return {"id": id_, "name": name, "record": record, "unit": unit, "start": v.get("start"), "as_of": v.get("as_of"), "n": v.get("n", 0), "win_pct": _r(v.get("win_pct"), 1),
            "avg_return": _r(v.get("avg_return")), "total_pct": _r(total), "spy_pct": _r(spy), "diff_pct": _r(total - spy) if total is not None and spy is not None else None,
            "max_drawdown_pct": _r(v.get("max_drawdown_pct")), "by_regime": v.get("by_regime"), "missing": missing} | v.get("extra", {})


def _regimes(items: list[tuple], labels: dict, missing: list[str]) -> dict:
    groups, unknown = by_regime(items, labels)
    if unknown:
        missing.append(_tr("{0} işlemin giriş gününde rejim kaydı yok", unknown))
    return groups


def _trips(trips: list[dict], labels: dict, missing: list[str]) -> dict:
    """Closed positions (opened → fully sold) as n, win rate, average and regime split."""
    pct = [t["pct"] for t in trips if t["pct"] is not None]
    if not trips:
        missing.append(_tr("kapanmış pozisyon yok"))
    elif len(pct) < len(trips):
        missing.append(_tr("{0} kapanan pozisyonun yüzde getirisi yok (maliyeti sıfır)", len(trips) - len(pct)))
    return {"n": len(trips), "win_pct": sum(t["realized"] > 0 for t in trips) / len(trips) * 100 if trips else None, "avg_return": sum(pct) / len(pct) if pct else None,
            "by_regime": _regimes([(t["open"], t["realized"] > 0, t["pct"]) for t in trips], labels, missing)}


def main_row(labels: dict, spy: prices.Series) -> dict:
    led, missing = portfolio.build(), []
    name = _tr("Ana portföy")
    if not led.days:
        return _row("main", name, "live", "%", [_tr("portföyde işlem yok")])
    a, b = led.total[0]["day"], led.total[-1]["day"]
    s = _spy(a, b, spy)
    if s is None:
        missing.append(_tr("SPY fiyatı yok"))
    return _row("main", name, "live", "%", missing, start=a, as_of=b, total_pct=(led.total[-1]["idx"] - 1) * 100, spy_pct=s,
                max_drawdown_pct=max_drawdown([r["idx"] for r in led.total]), **_trips(portfolio.closed_positions(led), labels, missing))


def postmortems(trades: list[dict]) -> dict:
    """The latest verdict of every trade that has one, and the sales nobody has looked back at."""
    last = [max(t["postmortems"], key=lambda m: m["ts"])["verdict"] for t in trades if t["postmortems"]]
    return {"verdicts": {k: last.count(k) for k in portfolios.VERDICTS},
            "sells_without_postmortem": [{"id": t["id"], "day": portfolio.ny_day(t["ts"]), "symbol": t["symbol"], "realized_pct": _r(t["realized_pct"])}
                                         for t in trades if t["type"] == "sell" and not t["postmortems"]]}


def virtual_row(p: dict, labels: dict) -> dict:
    r, missing = portfolios.report(p["code"]), []
    pts, b = r["chart"]["portfolio"], r["benchmark"]
    post = postmortems(r["trades"])
    if not pts:
        missing.append(_tr("portföyde işlem yok"))
    elif not b:
        missing.append(_tr("SPY fiyatı yok"))
    if post["sells_without_postmortem"]:
        missing.append(_tr("{0} satışın otopsisi yok", len(post["sells_without_postmortem"])))
    return _row(f"portfolio:{r['code']}", r["name"], "live", "%", missing, start=pts[0]["time"] if pts else None, as_of=r["as_of"], total_pct=r["pct"], spy_pct=b["pct"] if b else None,
                max_drawdown_pct=max_drawdown([1 + x["value"] / 100 for x in pts]), extra={"virtual": True, "postmortems": post}, **_trips(r["closed"], labels, missing))


def lab_rows(labels: dict, spy: prices.Series) -> tuple[list[dict], list[dict], list[str]]:
    res, live = strateji.results(), strateji.paper_record()
    tests = {s["code"]: s for s in (res or {}).get("strategies", [])}
    today, rows, pairs, missing = (prices.last_update() or {}).get("day"), [], [], []
    for st in strateji.STRATEGIES:
        name, rec, miss = _tr(st.name), live[st.code]["all"], []
        trades = db.query("SELECT entry_day, ret FROM paper_trades WHERE strategy = ? AND status = 'closed'", (st.code,))
        start = db.query_one("SELECT MIN(sig_day) d FROM paper_trades WHERE strategy = ?", (st.code,))["d"]
        if not rec["n"]:
            miss.append(_tr("kapanmış kâğıt işlem yok"))
        miss.append(_tr("toplam getiri ve düşüş yok: her sinyal ayrı kâğıt işlemdir, ortak kasası tutulmuyor"))
        rows.append(_row(f"lab:{st.code}:live", name, "live", "%", miss, start=start, as_of=today if start else None, n=rec["n"], win_pct=rec.get("win"), avg_return=rec.get("avg"),   # `ret` is stored in percent
                         spy_pct=_spy(start, today, spy), by_regime=_regimes([(t["entry_day"], t["ret"] > 0, t["ret"]) for t in trades], labels, miss), extra={"open": live[st.code]["open"]}))
        t = (tests.get(st.code) or {}).get("test") or {}
        if not t.get("n"):
            missing.append(_tr("{0}: laboratuvar test kaydı yok (borsa-radar lab run)", name))
        else:
            row = tests[st.code]
            book, bench = row.get("test_book") or {}, row.get("test_spy") or {}
            end = lambda x: (x["curve"][-1][1] - 1) * 100 if x.get("curve") else None  # noqa: E731
            rows.append(_row(f"lab:{st.code}:test", name, "test", "%", [_tr("rejim ayrımı yok: testin tek tek işlemleri saklanmıyor")],
                             start=(date.fromisoformat(res["train_end"]) + timedelta(days=1)).isoformat(), as_of=res["data_through"], n=t["n"], win_pct=t["win"], avg_return=t["avg"],
                             total_pct=end(book), spy_pct=end(bench), max_drawdown_pct=-book["max_dd"] if book.get("max_dd") is not None else None,
                             extra={"note": _tr("n, kazanan ve ortalama bütün sinyallerden; toplam ve düşüş en çok {0} pozisyonlu kasadan", strateji.BOOK_SLOTS)}))
        pairs.append({"id": f"lab:{st.code}", "name": name} | health(rec["n"], rec.get("win"), t.get("n") or 0, t.get("win")))
    return rows, pairs, missing


def _setup_rows(source: str) -> list[dict]:
    return [dict(r) for r in db.query("SELECT kind, day, status, trig_day, t1_day, r_mult FROM setups WHERE source = ? AND quality >= ?", (source, MIN_QUALITY))]


def _setup_item(r: dict) -> tuple:
    """Same verdict as setups.track_record: target 1 reached = won, stopped before it = lost, otherwise undecided."""
    won = True if r["status"] in ("t1", "t2") or r["t1_day"] else False if r["status"] == "stop" else None
    return r["trig_day"], won, r["r_mult"]


def setup_rows(labels: dict, spy: prices.Series) -> tuple[list[dict], list[dict], list[str]]:
    today = (prices.last_update() or {}).get("day")
    rec, raw, rows, pairs, missing = {}, {}, [], [], []
    for source in ("live", "backtest"):
        tr = setups.track_record(source, MIN_QUALITY)
        rec[source] = {"all": tr["all"]} | {k["kind"]: k for k in tr["by_kind"]}
        raw[source] = _setup_rows(source)
        if not raw[source]:
            missing.append(_tr("{0} setup kaydı yok", _tr("canlı") if source == "live" else _tr("geriye dönük test")))
    for kind in ["all"] + [k for k in setups.KINDS if any(k in rec[s] for s in rec)]:
        name = _tr("Bütün setup'lar") if kind == "all" else _tr(setups.KINDS[kind][0])
        for source in ("live", "backtest"):
            s, rs = rec[source].get(kind), [r for r in raw[source] if kind in ("all", r["kind"])]
            if not s or not rs:
                continue
            miss = [_tr("toplam getiri ve düşüş yok: setup sonuçları R ile ölçülür, ortak kasası yok")]
            if not s["decided"]:
                miss.append(_tr("sonuçlanmış setup yok"))
            running = sum(_setup_item(r)[1] is True and r["r_mult"] is None for r in rs)
            if running:
                miss.append(_tr("hedef 1'i görmüş {0} setup hâlâ açık: kazanan sayılır ama ortalama R'de yok, yani ortalama olduğundan düşük görünür", running))
            start, end = min(r["day"] for r in rs), today if source == "live" else max(r["day"] for r in rs)
            rows.append(_row(f"setup:{kind}:{source}", name, source, "R", miss, start=start, as_of=end, n=s["decided"], win_pct=s["hit"], avg_return=s["avg_r"], spy_pct=_spy(start, end, spy),
                             by_regime=_regimes([x for x in map(_setup_item, rs) if x[1] is not None or x[2] is not None], labels, miss), extra={"closed": sum(r["r_mult"] is not None for r in rs), "open": s["open"]}))
        a, b = (rec[s].get(kind) or {} for s in ("live", "backtest"))
        pairs.append({"id": f"setup:{kind}", "name": name} | health(a.get("decided", 0), a.get("hit"), b.get("decided", 0), b.get("hit")))
    return rows, pairs, missing


# ── report, signals, context ──────────────────────────────

def compute() -> dict:
    labels = {r["day"]: r["label"] for r in db.query("SELECT day, label FROM regime_history WHERE label IS NOT NULL")}
    spy = prices.series(config.CALENDAR_SYMBOL)
    missing: list[str] = []

    def part(what: str, fn, *a):
        try:
            return fn(*a)
        except Exception:  # noqa: BLE001 - one broken record must not hide the others
            log.exception("scoreboard %s failed", what)
            missing.append(_tr("{0}: hesaplanamadı", what))
            return None

    pf = [part(_tr("Ana portföy"), main_row, labels, spy)] + [part(p["code"], virtual_row, p, labels) for p in portfolios.list_() if p["kind"] == "virtual"]
    lab, lab_pairs, m1 = part(_tr("Strateji laboratuvarı"), lab_rows, labels, spy) or ([], [], [])
    stp, stp_pairs, m2 = part(_tr("Setup'lar"), setup_rows, labels, spy) or ([], [], [])
    if not labels:
        missing.append(_tr("rejim hesaplanmadı"))
    return {"as_of": (prices.last_update() or {}).get("day"), "computed_at": utcnow_iso(), "source": _tr(SOURCE), "groups": {"portfolios": [x for x in pf if x], "lab": lab, "setups": stp},
            "health": lab_pairs + stp_pairs, "missing": missing + m1 + m2,
            "notes": [_tr("Gruplar farklı ölçülür (% ve R); aralarında sıralama yapılmaz."),
                      _tr("Portföylerde n kapanan pozisyon, toplam nakit akışından arındırılmış getiridir. SPY temettüsüz fiyattır."),
                      _tr("Setup'larda n, hedef 1'e ya da stop'a ulaşanlardır; süresi dolarak kapananlar kazanma oranına girmez."),
                      _tr("Sağlık: canlı kazanma oranının Wilson %90 üst sınırı test oranının altındaysa testin altında. Aynı günlerin sinyalleri birbirine benzer, yani gerçek belirsizlik hesaplanandan büyüktür."),
                      _tr("Durum tarifidir; emir ya da öneri değildir.")]}


def found(r: dict) -> tuple[list[dict], set]:
    """A pair with too few trades or without a test is not evaluated, so its open signal is left alone."""
    out = [{"symbol": None, "key": h["id"], "severity": 2, "value": h["live_win_pct"], "threshold": h["test_win_pct"], "crossed": "wilson90_upper<test",
            "headline": _tr("{0}: canlı kazanma oranı %{1} (n={2}), testteki %{3} oranının altında.", h["name"], tr_n(h["live_win_pct"], 1), h["live_n"], tr_n(h["test_win_pct"], 1)),
            "payload": {"live_wilson90_upper_pct": h["live_wilson90_upper_pct"], "test_n": h["test_n"]}} for h in r["health"] if h["status"] == "testin_altinda"]
    return out, {("", h["id"]) for h in r["health"] if h["status"] in ("testin_altinda", "uyumlu")}


def run() -> dict:
    with db.shared():
        r = compute()
    db.set_cursor(CURSOR, json.dumps(r, ensure_ascii=False))
    signals.sync(KIND, *found(r), as_of=r["as_of"])
    return r


def context_block() -> dict:
    """The stored result in short: no regime split, no rows per setup type."""
    nxt = signals.next_run((1, 2, 3, 4, 5), 2, 25)
    r = db.loads(db.get_cursor(CURSOR))
    if not r:
        return signals.empty_block(_tr(SOURCE), "skor --json", nxt)
    keep = ("id", "name", "record", "unit", "start", "n", "win_pct", "avg_return", "total_pct", "spy_pct", "diff_pct", "max_drawdown_pct")
    rows = {g: [{k: x[k] for k in keep} for x in xs if g != "setups" or x["id"].startswith("setup:all:")] for g, xs in r["groups"].items()}
    n = {s: sum(h["status"] == s for h in r["health"]) for s in HEALTH_TR}
    todo = {x["name"]: len(x["postmortems"]["sells_without_postmortem"]) for x in r["groups"]["portfolios"] if x.get("postmortems")}
    return signals.block(kinds=KIND, as_of=r["as_of"], source=_tr(SOURCE), severity=0,
                         headline=_tr("Canlı kayıt ile test: {0} testin altında, {1} uyumlu, {2} için veri yetersiz.", n["testin_altinda"], n["uyumlu"], n["yetersiz"]),
                         metrics={"rows": rows, "health": [{k: h[k] for k in ("id", "name", "status", "live_n", "live_win_pct", "test_win_pct")} for h in r["health"]]},
                         next_check=nxt, missing=r["missing"] + [_tr("{0}: {1} satışın otopsisi yok", k, v) for k, v in todo.items() if v], how_to_read="borsa-radar skor --json")
