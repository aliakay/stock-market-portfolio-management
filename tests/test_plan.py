"""Position plan: stored levels, the thesis as fallback, every signal threshold, context, CLI, and no ledger number moves."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, context, daily_brief, db, pipeline, plan, portfolio, prices, signals, thesis


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    portfolio.invalidate()
    yield
    portfolio.invalidate()


def _days(n=6):
    d, out = date.today() - timedelta(days=1), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


def _close(sym, px, day):
    db.execute("INSERT INTO prices_daily(symbol, day, close, source, updated_at) VALUES (?,?,?,'t','t') ON CONFLICT(symbol, day) DO UPDATE SET close = excluded.close", (sym, day, px))
    portfolio.invalidate()


@pytest.fixture
def book():
    """1000$: AAA 4 × 100 (40%), BBB 1 × 100 (10%), the rest cash."""
    days = _days()
    for d in days:
        for s in ("SPY", "AAA", "BBB"):
            _close(s, 100.0, d)
    portfolio.add_cash(kind="deposit", amount=1000, sub="P1", ts=days[0] + "T15:00:00+00:00")
    for s, q in (("AAA", 4), ("BBB", 1)):
        portfolio.add_trade(side="buy", symbol=s, qty=q, price=100, sub="P1", ts=days[0] + "T16:00:00+00:00")
    portfolio.invalidate()
    return days


def _sig():
    return {(s["symbol"], s["key"]): s["severity"] for s in signals.list_(kind="plan")}


def _pos(sym="AAA"):
    return next(x for x in plan.compute()["positions"] if x["symbol"] == sym)


def test_no_plan_is_one_quiet_signal(book):
    plan.run()
    s = signals.list_(kind="plan")
    assert _sig() == {(None, "no_stop"): 1} and s[0]["payload"] == {"symbols": ["AAA", "BBB"]}
    signals.mark_read()
    plan.set_("BBB", stop=50)
    plan.run()
    assert signals.report("last")["signals"][0]["payload"] == {"symbols": ["AAA"]}
    plan.set_("AAA", stop=50)
    plan.run()
    assert _sig() == {}


@pytest.mark.parametrize("fields,close,want", [
    ({"stop": 95}, 94.9, {("AAA", "below_stop"): 3}),
    ({"stop": 95}, 95.0, {("AAA", "near_stop"): 2}),
    ({"stop": 100}, 102.9, {("AAA", "near_stop"): 2}),
    ({"stop": 100}, 103.0, {}),
    ({"stop": 50, "target": 110}, 110.0, {}),
    ({"stop": 50, "target": 110}, 110.1, {("AAA", "above_target"): 2}),
    ({"stop": 50, "max_weight": 40}, 100.0, {}),
    ({"stop": 50, "max_weight": 39.9}, 100.0, {("AAA", "overweight"): 2}),
])
def test_signal_thresholds(book, fields, close, want):
    plan.set_("BBB", stop=50)
    plan.set_("AAA", **fields)
    _close("AAA", close, book[-1])
    plan.run()
    assert _sig() == want
    plan.remove("AAA")                                   # the line is gone, and so is its signal
    plan.run()
    assert _sig() == {(None, "no_stop"): 1}


def test_numbers_of_a_position(book):
    plan.set_("aaa", stop=80, target=150, max_weight=50, note="uydurma")
    x = _pos()
    assert (x["weight_pct"], x["max_weight_pct"], x["stop"], x["target"], x["note"]) == (40, 50, {"price": 80, "origin": "plan"}, {"price": 150, "origin": "plan"}, "uydurma")
    assert (x["close"], x["close_day"], x["distance_to_stop_pct"], x["pnl_at_stop_usd"], x["state"]) == (100, book[-1], 25, -80, [])
    db.execute("INSERT INTO label_history(symbol, day, label, close, body) VALUES ('AAA', ?, 'tut', 100, ?)", (book[-1], json.dumps({"exit_price": 91.5, "as_of": book[-1]})))
    assert _pos()["radar_exit_price"] == 91.5 and _sig() == {}


def test_plan_comes_before_the_thesis(book):
    thesis.add("AAA", "uydurma tez", rules=["stop 70", "stop 85", "hedef 130"])
    assert _pos()["stop"] == {"price": 85, "origin": "tez"} and _pos()["target"] == {"price": 130, "origin": "tez"}
    plan.set_("AAA", stop=60)
    assert _pos()["stop"] == {"price": 60, "origin": "plan"} and _pos()["target"]["origin"] == "tez"
    plan.remove("AAA")
    thesis.close(thesis.for_symbol("AAA")["id"])
    assert _pos()["stop"] is None


def test_missing_close_keeps_the_signal_and_is_said(book):
    plan.set_("AAA", stop=120)
    plan.run()
    db.execute("DELETE FROM prices_daily WHERE symbol = 'AAA'")
    portfolio.invalidate()
    r = plan.run()
    assert any(m.startswith("AAA: son 30") for m in r["missing"]) and _sig()[("AAA", "below_stop")] == 3


def test_split_moves_the_levels(book):
    plan.set_("AAA", stop=80)
    db.execute("INSERT INTO splits(symbol, day, ratio) VALUES ('AAA', ?, 2)", ((date.today() + timedelta(days=1)).isoformat(),))
    assert plan.plans()["AAA"]["stop"] == 40


def test_set_keeps_other_fields_and_refuses_nonsense(book):
    plan.set_("AAA", stop=80, note="a")
    assert plan.set_("AAA", target=120)["stop"] == 80
    for bad in ({}, {"stop": 0}, {"stop": -1}, {"stop": float("nan")}, {"stop": 130}, {"max_weight": 101}):
        with pytest.raises(ValueError):
            plan.set_("AAA", **bad)
    assert plan.plans()["AAA"]["stop"] == 80


def test_the_ledger_does_not_move(book):
    def real():
        portfolio.invalidate()
        return json.dumps([portfolio.total_perf(), portfolio.positions(), context.portfolio_block()] +
                          [[tuple(r) for r in db.query(f"SELECT * FROM {t}")] for t in ("trades", "cash_flows")], default=str)
    before = real()
    plan.set_("AAA", stop=120, target=130, max_weight=1)
    plan.run()
    assert _sig() and real() == before
    plan.remove("AAA")
    assert real() == before


def test_context_brief_cli_and_job(book, capsys):
    assert cli.main(["plan", "set", "AAA", "--stop", "120"]) == 0
    capsys.readouterr()
    b = context.snapshot()["plan"]
    assert b["severity"] == 3 and b["signal"] == "red" and b["metrics"]["without_stop"] == ["BBB"] and b["metrics"]["positions"][0]["symbol"] == "AAA"
    assert daily_brief.run()["plan"]["headline"] == b["headline"]
    assert cli.main(["plan", "--json"]) == 0 and json.loads(capsys.readouterr().out)["positions"][0]["state"] == ["below_stop"]
    assert cli.main(["plan", "rm", "AAA"]) == 0 and cli.main(["plan", "rm", "AAA"]) == 1 and cli.main(["plan", "set"]) == 1 and cli.main(["plan", "--stop", "1"]) == 1
    jobs = {j.id: str(j.trigger) for j in pipeline.build_scheduler().get_jobs()}
    assert "hour='1', minute='30'" in jobs["plan"] and "minute='20'" in jobs["exits"]


def test_empty_portfolio():
    plan.run()
    b = plan.context_block()
    assert signals.list_(kind="plan") == [] and b["missing"] == ["portföyde pozisyon yok"] and b["metrics"]["positions"] == []
