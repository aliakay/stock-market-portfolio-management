"""Research list: CLI, symbol spelling, nightly cards and events, and that nothing leaks into alerts, signals or the portfolio."""

import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from borsa_radar import cli, context, db, hub, market, portfolio, prices, research_list as rl, scorecard, stockdata
from borsa_radar.collectors import news, ratings, sec
from borsa_radar.util import utcnow

OWN = {"research_symbols", "research_cards", "research_events"}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    portfolio.invalidate()
    today = date.today()
    with db.tx() as c:
        for sym, base in (("SPY", 500.0), ("HELD", 50.0), ("MSFT", 400.0), ("BRK-B", 580.0)):
            for k in range(300):
                d = (today - timedelta(days=299 - k)).isoformat()
                px = base * (1 + k / 1000 + (k % 7) / 200)
                c.execute("INSERT INTO prices_daily(symbol, day, open, high, low, close, adj_close, volume, source, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (sym, d, px, px, px, px, px, 1e6, "test", "x"))
        c.execute("INSERT INTO tickers(symbol, name, short_name, active, added_at, backfilled_at) VALUES ('HELD','Held Inc','Held',1,'x','x')")
    portfolio.add_cash(kind="deposit", amount=10000, sub="P1", ts=f"{today - timedelta(days=200)}T14:00:00Z")
    portfolio.add_trade(side="BUY", symbol="HELD", qty=10, price=55, sub="P1", ts=f"{today - timedelta(days=199)}T15:00:00Z")

    at = utcnow() - timedelta(days=1)
    F = lambda d: stockdata.Fetched(d, utcnow().isoformat(), "test")  # noqa: E731

    def fetch(sym, with_options=True, fmp_only=None):
        from borsa_radar import technicals
        assert fmp_only is None or fmp_only == rl.FMP_INPUTS
        x = hub.Inputs(tech=technicals.snapshot(sym), y_earnings_estimate=F([{"period": "+1y", "avg": 200.0, "growth": 0.5}]))
        return x
    filing = {"form": ["8-K", "4", "10-Q"], "acceptanceDateTime": [at.isoformat()] * 2 + [(at - timedelta(days=30)).isoformat()],
              "filingDate": [at.date().isoformat()] * 3, "accessionNumber": ["a-1", "a-2", "a-3"], "primaryDocument": ["d.htm"] * 3, "items": ["4.02", "", ""]}
    monkeypatch.setattr("borsa_radar.config.secret", lambda k: None)               # no key, no network
    monkeypatch.setattr(stockdata, "yahoo", lambda *a, **k: stockdata.Fetched(None, None, "test"))
    monkeypatch.setattr(market, "quotes", lambda syms: {x: {"price": 50.0, "prev_close": 50.0, "change_pct": 0.0} for x in syms})
    monkeypatch.setattr(hub, "fetch", fetch)
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    monkeypatch.setattr(market, "lookup", lambda s: None if s == "NOPE" else {"symbol": s, "price": 1.0, "name": f"{s} Inc", "short_name": {"MSFT": "Microsoft Corporation", "BRK-B": "Berkshire Hathaway Inc. New"}.get(s, s), "sector": None})
    monkeypatch.setattr(sec, "cik_for", lambda s: {"MSFT": 789019, "BRK-B": 1067983}.get(s))
    monkeypatch.setattr(sec, "_get", lambda url, **k: type("R", (), {"json": lambda self: {"filings": {"recent": filing}}})())
    monkeypatch.setattr(sec, "_form4", lambda *a: None)
    monkeypatch.setattr(ratings, "_rows_yahoo", lambda s: [{"when": at, "firm": "Bank", "action": "down", "from": "Buy", "to": "Sell", "pt_new": 300.0, "pt_old": 400.0}])
    monkeypatch.setattr(news, "_items_finnhub", lambda s, days=3: [
        {"source": "finnhub", "title": f"{n} to acquire a rival", "url": "https://example.com/a", "body": "", "published": at, "publisher": "Wire"}
        for n in ("Microsoft", "Berkshire Hathaway")])
    for fn in ("_items_yahoo_rss", "_items_yahoo_api", "_items_google"):
        monkeypatch.setattr(news, fn, lambda *a: [])
    yield
    portfolio.invalidate()


def _tables() -> dict:
    """Every row of every table outside the research list."""
    with db.conn() as c:
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if r[0] not in OWN and not r[0].startswith("sqlite_")]
        return {n: [tuple(r) for r in c.execute(f"SELECT * FROM {n}")] for n in names}


