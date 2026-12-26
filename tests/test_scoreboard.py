"""Scoreboard: health limits, Wilson bound, regime split, rows of every group, signals, context, CLI. All data is made up."""

import json

import pytest

from borsa_radar import cli, context, daily_brief, db, lab, news_digest, pipeline, portfolio, portfolios, prices, scoreboard as sb, signals, strateji

DAYS = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06"]


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    monkeypatch.setattr(strateji, "STRATEGIES", [strateji.Strategy("t", "Test", lab.Spec("t", "crsi", 15, "above_entry"), "", "", "")])
    portfolio.invalidate()
    yield
    portfolio.invalidate()


def _bars(sym, closes, days=DAYS):
    with db.tx() as c:
        c.executemany("INSERT INTO prices_daily(symbol, day, close, source, updated_at) VALUES (?,?,?,'t','t')", [(sym, d, x) for d, x in zip(days, closes)])


def _regime(**labels):
    for d, lab_ in labels.items():
        db.execute("INSERT INTO regime_history(day, label, comps, rules_ver, created_at) VALUES (?,?,'{}','t','t')", (d.replace("d", "2026-03-0"), lab_))


def _paper(wins, losses, day=DAYS[0]):
    for i in range(wins + losses):
        db.execute("INSERT INTO paper_trades(strategy, symbol, sig_day, status, entry_day, ret, created_at) VALUES ('t',?,?,'closed',?,?,'t')", (f"S{i}", day, day, 2.0 if i < wins else -1.0))


def _lab(win=80.0, n=100):
    db.set_cursor(strateji.RESULTS_KEY, json.dumps({"train_end": "2016-12-31", "data_through": "2026-02-27", "strategies": [
        {"code": "t", "train": {"n": 500, "win": 10.0, "avg": 9.9}, "test": {"n": n, "win": win, "avg": 1.5},
         "test_book": {"cagr": 3, "max_dd": 6.0, "curve": [[20170131, 1.01], [20260227, 1.32]]}, "test_spy": {"cagr": 9, "max_dd": 30, "curve": [[20170131, 1.0], [20260227, 2.5]]}}]}))


def _setup(sym, source, status, r=None, day=DAYS[0], trig=DAYS[1], kind="pullback", t1=None, quality=70):
    db.execute("""INSERT INTO setups(symbol, kind, day, source, rules_ver, entry_lo, entry_hi, stop, t1, t2, quality, valid_until, status, trig_day, t1_day, r_mult, created_at)
                  VALUES (?,?,?,?,'t',1,1,1,1,1,?,'2026-03-20',?,?,?,?,'t')""", (sym, kind, day, source, quality, status, trig, t1, r))


def _get(r, id_):
    return next(x for g in r["groups"].values() for x in g if x["id"] == id_)


def test_wilson_bound_against_a_known_example():
    # 10 of 20 at z = 1.6449: centre 0.5, half width 1.6449·√(0.0125 + 2.7057/1600) / (1 + 2.7057/20) = 0.17256
    lo, hi = news_digest.wilson(10, 20, sb.Z90, digits=3)
    assert (lo, hi) == (pytest.approx(32.744, abs=0.01), pytest.approx(67.256, abs=0.01))
    assert news_digest.wilson(8, 10) == (49.0, 94.3)              # the 95% default of the other callers is unchanged


def test_health_limits():
    assert sb.health(19, 0.0, 100, 80.0)["status"] == "yetersiz"
    assert sb.health(20, 0.0, 100, 80.0)["status"] == "testin_altinda"
    assert sb.health(20, 50.0, 100, 67.2)["status"] == "uyumlu" and sb.health(20, 50.0, 100, 67.3)["status"] == "testin_altinda"
    assert sb.health(20, 90.0, 100, 50.0)["status"] == "uyumlu"   # better than the test is no warning
    assert sb.health(0, None, 100, 80.0)["status"] == "yetersiz"
    assert sb.health(50, 50.0, 0, None)["status"] is None         # nothing to compare with


