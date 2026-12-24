"""News digest: stories count once, the bearish signal, the label's track record on independent stock-days."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, news_digest as nd, portfolio, prices, signals
from borsa_radar.util import iso, utcnow


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    portfolio.invalidate()
    yield
    portfolio.invalidate()


def _days(n, end=None):
    day, out = end or date.today(), []
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return out[::-1]


def _put(sym, days, vals):
    with db.tx() as c:
        c.executemany("INSERT OR REPLACE INTO prices_daily(symbol, day, close, adj_close, source, updated_at) VALUES (?,?,?,?,'t','t')", [(sym, d, v, v) for d, v in zip(days, vals)])


def _client(lang="en"):
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    c = TestClient(app)
    c.cookies.set("lang", lang)
    return c


@pytest.fixture(autouse=True)
def holding(tmpdb, monkeypatch):
    monkeypatch.setattr(nd, "held", lambda: ["AAA", "BBB"])
    nd._cal.clear()


_n = iter(range(10**6))


def _event(sym, direction, imp=4, story=None, hours=1, chg=None, status="analyzed", at=None, type_="news"):
    k = str(next(_n))
    eid = db.insert_event(type=type_, source="t", title=f"T{k}", published_at=iso(at or utcnow() - timedelta(hours=hours)), dedupe_key=k, status=status, symbol=sym, importance=imp)
    if status == "analyzed":
        db.execute("INSERT INTO analyses(event_id, direction, importance, story, created_at) VALUES (?,?,?,?,'t')", (eid, direction, imp, story))
    if chg is not None:
        db.execute("INSERT INTO price_reactions(event_id, symbol, chg_1d, done) VALUES (?,?,?,1)", (eid, sym, chg))
    return eid


def test_articles_about_one_event_count_once():
    for _ in range(3):
        _event("AAA", -1, story="s1")
    _event("AAA", 1, imp=5)
    _event("BBB", 0, hours=30)
    _event("ZZZ", 1)
    _event("BBB", None, status="pending")
    r = nd.compute({"AAA": 10})
    assert r["counts"] == {"bullish": 1, "karisik": 0, "bearish": 1} and r["top"][0]["importance"] == 5 and r["top"][1]["articles"] == 3
    assert r["no_news"] == ["BBB"] and any("1 haber" in m for m in r["missing"])


def test_signal_needs_three_important_bearish_stories():
    for i in range(3):
        _event("AAA", -1, story=f"s{i}")
        _event("BBB", -1, story="same")
        _event("BBB", -1, imp=3, story=f"small{i}")
    nd.run()
    assert [(s["symbol"], s["severity"], s["value"]) for s in signals.list_(kind=nd.KIND)] == [("AAA", 3, 3)]
    db.execute("UPDATE events SET published_at = ?", (iso(utcnow() - timedelta(hours=25)),))
    nd.run()
    assert signals.list_(kind=nd.KIND) == []


def test_wilson():
    assert nd.wilson(0, 0) is None and nd.wilson(50, 100) == (40.4, 59.6) and nd.wilson(1, 1)[0] < 25


def test_one_stock_day_is_one_observation_and_the_base_rate_is_shown():
    t0 = utcnow().replace(hour=15) - timedelta(days=60)
    for _ in range(10):
        _event("AAA", 1, at=t0, chg=2.0)                                   # ten articles, one day
    _event("AAA", 1, at=t0 + timedelta(days=1), chg=-1.0)
    _event("AAA", -1, at=t0 + timedelta(days=2), chg=-1.0)
    _event("BBB", 1, at=t0 + timedelta(days=2), chg=1.0, type_="rating")   # its label is a rule, not the model's
    c = nd.calibration()
    b = c["labels"]["bullish"]
    assert (c["stock_days"], b["n"], b["hits"], b["hit_pct"], b["base_rate_pct"]) == (3, 2, 1, 50.0, 33.3) and b["verdict"] == "yetersiz" and len(c["missing"]) == 2


def test_verdict_compares_the_interval_with_the_base_rate():
    t0 = utcnow().replace(hour=15) - timedelta(days=200)
    for i in range(40):
        _event("AAA", 1, at=t0 + timedelta(days=i), chg=1.0)
        _event("BBB", -1, at=t0 + timedelta(days=i), chg=-1.0 if i % 2 else 1.0)
    lab = nd.calibration()["labels"]
    assert lab["bullish"]["base_rate_pct"] == 75 and lab["bullish"]["verdict"] == "ayirt_ediyor"          # 100% against 75%
    assert (lab["bearish"]["n"], lab["bearish"]["hit_pct"], lab["bearish"]["base_rate_pct"]) == (40, 50, 25) and lab["bearish"]["verdict"] == "ayirt_ediyor"


def test_empty_cli_context_page(capsys):
    assert nd.calibration_block()["metrics"]["bullish"]["hit_pct"] is None
    _event("AAA", -1, chg=-1.0)
    assert cli.main(["haber-ozet", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["calibration"]["labels"]["bearish"]["n"] == 1
    assert cli.main(["haber-ozet"]) == 0 and nd.context_block()["metrics"]["counts"]["bearish"] == 1
    t = _client().get("/akis/haber").text
    assert "Base rate" in t and "\x02" not in t
