"""Daily brief: content, storage per day, failures by name, separate portfolios kept apart, CLI, archive page, download."""

import json

import pytest

from borsa_radar import cli, context, daily_brief, db, portfolio, portfolios, prices, signals


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()

    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    portfolio.invalidate()
    yield
    portfolio.invalidate()


DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]


@pytest.fixture
def book():
    with db.tx() as c:
        for s, step in (("SPY", 1), ("^GSPC", 1), ("^NDX", 2), ("AAA", 5)):
            c.executemany("INSERT INTO prices_daily(symbol, day, close, adj_close, source, updated_at) VALUES (?,?,?,?,'t','t')", [(s, d, 100 + i * step, 100 + i * step) for i, d in enumerate(DAYS)])
    portfolio.add_cash(kind="deposit", amount=1000, sub="P1", ts=DAYS[0] + "T15:00:00+00:00")
    portfolio.add_trade(side="buy", symbol="AAA", qty=5, price=100, sub="P1", ts=DAYS[0] + "T16:00:00+00:00")
    portfolio.add_trade(side="buy", symbol="AAA", qty=1, price=120, sub="P1", ts=DAYS[-1] + "T16:00:00+00:00", note="ek")
    portfolio.invalidate()


def test_content(book):
    signals.emit("macro", None, "x", 3, "Test sinyali")
    b = daily_brief.run()
    day = b["portfolio"]["periods"]["day"]
    assert day["spx"] == pytest.approx(0.97, abs=0.01) and day["ndx"] == pytest.approx(1.89, abs=0.01)
    assert [(t["day"], t["symbol"], t["note"]) for t in b["trades_today"]] == [(DAYS[-1], "AAA", "ek")]
    assert b["sub_portfolios"][0]["code"] == "P1" and b["signals_unread"]["metrics"]["unread"] == 1 and b["failed"] == {}
    assert {"protect", "exits", "macro", "fairvalue", "volatility", "cot", "funds", "health", "themes", "ai_chain"} <= set(b["missing"])      # nothing computed yet: said, not hidden
    assert "S&P 500" in b["headline"] and signals.read_at() is None                                             # reading the brief does not mark signals as read


def test_failed_block_is_named(book, monkeypatch):
    monkeypatch.setattr(context, "cot_block", lambda: 1 / 0)
    b = daily_brief.run()
    assert list(b["failed"]) == ["cot"] and b["portfolio"]
    assert any("cot" in m for m in daily_brief.context_block()["missing"])


def test_one_row_per_day_and_changes(book, monkeypatch):
    monkeypatch.setattr(daily_brief, "today", lambda: "2026-12-18")
    assert daily_brief.run()["changes_since_last"] is None
    daily_brief.run()
    monkeypatch.setattr(daily_brief, "today", lambda: "2026-12-19")
    portfolio.add_trade(side="sell", symbol="AAA", qty=6, price=120, sub="P1", ts="2026-12-18T17:00:00+00:00")
    ch = daily_brief.run()["changes_since_last"]
    assert daily_brief.days() == ["2026-12-19", "2026-12-18"] and ch["since"] == "2026-12-18" and ch["closed"] == ["AAA"]


def test_virtual_portfolio_changes_no_real_number(book):
    real = ("portfolio", "sub_portfolios", "trades_today", "risk", "protect", "exits", "funds", "health", "themes", "decisions")
    before = daily_brief.run()
    portfolios.add("PAPER", "Sanal", "virtual", "USD")
    portfolios.add_entry("PAPER", "deposit", ts=DAYS[-1] + "T15:00:00+00:00", amount=5000, currency="USD")
    portfolios.add_entry("PAPER", "buy", ts=DAYS[-1] + "T17:00:00+00:00", symbol="AAA", qty=2, price=120, fee=0, currency="USD", price_source="t", reason="t", sources=["t"], horizon="t", invalidation="t", confidence="low")
    after = daily_brief.run()
    assert [before[k] for k in real] == [after[k] for k in real]
    assert before["news_digest"]["metrics"] == after["news_digest"]["metrics"]
    assert after["separate_portfolios_virtual"][0]["code"] == "PAPER"


def test_cli(book, capsys):
    assert daily_brief.context_block()["signal"] is None
    assert cli.main(["brief", "--json"]) == 0
    day = json.loads(capsys.readouterr().out)["day"]
    assert cli.main(["brief", "--date", day, "--json"]) == 0 and json.loads(capsys.readouterr().out)["day"] == day
    assert cli.main(["brief", "--date", "2020-01-01"]) == 1 and cli.main(["brief", "--date", "dün"]) == 1
    assert cli.main(["brief"]) == 0 and "Portföy son gün" in capsys.readouterr().out
    assert daily_brief.context_block()["metrics"]["stored_days"] == 1


def test_archive_page_and_download(book):
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    c = TestClient(app)
    assert "Henüz günlük rapor yok" in c.get("/gunluk-rapor").text and c.get("/gunluk-rapor/indir").status_code == 404
    assert c.post("/gunluk-rapor/yeni", follow_redirects=False).status_code == 303       # built inside a request: stored language-neutral
    c.cookies.set("lang", "en")
    t = c.get("/gunluk-rapor").text
    assert "Daily report" in t and "Portfolio last day" in t and "\x02" not in t and "AAA" in t
    d = c.get("/gunluk-rapor/indir")
    assert "attachment" in d.headers["content-disposition"] and "<style>" in d.text and "/static/" not in d.text and "\x02" not in d.text
    assert c.get("/gunluk-rapor?day=2020-01-01").status_code == 404 and c.get("/gunluk-rapor?day=x").status_code == 404


def test_snapshot_shares_one_connection_and_still_sees_new_writes(book, monkeypatch):
    opened, real = [], db.connect
    monkeypatch.setattr(db, "connect", lambda: opened.append(1) or real())
    context.snapshot()
    assert len(opened) < 10
    with db.shared():
        with db.tx() as c:
            c.execute("INSERT INTO cursors VALUES ('x','1')")
        assert db.get_cursor("x") == "1"
    assert db._shared.get() is None
