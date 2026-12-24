"""Portfolio health: parts, missing data, the 10-point signal, empty portfolio, page."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, health, portfolio, prices, signals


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


def test_score_edges():
    assert health.score(10, 30, 20, 1.0, 0, 0)["score"] == 100
    assert health.score(40, 80, 70, 2.3, 60, 100)["score"] == 0
    assert health.beta_risk(0.8) == health.beta_risk(1.3) == 0 and health.beta_risk(0.3) == pytest.approx(50) and health.beta_risk(None) is None


def test_missing_parts_are_named_and_too_few_give_no_score():
    s = health.score(10, 30, None, 1.0, None, 0)
    assert s["score"] == 100 and len(s["missing"]) == 2
    assert health.score(10, 30, None, None, None, 0)["score"] is None


def _r(day, *parts):
    s = health.score(*parts)
    return {"as_of": day, "score": s["score"], "parts": s["parts"]}


def _store(r):
    db.execute("INSERT INTO health_history VALUES (?,?,'t',?)", (r["as_of"], r["score"], json.dumps(r)))


GOOD = (10, 30, 20, 1.0, 0, 0)


def test_signal_at_ten_points_against_the_best_of_five_days():
    _store(_r("2026-12-01", *GOOD))
    f, checked = health.found(_r("2026-12-02", 10, 30, 20, 1.0, 30, 0))     # damage 50 x 0.2 = 10 points
    assert [(x["key"], x["severity"], x["payload"]["part"]) for x in f] == [("drop", 2, "damage")]
    assert health.found(_r("2026-12-02", 10, 30, 20, 1.0, 25, 0))[0] == []
    for d in range(2, 7):
        _store(_r(f"2026-12-0{d}", 10, 30, 20, 1.0, 30, 0))
    assert health.found(_r("2026-12-07", 10, 30, 20, 1.0, 30, 0)) == ([], {("", "drop")})      # five days later it is the new normal


def test_a_part_that_drops_out_is_not_a_change_of_health():
    _store(_r("2026-12-01", *GOOD))
    assert health.found(_r("2026-12-02", 40, 80, 20, 1.0, None, 100)) == ([], set())


def test_empty_portfolio(capsys):
    signals.emit("health", None, "drop", 2, "x")
    assert health.run() is None and signals.list_(kind="health") == [] and cli.main(["health"]) == 0
    assert health.context_block()["signal"] is None and "not been computed" in _client().get("/portfolio/saglik").text


def test_whole_way(capsys):
    days = _days(300)
    for s, k in (("SPY", 1.0005), ("AAA", 1.001), ("QQQ", 1.0006), ("SMH", 1.0007), ("^GSPC", 1.0005)):
        _put(s, days, [100 * k ** i * (1 + (i % 3) / 100) for i in range(300)])
    portfolio.add_cash(kind="deposit", amount=1000, sub="P1", ts=days[-50] + "T15:00:00+00:00")
    portfolio.add_trade(side="buy", symbol="AAA", qty=5, price=100, sub="P1", ts=days[-50] + "T16:00:00+00:00")
    assert cli.main(["health", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["without_thesis"] == ["AAA"] and r["parts"]["thesis"]["value"] == 100 and r["parts"]["damage"]["value"] is None and r["missing"] and len(r["history"]) == 1
    assert 0 <= r["score"] <= 100 and health.context_block()["metrics"]["score"] == r["score"]
    t = _client().get("/portfolio/saglik").text
    assert "Portfolio health" in t and "\x02" not in t
