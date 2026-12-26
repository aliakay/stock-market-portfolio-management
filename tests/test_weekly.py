"""Weekly digest: the old text fields stay, `data` carries the same numbers, nothing crashes without a portfolio."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import alerts, cli, db, earnings, portfolio, portfolios, prices, thesis, weekly

KEYS = {"period", "portfolio", "best", "worst", "regime", "setups_closed", "alerts_fired", "theses_due", "earnings_next_week", "macro_next_week", "virtual", "lab_closed", "missing"}


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    monkeypatch.setattr(earnings, "upcoming", lambda *a, **k: {"soon": [], "unknown": []})
    portfolio.invalidate()
    yield
    portfolio.invalidate()


def _json(capsys):
    assert cli.main(["haftalik", "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def test_empty_database_says_what_is_missing(capsys):
    r = _json(capsys)
    assert set(r) == {"text", "chars", "data"} and r["chars"] == len(r["text"]) and "Portföy performansı doğrulanamadı." in r["text"]
    d = r["data"]
    assert set(d) == KEYS and d["portfolio"] is None and d["best"] == d["virtual"] == d["lab_closed"] == [] and d["regime"] == {"now": None, "week_ago": None}
    assert "portföyde işlem yok" in d["missing"] and "rejim hesaplanmadı" in d["missing"]


def test_a_failed_section_is_null_and_named(monkeypatch):
    monkeypatch.setattr(earnings, "upcoming", lambda *a, **k: 1 / 0)
    r = weekly.report()
    assert r["data"]["earnings_next_week"] is None and "Bilançolar: hesaplanamadı" in r["data"]["missing"] and "doğrulanamadı" in r["text"]


@pytest.fixture
def week():
    d, days = date.today() - timedelta(days=1), []
    while len(days) < 8:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d -= timedelta(days=1)
    days.reverse()
    with db.tx() as c:                                    # day index 2 → 7 is the week
        for s, a, b in (("SPY", 100, 102), ("^GSPC", 100, 102), ("UPP", 100, 110), ("DWN", 100, 95)):
            c.executemany("INSERT INTO prices_daily(symbol, day, close, source, updated_at) VALUES (?,?,?,'t','t')", [(s, x, a if i < 7 else b) for i, x in enumerate(days)])
    portfolio.add_cash(kind="deposit", amount=1000, sub="P1", ts=days[0] + "T15:00:00+00:00")
    for s in ("UPP", "DWN"):
        portfolio.add_trade(side="buy", symbol=s, qty=2, price=100, sub="P1", ts=days[0] + "T16:00:00+00:00")
    portfolio.invalidate()
    return days


def test_data_and_text_carry_the_same_week(week, capsys):
    db.execute("INSERT INTO regime_history(day, overall, label, comps, rules_ver, created_at) VALUES (?, 60, 'Nötr', '{}', 't', 't')", (week[-1],))
    aid = alerts.add("UPP", "above", 105)
    alerts._fire(alerts.list_()[0], 110, "anlık")
    thesis.add("UPP", "uydurma tez", review_days=3)
    db.execute("INSERT INTO paper_trades(strategy, symbol, sig_day, status, exit_day, ret, why, created_at) VALUES ('x', 'LAB', ?, 'closed', ?, 1.5, 'time', 't'), ('x', 'OLD', ?, 'closed', ?, 1, 'time', 't')",
               (week[0], week[-1], week[0], week[1]))
    r = _json(capsys)
    d = r["data"]
    assert d["period"]["from"] == week[2] and d["period"]["as_of"] == week[-1]
    assert d["portfolio"] == {"pct": 1.0, "pnl": 10, "spx_pct": 2.0, "diff": -1.0}
    assert d["best"] == [{"symbol": "UPP", "pct": 10.0, "usd": 20.0}] and d["worst"] == [{"symbol": "DWN", "pct": -5.0, "usd": -10.0}]
    assert "Portföy %+1,0 (+10$) · S&amp;P 500 %+2,0 → endeksin 1,0 puan gerisinde" in r["text"] and "En iyi: UPP %+10,0 (+20$)" in r["text"]
    assert d["regime"]["now"]["score"] == 60 and "bir hafta önceki rejim" in d["missing"]
    assert [a["id"] for a in d["alerts_fired"]] == [aid] and [t["symbol"] for t in d["theses_due"]] == ["UPP"] and [t["symbol"] for t in d["lab_closed"]] == ["LAB"]
    assert weekly.build() == r["text"]


def test_virtual_portfolio_week(week):
    portfolios.add("PAPER", "Sanal", "virtual", "USD")
    line = {"price_source": "t", "reason": "t", "fee": 0, "currency": "USD"}
    ts = lambda i, h: f"{week[i]}T{h}:00:00+00:00"  # noqa: E731
    portfolios.add_entry("PAPER", "deposit", ts=ts(4, 15), amount=1000, currency="USD")
    portfolios.add_entry("PAPER", "buy", id="b", ts=ts(4, 16), symbol="UPP", qty=5, price=100, sources=["t"], horizon="t", invalidation="t", confidence="low", **line)
    portfolios.add_entry("PAPER", "sell", id="s1", ts=ts(5, 16), symbol="UPP", qty=1, price=100, **line)
    portfolios.add_entry("PAPER", "sell", id="s2", ts=ts(6, 16), symbol="UPP", qty=1, price=100, **line)
    portfolios.add_entry("PAPER", "postmortem", ts=ts(6, 17), ref="s1", verdict="market", note="t")
    v = weekly.report()["data"]["virtual"][0]
    assert v["started_this_week"] and v["from"] == week[4] and (v["pct"], v["spy_pct"], v["diff"]) == (3.0, 2.0, 1.0)
    assert {t["id"] for t in v["trades"]} == {"b", "s1", "s2"} and [t["id"] for t in v["sells_without_postmortem"]] == ["s2"]
