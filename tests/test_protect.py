"""Protection: scores, beta, hedge arithmetic, missing data, signals, CLI and page."""

import json
import random
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, portfolio, prices, protect, signals
from borsa_radar.util import iso, utcnow


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    monkeypatch.setattr(protect, "index_chain", lambda ix: protect.sd.Fetched(None, None, "x"))
    portfolio.invalidate()
    yield
    portfolio.invalidate()


def test_scores_rescale_when_a_part_is_missing():
    full = protect.fragility(80, 70, 3, 0.7, 50)
    assert full["score"] == 100 and full["missing"] == []
    part = protect.fragility(80, 70, 3, None, None)
    assert part["score"] == 100 and len(part["missing"]) == 2
    assert protect.fragility(80, None, None, None, 0)["score"] is None                     # too little to judge
    m = protect.market_risk({"overall": 40, "day": "2026-12-01", "comps": {"vol": {"levels": {"vix": 26}}, "credit": {"score": 50}}}, None)
    assert m["score"] == round(0.5 * 60 + 0.25 * 50 + 0.25 * 50, 1)
    assert protect.market_risk(None, None)["score"] is None


def test_theme_is_a_star_not_a_chain():
    corr = {"symbols": ["A", "B", "C"], "matrix": [[1, 0.8, 0.1], [0.8, 1, 0.8], [0.1, 0.8, 1]]}
    assert protect.theme_group(corr, {"A": 50, "B": 10, "C": 20}, 0.55) == (80, "A, C, B")
    corr["matrix"] = [[1, 0.8, 0.1], [0.8, 1, 0.1], [0.1, 0.1, 1]]
    assert protect.theme_group(corr, {"A": 50, "B": 10, "C": 20}, 0.55) == (60, "A, B")
    assert protect.theme_group(None, {}, 0.55) == (None, None)


def test_expiry_near_45_days():
    t = date(2026, 12, 1)
    assert protect.pick_expiry(["2026-12-04", "2026-12-31", "2027-01-15", "2027-03-19"], t) == "2027-01-15"
    assert protect.pick_expiry(["2026-12-04", "2027-06-18"], t) is None


CHAIN = {"spot": 500.0, "expiry": "2027-01-15",
         "puts": [{"strike": k, "bid": p - 0.1, "ask": p + 0.1, "last": 99} for k, p in ((450, 3.0), (475, 6.0), (500, 12.0))],
         "calls": [{"strike": k, "bid": p - 0.1, "ask": p + 0.1, "last": 99} for k, p in ((505, 11.0), (525, 5.0))]}


def test_hedge_arithmetic():
    h = protect.hedge("QQQ", CHAIN, 200_000, 100_000, 90_000)
    assert (h["strike"], h["put_price"], h["price_basis"], h["one_contract_covers_pct"]) == (475, 6.0, "mid", 25)
    o = {x["cover_pct"]: x for x in h["options"]}
    assert (o[50]["contracts"], o[50]["cost_usd"], o[50]["cost_pct"]) == (2, 1200, 1.2)
    ten = next(x for x in o[50]["at_expiry"] if x["index_pct"] == -10)
    assert ten == {"index_pct": -10, "unhedged_usd": -20000, "hedged_usd": -20000 + 25 * 200 - 1200}
    assert o[50]["collar"] == {"call_strike": 525, "call_price": 5.0, "net_cost_usd": 200, "net_cost_pct": 0.2, "upside_capped_above_pct": 5.0}
    assert o[50]["reduce_instead"]["usd"] == 45_000


def test_small_portfolio_gets_no_fake_zero_cost():
    o = protect.hedge("QQQ", CHAIN, 20_000, 10_000, 9_000)["options"][0]
    assert o["feasible"] is False and o["cost_usd"] is None and o["contracts_exact"] == 0.1 and o["note"]
    assert protect.hedge("QQQ", CHAIN, -5, 10_000, 9_000) is None
    assert protect.quote({"bid": 0, "ask": 0, "last": 2.5}) == (2.5, "last") and protect.quote({"bid": 0, "ask": 0, "last": None}) == (None, None)


