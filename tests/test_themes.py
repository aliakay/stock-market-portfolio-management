"""Theme baskets and the AI chain: returns, gaps, quadrants, portfolio split, weakening signal, score, page."""

import json
from datetime import date, timedelta

import pandas as pd
import pytest

from borsa_radar import ai_chain, cli, db, portfolio, prices, signals, themes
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


CFG = {"themes": {"a": {"name": "Uzay", "symbols": ["A1", "A2", "A3"]}, "b": {"name": "Savunma", "symbols": ["B1", "A1"]}},
       "ai_chain": {"x": {"name": "Hesaplama", "symbols": ["A1", "A2"]}, "y": {"name": "Soğutma", "symbols": ["B1"]}}}


@pytest.fixture
def small(monkeypatch):
    monkeypatch.setattr(themes, "config_", lambda: CFG)
    days = _days(290)
    _put("SPY", days, [100] * 290)
    _put("A1", days, [100 * 1.002 ** i for i in range(290)])
    _put("A2", days, [100 * 1.001 ** i for i in range(290)])
    _put("B1", days, [100 * 0.998 ** i for i in range(290)])
    return days


def test_the_real_file():
    themes.config_.cache_clear()
    t, a = themes.baskets(), themes.baskets("ai_chain")
    assert len(t) == 26 and len(a) == 8
    for g in (t, a):
        assert all(3 <= len(x["symbols"]) == len(set(x["symbols"])) for x in g.values()) and {x["name"] for x in g.values()} <= set(themes.NAMES)


def test_returns_are_equal_weighted_and_name_what_is_missing(small):
    r = themes.run(fetch=False)
    a = next(x for x in r["themes"] if x["key"] == "a")
    assert a["no_data"] == ["A3"] and a["n_data"] == 2 and a["returns"]["1d"] == pytest.approx(0.15, abs=0.01) and a["above_200d_pct"] == 100
    assert a["returns"]["1w"] == pytest.approx(((1.002 ** 5 + 1.001 ** 5) / 2 - 1) * 100, abs=0.01) and any("A3" in m for m in r["missing"])
    assert [x["key"] for x in r["themes"]] == ["a", "b"]


def test_too_few_members_give_no_number(small):
    db.execute("DELETE FROM prices_daily WHERE symbol = 'A2'")
    a = next(x for x in themes.compute()["themes"] if x["key"] == "a")
    assert set(a["returns"].values()) == {None} and a["quadrant"] is None


def test_a_missing_day_is_not_bridged(small):
    db.execute("DELETE FROM prices_daily WHERE symbol IN ('A1','A2','B1') AND day = ?", (small[-2],))
    r = themes.compute()
    assert r["themes"][0]["returns"]["1d"] is None and r["themes"][0]["returns"]["1w"] is not None and any("1d" in m for m in r["missing"])


def test_half_refreshed_last_day_is_not_used():
    df = pd.DataFrame({"SPY": [1, 1, 1], "X": [1, 1, None], "Y": [1, 1, None]}, index=["d1", "d2", "d3"], dtype=float)
    assert themes.common_day(df) == "d2"


def test_portfolio_split_counts_a_stock_once_and_options_by_underlying(small, monkeypatch):
    pos = [{"symbol": "A1", "asset": "stock", "value": 60, "weight": 60}, {"symbol": "A1281217C00270000", "asset": "option", "value": 10, "weight": 10}, {"symbol": "ZZ", "asset": "stock", "value": 30, "weight": 30}]
    monkeypatch.setattr(portfolio, "positions", lambda: pos)
    monkeypatch.setattr(portfolio, "parse_occ", lambda s: {"underlying": "A1"})
    e = themes.compute()["portfolio"]
    assert [(x["key"], x["weight_pct"]) for x in e["themes"]] == [("a", 70)] and e["without_theme"] == {"ZZ": 30}


@pytest.mark.parametrize("a,b,sev", [("Lider", "Zayıflayan", 2), ("Zayıflayan", "Gecikmeli", 2), ("Toparlanan", "Gecikmeli", 2), ("Gecikmeli", "Toparlanan", None), ("Lider", "Lider", None), ("Zayıflayan", "Lider", None)])
def test_weakening_of_the_largest_theme(a, b, sev):
    f, checked = themes.found({"portfolio": {"themes": [{"key": "a", "name": "X", "weight_pct": 40, "symbols": [], "prev_quadrant": a, "quadrant": b}]}})
    assert [x["severity"] for x in f] == ([sev] if sev else []) and checked == {("", "top_theme")}
    assert themes.found({"portfolio": {"themes": []}}) == ([], set())


def test_ai_chain_score_and_missing_ratings(small):
    db.execute("INSERT INTO tickers(symbol, added_at) VALUES ('A1','t')")
    for i, d in enumerate((1, 1, -1)):
        db.insert_event(type="rating", source="t", title="t", published_at=iso(utcnow()), dedupe_key=str(i), status="analyzed", symbol="A1", direction=d)
    r = ai_chain.run()
    x = {l["key"]: l for l in r["links"]}  # noqa: E741
    assert x["x"]["score"] > x["y"]["score"] and r["ranking"] == ["x", "y"] and x["x"]["ratings"] == {"up": 2, "down": 1, "net": 0.33, "covered": ["A1"], "members": 2}
    assert x["y"]["parts"]["ratings"]["score"] is None and any("Soğutma" in m for m in r["missing"])
    s = signals.list_(kind="ai_chain")
    assert [(q["severity"], q["crossed"]) for q in s] == [(1, "tightest=x")]


def test_cli_context_and_page(small, capsys):
    assert themes.context_block()["signal"] is None and ai_chain.context_block()["signal"] is None
    c = _client()
    assert "not been computed" in c.get("/piyasa/temalar").text
    assert cli.main(["themes", "--json"]) == 0 and len(json.loads(capsys.readouterr().out)["themes"]) == 2
    assert cli.main(["ai-chain", "--json"]) == 0 and json.loads(capsys.readouterr().out)["ranking"]
    assert cli.main(["themes", "--no-fetch"]) == 0 and cli.main(["ai-chain", "--no-fetch"]) == 0
    t = c.get("/piyasa/temalar").text
    assert "Space" in t and "Cooling" in t and "\x02" not in t
    assert [x["key"] for x in themes.of_symbol("A1")] and themes.context_block()["metrics"]["themes"]


def test_no_prices_at_all(capsys):
    assert themes.run(fetch=False) is None and ai_chain.run() is None and cli.main(["themes"]) == 0