def test_symbol_spelling():
    assert [rl.normalize(s) for s in ("brk.b", "BRK/B", "$brk-b", "SAP.DE", "BP.L", "msft")] == ["BRK-B", "BRK-B", "BRK-B", "SAP.DE", "BP.L", "MSFT"]


def test_share_class_in_news(monkeypatch):
    brk = {"symbol": "BRK-B", "name": "Berkshire Hathaway Inc.", "short_name": "Berkshire Hathaway Inc. New"}
    assert all(news.mentions(brk, t) for t in ("BRK.B vs. MKL", "Buy (BRK-B)?", "BRK/B falls", "Greg Abel's Berkshire Hathaway buys"))
    assert not news.mentions(brk, "Bruker (BRKR) beats")
    assert news.share_class("BTC-USD") is None
    asked = []
    monkeypatch.undo()
    monkeypatch.setattr("borsa_radar.config.secret", lambda k: "k")
    monkeypatch.setattr(news.httpx, "get", lambda url, params, timeout: asked.append(params["symbol"]) or type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: []})())
    news._items_finnhub("BRK-B")
    news._items_finnhub("MSFT")
    assert asked == ["BRK.B", "MSFT"]


def test_headline_rules_and_one_entry_per_topic():
    imp = lambda t, n=1: rl.rate_headline(t, n)[0]  # noqa: E731
    assert imp("Merck gets FDA priority review") == 4 and imp("Alphabet to settle FTC claims") == 3
    assert imp("Micron beats on earnings") == 2 and imp("Micron opens a plant", 4) == 3
    assert {imp(t, 9) for t in ("Should you buy Merck after the FDA news", "Alphabet lawsuit: investors who lost money", "3 dividend stocks to buy")} == {1}
    rl.add("MSFT")
    at = (utcnow() - timedelta(hours=2)).isoformat()
    for k in range(3):
        db.execute("INSERT INTO research_events(symbol, key, type, title, published_at, importance, why) VALUES ('MSFT',?,'news',?,?,4,'FDA')", (str(k), f"t{k}", at))
    assert [e["similar"] for e in rl.events("MSFT")] == [2]


def test_form4_about_another_company_is_not_an_insider_trade(monkeypatch):
    xml = """<d><issuer><issuerCik>{0}</issuerCik></issuer><reportingOwner><reportingOwnerId><rptOwnerName>BERKSHIRE</rptOwnerName></reportingOwnerId></reportingOwner>
      <nonDerivativeTable><nonDerivativeTransaction><transactionCoding><transactionCode>P</transactionCode></transactionCoding><transactionAmounts>
      <transactionShares><value>10</value></transactionShares><transactionPricePerShare><value>5</value></transactionPricePerShare></transactionAmounts></nonDerivativeTransaction></nonDerivativeTable></d>"""
    monkeypatch.undo()
    for issuer, want in (("0000027904", None), ("0001067983", 50)):
        monkeypatch.setattr(sec, "_get", lambda url, issuer=issuer: type("R", (), {"content": xml.format(issuer).encode()})())
        r = sec._form4(1067983, "a", "d.xml")
        assert (r and r["buy_usd"]) == want


def test_cli_add_list_remove(capsys):
    assert cli.main(["arastirma", "ekle", "msft", "BRK.B", "--json"]) == 0
    assert [(r["symbol"], r["status"]) for r in json.loads(capsys.readouterr().out)] == [("MSFT", "added"), ("BRK-B", "added")]
    assert cli.main(["arastirma", "ekle", "MSFT", "NOPE", "--json"]) == 1
    assert [r["status"] for r in json.loads(capsys.readouterr().out)] == ["exists", "error"]
    assert cli.main(["arastirma", "liste", "--json"]) == 0
    assert [(r["symbol"], r["cik"], r["karne"]) for r in json.loads(capsys.readouterr().out)] == [("BRK-B", 1067983, None), ("MSFT", 789019, None)]
    rl.nightly_job()
    assert cli.main(["arastirma", "çıkar", "BRK/B"]) == 0
    assert cli.main(["arastirma", "çıkar", "BRK/B"]) == 1
    assert [r["symbol"] for r in rl.list_()] == ["MSFT"]
    assert {r["symbol"] for t in OWN for r in db.query(f"SELECT symbol FROM {t}")} == {"MSFT"}