def _seed(n=160, short=()):
    """AAA moves twice as much as QQQ every day."""
    rnd, day, days = random.Random(1), date.today(), []
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    days.reverse()
    px = {s: 100.0 for s in ("QQQ", "SPY", "^GSPC", "AAA", "NEW")}
    rows = []
    for i, d in enumerate(days):
        r = rnd.gauss(0, 0.01)
        for s in px:
            px[s] *= 1 + (2 * r if s == "AAA" else r)
            if s != "NEW" or i >= n - 20:
                rows.append((s, d, px[s], px[s], px[s], px[s], px[s], 1000, "t", "t"))
    with db.tx() as c:
        c.executemany("INSERT INTO prices_daily(symbol, day, open, high, low, close, adj_close, volume, source, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    return days


def test_beta_and_loss_estimates_name_what_they_leave_out():
    days = _seed()
    x = protect.exposures({"AAA": 0.5, "NEW": 0.3}, days[-121:])
    assert round(x["beta"]["QQQ"], 3) == 1.0 and x["by_symbol"] == {"AAA": 2.0, "NEW": None}
    assert x["short_history"] == ["NEW"] and x["coverage_pct"] == 62.5


@pytest.fixture
def book():
    days = _seed()
    portfolio.add_cash(kind="deposit", amount=10_000, sub="P1", ts=days[-100] + "T15:00:00+00:00")
    for s in ("AAA", "NEW"):
        px = db.query_one("SELECT close FROM prices_daily WHERE symbol = ? ORDER BY day LIMIT 1", (s,))["close"]
        portfolio.add_trade(side="buy", symbol=s, qty=3000 / px, price=px, sub="P1", ts=days[-15] + "T15:00:00+00:00")
    db.execute("INSERT INTO macro_calendar(key, name, release_at, importance) VALUES ('earnings:AAA', 'AAA bilanço', ?, 4)", (iso(utcnow() + timedelta(days=3)),))
    db.execute("INSERT INTO macro_calendar(key, name, release_at, importance) VALUES ('earnings:ZZZ', 'ZZZ bilanço', ?, 4)", (iso(utcnow() + timedelta(days=3)),))
    portfolio.invalidate()


def test_run_stores_signals_and_reports_missing(book, capsys):
    assert cli.main(["protect", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["beta_coverage_pct"] < 100 and any("NEW" in m for m in r["missing"]) and r["hedges"] == {}
    assert any("QQQ" in m for m in r["missing"])
    assert [e["symbol"] for e in r["events_14d"]] == ["AAA"] and r["earnings_7d"]["weight_pct"] > 15
    five = next(x for x in r["loss_if_qqq"] if x["qqq_pct"] == -5)
    assert five["usd"] < 0
    assert {s["key"] for s in signals.list_(kind="protect")} >= {"earnings_week"}
    b = protect.context_block()
    assert b["as_of"] == r["as_of"] and b["signal"] in ("yellow", "red") and b["next_check"]


def test_thresholds():
    def r(f, m, e):
        return {"fragility": {"score": f}, "market_risk": {"score": m}, "earnings_7d": {"weight_pct": e, "symbols": ["A"]}}
    got = {x["key"]: x["severity"] for x in protect.found(r(70, 60, 15.1))[0]}
    assert got == {"fragility": 2, "market_risk": 3, "earnings_week": 2}
    f, checked = protect.found(r(None, 59.9, 15))
    assert f == [] and ("", "fragility") not in checked


def test_page_and_empty_state(book):
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    assert protect.context_block()["signal"] is None
    c = TestClient(app)
    assert "Henüz koruma hesabı yok" in c.get("/portfolio/koruma").text
    protect.run()
    c.cookies.set("lang", "en")
    t = c.get("/portfolio/koruma").text
    assert "Fragility" in t and "\x02" not in t