def test_max_drawdown():
    assert sb.max_drawdown([1.1, 1.2, 0.9, 1.0]) == pytest.approx(-25)
    assert sb.max_drawdown([0.9, 0.95]) == pytest.approx(-10)     # a loss from the first day on counts
    assert sb.max_drawdown([]) is None


def test_regime_split():
    labels = {"a": "Boğa", "b": "Ayı"}
    g, unknown = sb.by_regime([("a", True, 2.0)] * 9 + [("b", True, 1.0)] * 5 + [("b", False, -1.0)] * 5 + [("a", None, 4.0), ("x", True, 1.0)], labels)
    assert unknown == 1
    assert g["Boğa"] == {"n": 9, "win_pct": 100.0, "avg": 2.2, "status": "az"}        # undecided: in the average, not in n
    assert g["Ayı"] == {"n": 10, "win_pct": 50.0, "avg": 0.0, "status": "yeterli"}


def test_empty_database_says_what_is_missing():
    r = sb.run()
    assert _get(r, "main")["n"] == 0 and _get(r, "main")["total_pct"] is None and _get(r, "main")["missing"]
    live = _get(r, "lab:t:live")
    assert (live["n"], live["win_pct"], live["avg_return"], live["total_pct"], live["spy_pct"], live["start"]) == (0, None, None, None, None, None)
    assert r["groups"]["setups"] == [] and len(r["missing"]) == 4            # regime, lab test, live and backtest setups
    assert signals.list_(kind=sb.KIND) == []


def test_main_portfolio():
    _bars("SPY", [100, 101, 102, 103, 110])
    _bars("AAA", [100, 120, 90, 90, 90])
    _regime(d2="Boğa")
    portfolio.add_cash(kind="deposit", amount=1000, sub="P1", ts=DAYS[0] + "T15:00:00+00:00")
    portfolio.add_trade(side="buy", symbol="AAA", qty=10, price=100, sub="P1", ts=DAYS[0] + "T16:00:00+00:00")
    portfolio.add_trade(side="sell", symbol="AAA", qty=10, price=90, sub="P1", ts=DAYS[2] + "T16:00:00+00:00")
    portfolio.invalidate()
    x = _get(sb.compute(), "main")
    assert (x["start"], x["as_of"], x["n"], x["win_pct"], x["avg_return"], x["total_pct"], x["spy_pct"], x["diff_pct"], x["max_drawdown_pct"]) == (DAYS[0], DAYS[-1], 1, 0.0, -10.0, -10.0, 10.0, -20.0, -25.0)
    assert x["by_regime"] == {"Boğa": {"n": 1, "win_pct": 0.0, "avg": -10.0, "status": "az"}}      # the entry day, not the exit day


def test_virtual_portfolio_and_postmortems():
    _bars("SPY", [100, 101, 102, 103, 104])
    _bars("AAA", [10, 11, 12, 13, 14])
    portfolios.add("PAPER", "Deneme", "virtual", "USD")
    kw = {"symbol": "AAA", "fee": 0, "currency": "USD", "price_source": "t", "reason": "t"}
    portfolios.add_entry("PAPER", "deposit", ts=DAYS[0] + "T15:00:00+00:00", amount=100, currency="USD")
    portfolios.add_entry("PAPER", "buy", ts=DAYS[0] + "T16:00:00+00:00", qty=10, price=10, sources=["t"], horizon="t", invalidation="t", confidence="low", **kw)
    portfolios.add_entry("PAPER", "sell", id="s1", ts=DAYS[1] + "T16:00:00+00:00", qty=4, price=11, **kw)
    portfolios.add_entry("PAPER", "sell", id="s2", ts=DAYS[2] + "T16:00:00+00:00", qty=6, price=12, **kw)
    portfolios.add_entry("PAPER", "postmortem", ts=DAYS[3] + "T16:00:00+00:00", ref="s1", verdict="market", note="t")
    portfolios.add_entry("PAPER", "postmortem", ts=DAYS[4] + "T16:00:00+00:00", ref="s1", verdict="luck", note="t")
    x = _get(sb.run(), "portfolio:PAPER")
    assert (x["n"], x["win_pct"], x["avg_return"], x["total_pct"]) == (1, 100.0, 16.0, 16.0)          # two partial sales are one closed position
    assert x["postmortems"]["verdicts"] == {"decision": 0, "market": 0, "luck": 1}                    # the last word counts
    assert [s["id"] for s in x["postmortems"]["sells_without_postmortem"]] == ["s2"]
    assert any("1 satışın otopsisi yok" in m for m in sb.context_block()["missing"])


