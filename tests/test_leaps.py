"""LEAP filter: delta, every criterion, missing quotes, IV percentile, stored list."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, i18n, options, portfolio, prices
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


market_closed = options.market_closed


@pytest.fixture(autouse=True)
def market_is_open(monkeypatch):
    monkeypatch.setattr(options, "market_closed", lambda: None)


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
    monkeypatch.setattr(options, "leap_chain", lambda s, ttl_hours=1: Fetched(None, None, "x"))
    assert any("alınamadı" in m for m in options.leaps("AAA")["missing"])
    monkeypatch.setattr(options, "leap_chain", lambda s, ttl_hours=1: Fetched({"spot": 5, "expiries": []}, "2026-12-01T00:00:00+00:00", "x"))
    assert any("12 aydan" in m for m in options.leaps("AAA")["missing"])
    monkeypatch.setattr(options, "leap_chain", lambda s, ttl_hours=1: Fetched(_chain(OK), "2026-12-01T00:00:00+00:00", "x"))
    r = options.leaps("AAA")
    assert r["rows"] and any("IV yüzdeliği" in m for m in r["missing"])


def test_nightly_list_cli_and_page(monkeypatch, capsys):
    monkeypatch.setattr(options, "leap_chain", lambda s, ttl_hours=1: Fetched(_chain(OK), "2026-12-01T00:00:00+00:00", "x") if s == "AAA" else 1 / 0)
    monkeypatch.setattr(f13, "held", lambda: ["AAA", "BAD"])
    assert options.leaps_block()["signal"] is None and "not been computed" in _client().get("/setups/leap").text
    assert cli.main(["leap", "--json"]) == 0 and [bool(r["rows"]) for r in json.loads(capsys.readouterr().out)] == [True, False]
    assert any("BAD: opsiyon zinciri alınamadı" in m for m in options.leaps_block()["missing"])
    assert cli.main(["leap", "AAA", "--delta-min", "0.7"]) == 0 and options.leaps_block()["metrics"][0]["n"] == 1
    t = _client().get("/setups/leap").text
    assert "Educational" in t and "\x02" not in t
    monkeypatch.setattr(f13, "held", lambda: [])                            # sold: gone from the list
    options.leaps_run()
    assert options.leaps_stored() == []


NOQ = {"bid": 0, "ask": 0}


def _serve(monkeypatch, chain, at="2026-12-01T16:00:00+00:00", stale=False):
    monkeypatch.setattr(options, "leap_chain", lambda s, ttl_hours=1: Fetched(chain, at, "x", stale=stale))
    monkeypatch.setattr(f13, "held", lambda: ["AAA"])


def test_without_quotes_the_reason_is_written_everywhere(monkeypatch, capsys):
    _serve(monkeypatch, _chain(*[OK | NOQ] * 9, OK))                       # one stray quote is not a market
    with i18n.language(i18n.DEFER):                                        # as the scheduled job does
        options.leaps_run()
    r = options.leaps_stored()[0]
    assert r["rows"] == [] and r["as_of"] is None and "alış-satış fiyatı" in i18n.render(r["last_try"]["reason"], "tr")
    assert any("yeni liste alınamadı" in m for m in options.leaps_block()["missing"])
    t = _client().get("/setups/leap").text
    assert "only 10% of the contracts" in t and "No quotes arrived" in t and "no list" in t and "No contract passes" not in t and "\x02" not in t
    assert cli.main(["leap"]) == 0 and "yeni liste alınamadı" in capsys.readouterr().out


@pytest.mark.parametrize("how", ["closed", "no_quotes", "stale", "no_answer"])
def test_last_list_survives_a_run_without_quotes(monkeypatch, how):
    _serve(monkeypatch, _chain(OK))
    options.leaps_run()
    before = options.leaps_stored()[0]
    if how == "closed":
        monkeypatch.setattr(options, "leap_chain", lambda s, ttl_hours=1: pytest.fail("no request while the market is closed"))
        monkeypatch.setattr(options, "market_closed", lambda: "ABD piyasası bugün tatil")
    else:
        _serve(monkeypatch, {"no_quotes": _chain(OK | NOQ), "stale": _chain(OK | {"strike": 96}), "no_answer": None}[how], at="2026-12-02T09:00:00+00:00", stale=how == "stale")
    options.leaps_run()
    r = options.leaps_stored()[0]
    assert r["last_try"]["reason"] and {k: v for k, v in r.items() if k != "last_try"} == {k: v for k, v in before.items() if k != "last_try"}
    b = options.leaps_block()
    assert b["as_of"] == b["metrics"][0]["as_of"] == "2026-12-01T16:00:00+00:00" and any("Son dolu liste" in m for m in b["missing"])
    t = _client().get("/setups/leap").text
    assert "list of 01.12.2026 17:00" in t and "Showing the last list" in t
    monkeypatch.setattr(options, "market_closed", lambda: None)
    _serve(monkeypatch, _chain(OK | {"oi": 1}), at="2026-12-03T16:00:00+00:00")       # quotes are back and nothing passes: that is a result
    options.leaps_run()
    r = options.leaps_stored()[0]
    assert r["rows"] == [] and r["usable"] and r["last_try"] is None and "No contract passes" in _client().get("/setups/leap").text


def test_copy_cached_before_the_open_is_fetched_again(monkeypatch):
    calls = []

    def chain(s, ttl_hours=1):
        calls.append(ttl_hours)
        return Fetched(_chain(OK) if ttl_hours == 0 else _chain(OK | NOQ), "2026-12-01T12:00:00+00:00", "x")
    monkeypatch.setattr(options, "leap_chain", chain)
    assert options.leaps("AAA")["rows"] and calls == [1, 0]


def test_market_closed(monkeypatch):
    import pandas as pd
    import yfinance
    today = options.datetime.now(options.config.NY_TZ)

    def ticker(day):
        return lambda s: type("T", (), {"history": lambda self, period: pd.DataFrame({"Close": [1]}, index=[day])})()
    monkeypatch.setattr(options, "us_market_open", lambda: False)
    assert "kapalı" in market_closed()
    monkeypatch.setattr(options, "us_market_open", lambda: True)
    monkeypatch.setattr(yfinance, "Ticker", ticker(today))
    assert market_closed() is None
    monkeypatch.setattr(yfinance, "Ticker", ticker(today - timedelta(days=1)))
    assert "tatil" in market_closed()
    monkeypatch.setattr(yfinance, "Ticker", lambda s: 1 / 0)
    assert market_closed() is None


def test_job_runs_on_weekdays_at_17_berlin():
    from borsa_radar import pipeline
    job = next(j for j in pipeline.build_scheduler().get_jobs() if j.id == "leaps")
    f = {x.name: str(x) for x in job.trigger.fields}
    assert (f["day_of_week"], f["hour"], f["minute"]) == ("mon-fri", "17", "0") and "T17:00" in options.leaps_block()["next_check"]
