"""Exit plan: levels, label rules, history, signals, karar card and CLI."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, exits, portfolio, prices, signals, technicals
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


def _bars(closes, spread=1.0):
    d0 = date(2026, 1, 1)
    return [{"day": (d0 + timedelta(days=i)).isoformat(), "open": c, "high": c + spread, "low": c - spread, "close": c, "volume": 1} for i, c in enumerate(closes)]


def test_chandelier_is_high_minus_three_atr():
    b = _bars([100.0] * 60)
    assert technicals.atr(b, 22) == 2.0
    assert technicals.chandelier(b) == 101 - 3 * 2
    assert technicals.chandelier(b[:10]) is None


def test_levels_pick_the_nearer_support_under_the_price():
    up = technicals.exit_levels(_bars([100 + i for i in range(80)]))
    assert up["watch_level"] == up["sma20"] and up["break_level"] == up["sma50"] and up["slope50_pct"] > 0
    down = technicals.exit_levels(_bars([200 - i for i in range(80)]))
    assert down["watch_level"] == down["swing_low20"] == 120                 # under its averages: only the swing low is left
    assert technicals.exit_levels(_bars([100.0] * 59)) is None


@pytest.mark.parametrize("change,label,why", [
    ({}, "tut", []),
    ({"price": 101, "sma20": 103}, "stop_siki", ["below20"]),
    ({"from_hi52_pct": -25.0}, "stop_siki", ["far_from_high"]),
    ({"price": 99, "slope50_pct": 0.5}, "stop_siki", ["below50", "below20"]),                      # rising average, within one ATR
    ({"price": 99, "slope50_pct": -0.1}, "hasar", ["below50_falling"]),
    ({"price": 97, "slope50_pct": 0.5}, "hasar", ["below50_by_atr"]),
    ({"price": 97, "slope50_pct": -1, "from_hi52_pct": -50}, "hasar", ["below50_falling", "below50_by_atr"]),
])
def test_label_rules(change, label, why):
    v = {"price": 110, "sma20": 105, "sma50": 100, "slope50_pct": 1.0, "atr22": 2.0, "from_hi52_pct": -5.0} | change
    assert technicals.exit_label(v) == (label, why)


def _store(sym, closes, end=None):
    day, days = end or date.today() - timedelta(days=1), []
    while len(days) < len(closes):
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    days.reverse()
    with db.tx() as c:
        c.executemany("INSERT INTO prices_daily(symbol, day, open, high, low, close, adj_close, volume, source, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      [(sym, d, x, x + 1, x - 1, x, x, 1, "t", "t") for d, x in zip(days, closes)])
    return days


@pytest.fixture
def book():
    days = _store("SPY", [100.0] * 90)
    _store("UPP", [100 + i for i in range(90)])
    _store("BAD", [100.0] * 70 + [100 - 2 * i for i in range(20)])
    _store("NEW", [50.0] * 30)
    portfolio.add_cash(kind="deposit", amount=100_000, sub="P1", ts=days[0] + "T15:00:00+00:00")
    for s, px in (("UPP", 150), ("BAD", 100), ("NEW", 50)):
        portfolio.add_trade(side="buy", symbol=s, qty=10, price=px, sub="P1", ts=days[-25] + "T15:00:00+00:00")
    portfolio.invalidate()
    return days


def test_plan_signals_and_missing(book):
    r = exits.run()
    x = {p["symbol"]: p for p in r["positions"]}
    assert x["UPP"]["label"] == "tut" and x["BAD"]["label"] == "hasar" and "NEW" not in x and any("NEW" in m for m in r["missing"])
    b = x["BAD"]
    assert b["price"] == 62 and b["break_level"] > b["price"] and b["closed_below_exit"] is True
    assert b["pnl_at_exit_usd"] == round((b["exit_price"] - 100) * 10) and b["pnl_now_usd"] == -380
    s = {(i["symbol"], i["key"]): i for i in signals.list_(kind="exits")}
    assert s[("BAD", "hasar")]["severity"] == 3 and s[("BAD", "below_exit")]["severity"] == 4
    assert s[("BAD", "watch")]["severity"] == 2 and s[("BAD", "watch")]["value"] <= 2           # one point above its 20-day low
    assert ("UPP", "hasar") not in s
    c = exits.context_block()
    assert c["severity"] == 4 and c["metrics"]["by_label"]["hasar"] == ["BAD"] and any("NEW" in m for m in c["missing"])


def test_label_history_remembers_the_turn(book):
    for i, lab in ((4, "tut"), (3, "stop_siki"), (2, "hasar")):
        db.execute("INSERT INTO label_history(symbol, day, label, close, body) VALUES ('BAD', ?, ?, 1, '{}')", (book[-i], lab))
    b = next(p for p in exits.run()["positions"] if p["symbol"] == "BAD")
    assert b["label_since"] == book[-2] and b["previous_label"] == "stop_siki"


def test_closed_position_closes_its_signals(book):
    exits.run()
    portfolio.add_trade(side="sell", symbol="BAD", qty=10, price=62, sub="P1", ts=book[-1] + "T16:00:00+00:00")
    portfolio.invalidate()
    exits.run()
    assert not [s for s in signals.list_(kind="exits") if s["symbol"] == "BAD"]


def test_catalyst_is_the_most_important_recent_story(book):
    for i, (title, imp, h) in enumerate((("küçük", 3, 1), ("büyük", 5, 40), ("eski", 5, 60))):
        db.insert_event(type="news", source="t", title=title, published_at=iso(utcnow() - timedelta(hours=h)), dedupe_key=str(i), status="analyzed",
                        symbol="BAD", symbols=["BAD"], importance=imp)
    assert exits.catalyst("BAD")["title"] == "büyük" and exits.catalyst("UPP") is None


def test_cli_and_karar_card(book, capsys):
    assert cli.main(["exits", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["hasar"] == 1
    from borsa_radar import karar
    karar.run(use_llm=False)
    c = karar.current("BAD")
    assert c["exit_plan"]["label"] == "hasar" and karar.brief(c)["exit_plan"]["exit_price"]
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    web = TestClient(app)
    web.cookies.set("lang", "en")
    t = web.get("/karar").text
    assert "Exit plan" in t and "Damaged" in t