def test_lab_uses_the_test_window_and_percent():
    _bars("SPY", [100, 101, 102, 103, 104])
    _regime(d2="Boğa")
    _lab()
    _paper(15, 5)
    r = sb.compute()
    live, test, h = _get(r, "lab:t:live"), _get(r, "lab:t:test"), r["health"][0]
    assert (live["n"], live["win_pct"], live["avg_return"]) == (20, 75.0, 1.25)
    assert (test["win_pct"], test["start"], test["total_pct"], test["spy_pct"], test["max_drawdown_pct"]) == (80.0, "2017-01-01", 32.0, 150.0, -6.0)
    assert h["test_win_pct"] == 80.0 and h["status"] == "uyumlu"


def test_setups_match_the_track_record_and_stay_in_r():
    from borsa_radar import setups
    _bars("SPY", [100, 101, 102, 103, 104])
    _regime(d3="Boğa")
    _setup("A", "live", "t2", 1.5)
    _setup("B", "live", "stop", -1.0)
    _setup("C", "live", "t1", None, t1=DAYS[2])                    # target 1 seen, second half still open
    _setup("D", "live", "time", 0.2)
    _setup("E", "live", "stop", -1.0, quality=10)                  # never shown
    x, tr = _get(sb.compute(), "setup:all:live"), setups.track_record("live")["all"]
    assert (x["unit"], x["n"], x["closed"], x["win_pct"], x["avg_return"], x["total_pct"]) == ("R", tr["decided"], 3, 66.7, 0.23, None)
    assert x["by_regime"]["Boğa"]["n"] == tr["decided"] and x["by_regime"]["Boğa"]["avg"] == 0.23
    assert any("hedef 1" in m for m in x["missing"])


def test_signal_opens_stays_and_closes():
    _lab(80.0)
    _paper(5, 15)
    sb.run()
    s = signals.list_(kind=sb.KIND)
    assert [(x["key"], x["severity"], x["value"], x["threshold"]) for x in s] == [("lab:t", 2, 25.0, 80.0)]
    db.execute("DELETE FROM paper_trades WHERE ret > 0")           # 15 left: not enough to judge, so the signal is not closed either
    sb.run()
    assert len(signals.list_(kind=sb.KIND)) == 1
    db.execute("DELETE FROM paper_trades")
    _paper(18, 2)
    sb.run()
    assert signals.list_(kind=sb.KIND) == []


def test_one_broken_record_does_not_hide_the_rest(monkeypatch):
    monkeypatch.setattr(sb, "lab_rows", lambda *a: 1 / 0)
    r = sb.compute()
    assert r["groups"]["lab"] == [] and _get(r, "main") and any("hesaplanamadı" in m for m in r["missing"])


def test_context_brief_cli_and_schedule(capsys):
    assert sb.context_block()["signal"] is None                    # not computed yet
    _lab()
    _paper(5, 15)
    assert cli.main(["skor", "--json"]) == 0
    assert set(json.loads(capsys.readouterr().out)["groups"]) == {"portfolios", "lab", "setups"}
    assert cli.main(["skor"]) == 0 and "testin altında" in capsys.readouterr().out
    b = context.snapshot()["scoreboard"]
    assert b["severity"] == 2 and b["thresholds_crossed"][0]["key"] == "lab:t" and "by_regime" not in json.dumps(b)
    assert {"scoreboard", "odds"} <= set(daily_brief.BLOCKS) and daily_brief.build()["scoreboard"]["metrics"]["health"]
    jobs = {j.id: str(j.trigger) for j in pipeline.build_scheduler().get_jobs()}
    assert "hour='2', minute='25'" in jobs["scoreboard"] and "hour='2', minute='15'" in jobs["yt_score"]