def test_context_has_card_fair_value_trend_and_events(capsys):
    rl.add("BRK-B")
    rl.nightly_job()
    capsys.readouterr()
    assert cli.main(["context", "--symbol", "BRK.B", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["symbol"] == "BRK-B" and d["watched"] is False and d["position"] is None
    r = d["research"]
    assert r["karne"]["overall"] == d["karne"]["overall"] and r["trend"]["label"]
    assert {(e["type"], e["importance"]) for e in r["events_7d"]} == {("filing", 5), ("rating", 4), ("news", 4)}      # the 30-day-old 10-Q is out
    assert "\\u0002" not in json.dumps(d)                        # no deferred-text markers
    # one method only (low confidence) and far above the price: flagged in both places
    assert d["karne"]["fair_upside_pct"] > 100 and d["karne"]["fair_verified"] is False and "doğrulanamadı" in d["karne"]["fair_warning"]
    assert r["fair_value"]["verified"] is False and r["fair_value"]["warning"] == d["karne"]["fair_warning"]
    cli.main(["context", "--symbol", "HELD", "--json"])
    assert json.loads(capsys.readouterr().out)["research"] is None


def test_fair_warning_limits():
    assert scorecard.fair_warning({"upside": 660.0, "confidence": "düşük"})
    assert scorecard.fair_warning({"upside": -70.0, "confidence": "düşük"})          # the price is over 3× the fair value
    for fv in ({"upside": 99.0, "confidence": "düşük"}, {"upside": -45.0, "confidence": "düşük"}, {"upside": 660.0, "confidence": "orta"}, {"upside": None, "confidence": "yok"}, None):
        assert scorecard.fair_warning(fv) is None


def test_one_failing_symbol_keeps_its_card_and_the_others_run(monkeypatch):
    rl.add("MSFT")
    rl.add("BRK-B")
    rl.nightly_job()
    old, real = rl.card("BRK-B"), hub.fetch
    monkeypatch.setattr(hub, "fetch", lambda s, **k: 1 / 0 if s == "BRK-B" else real(s, **k))
    with pytest.raises(RuntimeError, match="BRK-B"):
        rl.nightly_job()
    assert rl.card("BRK-B") == old and "başarısız" in rl.get("BRK-B")["error"]
    assert "başarısız" not in (rl.get("MSFT")["error"] or "")


def test_nothing_reaches_alerts_signals_watchlist_or_portfolio():
    from fastapi.testclient import TestClient
    from borsa_radar import analyzer, earnings, fairvalue_board, notifier, reactions, risk, setups, signals
    from borsa_radar.web.app import app
    web = TestClient(app)
    db.set_setting("telegram_enabled", "0")

    def view():
        portfolio.invalidate()
        led = portfolio.build(force=True)
        return {"positions": portfolio.positions(led=led), "risk": risk.compute(), "perf": portfolio.total_perf(led), "snapshot": re.sub(r"T\d\d:\d\d:\d\d[^\"]*", "", context.dumps(context.snapshot())),
                "tickers": web.get("/tickers").text, "portfolio": web.get("/portfolio").text, "active": [t["symbol"] for t in db.active_tickers()],
                "setups": [u["symbol"] for u in setups.universe()], "book": fairvalue_board.book(), "earnings": earnings.universe()}

    view()                                                       # first view fills its caches
    before, seen = _tables(), view()
    assert _tables() == before
    rl.add("MSFT")
    rl.add("BRK-B")
    rl.nightly_job()
    assert rl.events("MSFT") and rl.card("MSFT") and rl.card("BRK-B")          # there was something to leak
    assert _tables() == before                                   # not one row outside research_*
    after = view()
    for k in seen:
        assert after[k] == seen[k], k
    assert "Microsoft" not in after["tickers"] and "BRK-B" not in after["snapshot"]
    reactions.init_for_new_events()                              # the steps of the minute job that could push
    notifier.select_alerts()
    assert analyzer.analyze_pending() in (None, 0)
    assert db.query("SELECT * FROM notifications") == [] and db.query("SELECT * FROM events") == [] and signals.list_() == []


def test_only_this_module_reads_the_research_tables():
    pkg = Path(rl.__file__).parent
    users = {p.name for p in pkg.rglob("*.py") if re.search(r"research_(symbols|cards|events|list)\b", p.read_text(encoding="utf-8"))}
    assert users == {"research_list.py", "db.py", "context.py", "pipeline.py", "cli_ext_arastirma.py"}


def test_a_holding_on_the_research_list_keeps_its_own_tracking():
    scorecard.run("HELD", use_llm=False)
    own = db.query("SELECT COUNT(*) n FROM scorecards")[0]["n"]
    rl.add("HELD")
    rl.nightly_job()
    rl.remove("HELD")
    assert db.get_ticker("HELD")["active"] == 1 and portfolio.positions()[0]["symbol"] == "HELD"
    assert db.query("SELECT COUNT(*) n FROM scorecards")[0]["n"] == own
