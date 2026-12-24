"""LEAP filter: delta, every criterion, missing quotes, IV percentile, stored list."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, options, portfolio, prices
from borsa_radar.collectors import f13
from borsa_radar.stockdata import Fetched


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


EXP = (date.today() + timedelta(days=500)).isoformat()
OK = {"contract": "ok", "strike": 95, "bid": 19.5, "ask": 20.5, "last": 20, "oi": 100, "iv": 0.4}


def _chain(*calls):
    return {"spot": 100.0, "expiries": [{"expiry": EXP, "calls": list(calls)}]}


def test_delta():
    assert options.bs_delta(100, 100, 1, 0.2) == pytest.approx(0.6179, abs=1e-4) and options.bs_delta(100, 1, 1, 0.2) > 0.999
    assert options.bs_delta(100, 100, 1, 0) is None and options.bs_delta(100, 100, 0, 0.2) is None


@pytest.mark.parametrize("change,why", [({"bid": 0}, "no_quote"), ({"ask": None}, "no_quote"), ({"iv": None}, "no_quote"), ({"strike": 250}, "delta"), ({"strike": 20}, "delta"), ({"oi": 49}, "open_interest"), ({"ask": 21.7}, "spread")])
def test_each_criterion(change, why):
    r = options.leap_filter(_chain(OK, OK | change), None)
    assert [x["contract"] for x in r["rows"]] == ["ok"] and r["dropped"][why] == 1 and sum(r["dropped"].values()) == 1


def test_iv_percentile_filter():
    assert options.leap_filter(_chain(OK), 70)["rows"] and not options.leap_filter(_chain(OK), 70.1)["rows"]
    for i in range(20):
        db.execute("INSERT INTO iv_history VALUES ('AAA', ?, ?)", (f"2026-11-{i + 1:02d}", 0.3 + i / 100))
    assert options.iv_percentile("AAA") == {"value": 100.0, "days": 20} and options.iv_percentile("BBB")["value"] is None


def test_row_numbers():
    x = options.leap_filter(_chain(OK), None)["rows"][0]
    assert (x["cost_usd"], x["breakeven"], x["breakeven_pct"], x["spread_pct"], x["time_value_pct"]) == (2050, 115.5, 15.5, 5.0, 15.5)


def test_missing_is_said(monkeypatch):
    monkeypatch.setattr(options, "leap_chain", lambda s: Fetched(None, None, "x"))
    assert any("alınamadı" in m for m in options.leaps("AAA")["missing"])
    monkeypatch.setattr(options, "leap_chain", lambda s: Fetched({"spot": 5, "expiries": []}, "2026-12-01T00:00:00+00:00", "x"))
    assert any("12 aydan" in m for m in options.leaps("AAA")["missing"])
    monkeypatch.setattr(options, "leap_chain", lambda s: Fetched(_chain(OK), "2026-12-01T00:00:00+00:00", "x"))
    r = options.leaps("AAA")
    assert r["rows"] and any("IV yüzdeliği" in m for m in r["missing"])


def test_nightly_list_cli_and_page(monkeypatch, capsys):
    monkeypatch.setattr(options, "leap_chain", lambda s: Fetched(_chain(OK), "2026-12-01T00:00:00+00:00", "x") if s == "AAA" else 1 / 0)
    monkeypatch.setattr(f13, "held", lambda: ["AAA", "BAD"])
    assert options.leaps_block()["signal"] is None and "not been computed" in _client().get("/setups/leap").text
    assert cli.main(["leap", "--json"]) == 0 and len(json.loads(capsys.readouterr().out)) == 1
    assert cli.main(["leap", "AAA", "--delta-min", "0.7"]) == 0 and options.leaps_block()["metrics"][0]["n"] == 1
    t = _client().get("/setups/leap").text
    assert "Educational" in t and "\x02" not in t
    monkeypatch.setattr(f13, "held", lambda: [])                            # sold: gone from the list
    options.leaps_run()
    assert options.leaps_stored() == []
