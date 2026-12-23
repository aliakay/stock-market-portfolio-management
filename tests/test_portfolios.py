"""Separate portfolios: a virtual one never touches the real numbers, the JSONL journal, the SPY comparison, the pages."""

import io
import json

import pytest

from borsa_radar import (alerts, behavior, cli, context, db, i18n, importers, pipeline, portfolio, portfolios, prices, risk, tax, thesis,
                         tickers)

DAYS = ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05"]
MINE = {"portfolios", "portfolio_entries"}


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr("borsa_radar.config.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("borsa_radar.config.DATA_DIR", tmp_path)
    monkeypatch.setattr("borsa_radar.config.REPORTS_DIR", tmp_path / "r")
    monkeypatch.setattr("borsa_radar.config.BACKUP_DIR", tmp_path / "b")
    monkeypatch.setattr(tax, "_schema_ok", False)
    monkeypatch.setattr(tax, "_maybe_refresh", tax._ensure_schema)
    monkeypatch.setattr(risk, "_sector", lambda s: ("Technology", "—"))
    db.init()
    portfolio.invalidate()
    tax.invalidate()
    behavior._CACHE.clear()
    risk._CACHE.clear()


@pytest.fixture(autouse=True)
def fetched(monkeypatch):
    """No network: records which symbols a price refresh asks for."""
    calls = []
    monkeypatch.setattr(prices, "refresh", lambda syms, **kw: calls.append((sorted(syms), kw)) or {s: 1 for s in syms})
    return calls


def _bars(symbol, closes, days=DAYS):
    with db.tx() as c:
        for day, close in zip(days, closes):
            c.execute("INSERT INTO prices_daily(symbol, day, close, source, updated_at) VALUES (?,?,?,?,?)", (symbol, day, close, "test", "x"))


def _market():
    _bars("SPY", [500, 505, 510, 515])
    _bars("AAA", [10, 11, 12, 13])
    _bars("BBB", [100, 100, 90, 120])


def _line(id_, type_, ts, **kw):
    return {"id": id_, "ts": ts, "type": type_, "portfolio": "CLAUDE"} | kw


def _buy(id_="b1", ts="2026-03-02T15:00:00Z", symbol="BBB", qty=5, price=100, **kw):
    return _line(id_, "buy", ts, symbol=symbol, qty=qty, price=price, **({
        "fee": 1, "currency": "USD", "price_source": "test quote", "reason": "cheap <b>", "sources": ["https://example.com/a", "javascript:alert(1)"],
        "horizon": "3 ay", "invalidation": "80 altı kapanış", "confidence": "medium"} | kw))


def _journal():
    return [_line("d1", "deposit", "2026-03-02T14:00:00Z", amount=1000, currency="USD"),
            _line("bm", "benchmark", "2026-03-02T15:00:00Z", symbol="SPY", qty=2, price=500, fee=0, price_source="test quote"),
            _buy(),
            _line("s1", "sell", "2026-03-04T15:00:00Z", symbol="BBB", qty=2, price=90, fee=1, currency="USD", price_source="test quote", reason="stop"),
            _line("p1", "postmortem", "2026-03-04T16:00:00Z", ref="s1", verdict="market", note="sektör düştü")]


def _import(*lines, **kw):
    return portfolios.import_lines("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines), **kw)


def _claude(*lines):
    portfolios.add("CLAUDE", "Claude (sanal)")
    if lines:
        res = _import(*lines)
        assert not res["rejected"], res


def _dump_tables() -> dict:
    names = [r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    return {t: [tuple(r) for r in db.query(f"SELECT * FROM {t}")] for t in names if t not in MINE}


def _real_numbers() -> dict:
    """Everything the app says about the real portfolio, computed from scratch."""
    portfolio.invalidate()
    tax.invalidate()
    behavior._CACHE.clear()
    risk._CACHE.clear()
    led = portfolio.build(force=True)
    out = {
        "perf": portfolio.total_perf(led), "positions": portfolio.positions(led=led), "allocation": portfolio.allocation(led),
        "closed": portfolio.closed_positions(led), "warnings": led.warnings, "trades": portfolio.trades(limit=500),
        "cash": portfolio.cash_flows(500), "month": portfolio.month_stats("2026-03"), "recent": portfolio.recent_summary(100000),
        "chart": [portfolio.chart("all"), portfolio.chart("all", 1)], "subs": portfolio.subportfolios(True),
        "symbols": [portfolio.instruments(), portfolio.price_symbols(), portfolio.first_day()], "headline": portfolio.headline(),
        "risk": risk.brief(risk.compute()), "tax": tax.report(2026), "tax_csv": tax.csv(2026), "behavior": behavior.compute(),
        "theses": thesis.overview(), "alerts": alerts.list_(include_inactive=True), "watchlist": [dict(t) for t in db.all_tickers()],
        "context": context.portfolio_block(), "context_text": context.text(),
    }
    return json.loads(json.dumps(out, default=str))


def test_a_virtual_portfolio_changes_no_real_number(fetched):
    _market()
    portfolio.add_cash(kind="deposit", amount=5000, sub="P1", ts="2026-03-02T14:00:00Z")
    portfolio.add_trade(side="BUY", symbol="AAA", qty=100, price=10, sub="P1", ts="2026-03-02T15:00:00Z")
    portfolio.add_trade(side="SELL", symbol="AAA", qty=100, price=11, sub="P1", ts="2026-03-03T15:00:00Z")
    portfolio.add_trade(side="BUY", symbol="AAA", qty=50, price=12, sub="P2", ts="2026-03-04T15:00:00Z")
    thesis.add("AAA", "test tezi")
    tickers.sync_holdings()
    before = _real_numbers()
    assert before["perf"]["value"] and before["tax"] and before["behavior"] and before["risk"]
    tables = _dump_tables()

    # the same symbol as a real holding, a symbol only the virtual one has, and an earlier start than the real ledger
    _claude(_line("d0", "deposit", "2026-02-20T14:00:00Z", amount=1_000_000, currency="USD"), *_journal(),
            _buy("b2", "2026-03-03T15:00:00Z", "AAA", 1000, 11), _buy("b3", "2026-03-05T15:00:00Z", "ONLYV", 3, 50))
    portfolio.refresh_prices()
    assert _dump_tables() == tables
    assert _real_numbers() == before
    # the nightly jobs do not pull the virtual symbols into the watchlist (news, SEC, alerts) or the thesis notebook either
    assert tickers.sync_holdings() == []
    pipeline.refresh_prices()
    assert {t["symbol"] for t in db.all_tickers()} == {"AAA"}
    assert "ONLYV" not in thesis.overview()["missing"] and thesis.check() == [] and alerts.list_() == []
    portfolios.archive("CLAUDE")
    assert _real_numbers() == before


def test_main_portfolio_is_the_existing_ledger():
    main = portfolios.list_()
    assert [(p["code"], p["kind"], p["is_main"]) for p in main] == [("ANA", "real", 1)]
    db.init()                                                            # running the migration again adds nothing
    assert portfolios.list_() == main
    with pytest.raises(portfolios.EntryError):
        portfolios.archive("ANA")
    assert "ana portföyün defteri" in _import(_buy() | {"portfolio": "ANA"})["rejected"][0]["reason"]


def test_the_main_ledger_tools_cannot_reach_a_separate_portfolio():
    _claude()
    csv = "date,type,symbol,quantity,price,fees,amount,currency\n2026-03-02,BUY,AAA,1,10,0,,USD\n"
    with pytest.raises(portfolio.LedgerError):
        importers.import_text(csv, "CLAUDE")
    with pytest.raises(portfolio.LedgerError):
        portfolio.add_trade(side="BUY", symbol="AAA", qty=1, price=1, sub="CLAUDE")
    assert importers.import_text(csv, "P1")["trades"] == 1
    assert portfolios.report("CLAUDE")["trades"] == []


def test_values_and_spy_comparison():
    _market()
    _claude(*_journal())
    r = portfolios.report("CLAUDE")
    cash = 1000 - 501 + 179
    assert r["cash"] == pytest.approx(cash) and r["value"] == pytest.approx(cash + 3 * 120)
    assert r["pnl"] == pytest.approx(38) and r["pct"] == pytest.approx(3.8)
    assert r["realized"] == pytest.approx(179 - 2 * 501 / 5)
    assert r["benchmark"]["value"] == pytest.approx(1030) and r["benchmark"]["pct"] == pytest.approx(3.0)
    assert r["benchmark"]["diff"] == pytest.approx(8) and r["benchmark"]["mode"] == "journal"
    assert [x["symbol"] for x in r["positions"]] == ["BBB"]
    assert r["trades"][0]["postmortems"][0]["note"] == "sektör düştü"
    assert [p["time"] for p in r["chart"]["bench"]] == DAYS


def test_without_a_benchmark_line_the_deposit_buys_spy_at_that_days_close():
    _market()
    _claude(*(x for x in _journal() if x["type"] != "benchmark"))
    b = portfolios.report("CLAUDE")["benchmark"]
    assert b["mode"] == "auto" and b["value"] == pytest.approx(1000 / 500 * 515)


def test_import_twice_and_dry_run():
    portfolios.add("CLAUDE", "Claude (sanal)")
    assert _import(*_journal(), dry_run=True)["added"] == 5
    assert portfolios.report("CLAUDE")["trades"] == []
    assert _import(*_journal())["added"] == 5
    again = _import(*_journal())
    assert (again["added"], again["duplicates"], again["rejected"]) == (0, 5, [])
    changed = _import(_buy(qty=1))
    assert changed["added"] == 0 and "farklı içerik" in changed["rejected"][0]["reason"]
    assert len(portfolios.report("CLAUDE")["trades"]) == 2


@pytest.mark.parametrize("line, reason", [
    ("{not json", "geçerli JSON değil"),
    ("[1]", "JSON nesnesi"),
    ({k: v for k, v in _buy("x").items() if k != "invalidation"}, "eksik alan: invalidation"),
    ({k: v for k, v in _buy("x").items() if k != "id"}, "eksik alan: id"),
    (_buy("x", portfolio="NOPE"), "portföy bulunamadı"),
    (_buy("x", type="transfer"), "bilinmeyen type"),
    (_buy("x", ts="2026-03-02"), "tarih ve saat"),
    (_buy("x", ts="2999-01-01T00:00:00Z"), "gelecekte"),
    (_buy("x", qty="5"), "qty sayı olmalı"),
    (_buy("x", qty=float("nan")), "qty sayı olmalı"),
    (_buy("x", qty=0), "sıfırdan büyük"),
    (_buy("x", fee=-1), "fee eksi"),
    (_buy("x", confidence="sure"), "confidence"),
    (_buy("x", symbol="AAA271217C00270000"), "opsiyon"),
    (_buy("x", qty=50), "nakit yetersiz"),
    (_buy("x", currency="EUR"), "EUR → USD kuru yok"),
    (_line("x", "sell", "2026-03-03T15:00:00Z", symbol="BBB", qty=6, price=100, fee=0, currency="USD", price_source="t", reason="r"), "eldekinden fazla"),
    (_line("x", "benchmark", "2026-03-03T15:00:00Z", symbol="QQQ", qty=1, price=1, fee=0, price_source="t"), "SPY olmalı"),
    (_line("x", "postmortem", "2026-03-03T15:00:00Z", ref="yok", verdict="luck", note="n"), "ref bulunamadı"),
    (_line("x", "postmortem", "2026-03-03T15:00:00Z", ref="b1", verdict="bad", note="n"), "verdict"),
    (_line("x", "correction", "2026-03-03T15:00:00Z", ref="b1", note="n"), "düzeltilecek alan yok"),
    (_line("x", "correction", "2026-03-03T15:00:00Z", ref="b1", note="n", foo=1), "düzeltilemeyen alan: foo"),
    (_line("x", "correction", "2026-03-03T15:00:00Z", ref="b1", note="n", price=900), "nakit yetersiz"),
])
def test_a_bad_line_is_rejected_with_its_reason_and_the_rest_goes_in(line, reason):
    _claude(*_journal()[:3])
    res = _import(line, "", _buy("ok", qty=1))
    assert res["added"] == 1 and len(res["rejected"]) == 1
    assert res["rejected"][0]["line"] == 1 and reason in res["rejected"][0]["reason"]


def test_correction_keeps_the_original_and_uses_the_new_values():
    _market()
    _claude(*_journal(), _line("c1", "correction", "2026-03-05T15:00:00Z", ref="b1", note="fiyat yanlış yazılmış", price=99))
    r = portfolios.report("CLAUDE")
    assert r["cash"] == pytest.approx(1000 - 496 + 179)
    b1 = next(t for t in r["trades"] if t["id"] == "b1")
    assert b1["price"] == 99 and b1["corrections"][0]["changes"] == [{"field": "price", "old": 100.0, "new": 99.0}]


def test_portfolio_in_euros_converts_with_the_daily_rate():
    _market()
    _bars("EURUSD=X", [1.25, 1.25, 1.25, 1.25])
    portfolios.add("EUR1", "Euro", "virtual", "eur")
    res = _import(*(x | {"portfolio": "EUR1"} for x in (_journal()[0] | {"currency": "EUR"}, _buy(qty=10, fee=0))))
    assert not res["rejected"]
    r = portfolios.report("EUR1")
    assert r["cash"] == pytest.approx(1000 - 1000 / 1.25) and r["value"] == pytest.approx(200 + 1200 / 1.25)
    assert r["benchmark"]["value"] == pytest.approx(1030)


def test_prices_cover_virtual_symbols_but_not_archived_ones(fetched):
    _claude(*_journal())
    portfolio.refresh_prices()
    assert any("BBB" in syms for syms, _ in fetched)
    assert all("BBB" not in portfolio.price_symbols() for _ in fetched)
    fetched.clear()
    portfolios.archive("CLAUDE")
    portfolio.refresh_prices()
    assert not any("BBB" in syms for syms, _ in fetched)


def test_a_failing_virtual_refresh_does_not_break_the_real_one(monkeypatch):
    monkeypatch.setattr(portfolios, "refresh_prices", lambda **kw: 1 / 0)
    assert "SPY" in portfolio.refresh_prices()


def test_context_has_a_separate_block():
    _market()
    _claude(*_journal())
    portfolios.add("GERCEK", "İkinci gerçek", "real")
    snap = json.loads(context.dumps(context.snapshot()))
    assert snap["portfolio"] is None                                      # the real ledger is empty
    v, = snap["virtual_portfolios"]
    assert v["code"] == "CLAUDE" and v["virtual"] and v["value"] == pytest.approx(1038) and v["benchmark"]["value"] == pytest.approx(1030)
    assert v["trades"][-1]["invalidation"] == "80 altı kapanış"
    assert "BBB" not in context.text()


def test_cli(capsys, monkeypatch, tmp_path):
    _market()
    assert cli.main(["portfolios", "add", "CLAUDE", "Claude (sanal)", "--cash", "1000"]) == 0
    assert cli.main(["portfolios", "add", "claude", "x"]) == 1
    assert cli.main(["portfolios", "trade", "CLAUDE", "buy", "MSFT", "2", "400", "--reason", "r", "--horizon", "1 yıl", "--invalidation", "i",
                     "--confidence", "low", "--price-source", "q", "--source", "https://example.com"]) == 0
    assert cli.main(["portfolios", "trade", "CLAUDE", "buy", "MSFT", "2", "400"]) == 1        # no reason given, and not enough cash
    capsys.readouterr()
    assert cli.main(["portfolios", "show", "CLAUDE", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["cash"] == 200 and r["trades"][0]["symbol"] == "MSFT"
    assert cli.main(["portfolios", "show", "CLAUDE"]) == 0
    assert "SANAL, gerçek para değil" in capsys.readouterr().out

    cli.main(["portfolios", "archive", "CLAUDE"])
    capsys.readouterr()
    cli.main(["portfolios", "list", "--json"])
    assert [p["code"] for p in json.loads(capsys.readouterr().out)] == ["ANA"]
    cli.main(["portfolios", "archive", "CLAUDE", "--undo"])

    line = _line("d9", "deposit", "2026-03-02T14:00:00Z", amount=5, currency="USD")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(line) + "\n{bad\n"))
    assert cli.main(["portfolios", "import", "-"]) == 2
    f = tmp_path / "j.jsonl"
    f.write_text(json.dumps(line), encoding="utf-8")
    assert cli.main(["portfolios", "import", str(f)]) == 0
    assert "1 tekrar" in capsys.readouterr().out


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    return TestClient(app)


def test_pages(client):
    _market()
    r = client.post("/portfolio/p/add", data={"code": "claude", "name": "Claude (sanal)", "kind": "virtual", "cash": "0", "currency": "USD"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/portfolio/p/CLAUDE")
    assert "Sanal, gerçek para değil" in client.get("/portfolio/p/CLAUDE").text      # also while the journal is empty
    assert not _import(*_journal())["rejected"]
    html = client.get("/portfolio/p/CLAUDE").text
    for text in ("Sanal, gerçek para değil", "$1,038.00", "$1,030.00", "3 ay", "80 altı kapanış", "Güven: Orta", "sektör düştü", "Piyasa koşulu"):
        assert text in html, text
    assert "cheap &lt;b&gt;" in html and 'href="https://example.com/a"' in html and 'href="javascript:' not in html
    main = client.get("/portfolio").text
    assert "/portfolio/p/CLAUDE" in main and "Yeni portföy ekle" in main and "BBB" not in main
    client.cookies.set("lang", "en")
    en = client.get("/portfolio/p/CLAUDE").text
    assert "Virtual, not real money" in en and "What breaks the thesis" in en and "Same money in SPY" in en and "\x02" not in en
    assert client.get("/portfolio/p/NOPE").status_code == 404
    assert client.get("/portfolio/p/ANA", follow_redirects=False).headers["location"] == "/portfolio"
    bad = client.post("/portfolio/p/add", data={"code": "CLAUDE", "name": "x"}, follow_redirects=False).headers["location"]
    assert "err=CLAUDE%20already%20exists" in bad and i18n.has_markers(bad) is False


def test_a_real_separate_portfolio_has_no_virtual_label(client):
    portfolios.add("IKI", "İkinci", "real")
    assert not _import(_line("d", "deposit", "2026-03-02T14:00:00Z", amount=100, currency="USD") | {"portfolio": "IKI"},
                       _line("b", "buy", "2026-03-02T15:00:00Z", symbol="AAA", qty=1, price=10, fee=0, currency="USD") | {"portfolio": "IKI"})["rejected"]
    assert "gerçek para değil</div>" not in client.get("/portfolio/p/IKI").text
