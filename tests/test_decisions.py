"""Decision journal: 30 trading days, the ±2% band, splits, missing prices, CLI, page; the ledger stays untouched."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, decisions as dj, portfolio, prices, signals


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


@pytest.fixture
def px():
    days = _days(60)
    _put("SPY", days, [100 + i for i in range(60)])
    _put("AAA", days, [100.0] * 20 + [103.0] * 40)
    return days


@pytest.mark.parametrize("action,ret,v", [("aldım", 2.01, "isabet"), ("aldım", 2, "yonsuz"), ("aldım", -2.01, "yanlis"), ("sattım", -3, "isabet"), ("sattım", 3, "yanlis"), ("sattım", -2, "yonsuz"), ("izliyorum", 50, "iddia_yok")])
def test_verdict(action, ret, v):
    assert dj.verdict(action, ret) == v


def test_scored_after_exactly_thirty_trading_days(px):
    x = dj.add("aaa", "al", "neden", px[-31])
    assert (x["action"], x["verdict"], x["trading_days"], x["score_day"], x["days_left"]) == ("aldım", "yonsuz", 30, px[-1], 0) and x["return_pct"] == 0
    y = dj.add("AAA", "aldım", "neden", px[-30])
    assert y["verdict"] == "bekliyor" and y["days_left"] == 1
    z = dj.add("AAA", "sattım", "neden", px[5])
    assert (z["verdict"], z["return_pct"], z["price_at"], z["score_day"]) == ("yanlis", 3.0, 100, px[35]) and z["spy_pct"] == pytest.approx(30 / 105 * 100, abs=0.01)


def test_later_split_does_not_look_like_a_loss(px):
    db.execute("INSERT INTO splits VALUES ('AAA', ?, 4)", (px[10],))       # stored closes are already adjusted
    x = dj.add("AAA", "aldım", "neden", px[5])
    assert x["price_at"] == 400 and x["return_pct"] == 3.0
    assert dj.add("AAA", "aldım", "neden", px[5], price=412)["return_pct"] == 0


def test_no_price_is_said(px):
    x = dj.add("QQQQ", "izliyorum", "neden", px[5])
    assert x["price_at"] is None and x["verdict"] == "fiyat_yok" and any("QQQQ" in m for m in dj.report()["missing"])
    _put("OLD", px[:10], [5] * 10)
    assert dj.add("OLD", "aldım", "neden", px[5])["verdict"] == "fiyat_yok"            # delisted: the last price is not today's


@pytest.mark.parametrize("args", [("AAA", "bakıyorum", "x"), ("AAA", "aldım", " "), ("A A", "aldım", "x"), ("AAA", "aldım", "x", "2999-01-01"), ("AAA", "aldım", "x", "dün"), ("AAA", "aldım", "x", None, -1)])
def test_bad_input(args):
    with pytest.raises(ValueError):
        dj.add(*args)


def test_signal_only_while_the_verdict_is_fresh(px):
    a = dj.add("AAA", "sattım", "neden", px[15])                            # scored 14 days ago
    dj.add("AAA", "aldım", "neden", px[-31])
    dj.run()
    assert [s["severity"] for s in signals.list_(kind="decisions")] == [1]
    assert dj.delete(a["id"]) and not dj.delete(a["id"])


def test_ledger_is_untouched_cli_page(px, capsys):
    assert "boş" in dj.context_block()["headline"]
    assert cli.main(["karar-gunluk", "add", "AAA", "aldım", "ucuz", "bence", "--day", px[5], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "ucuz bence"
    assert cli.main(["karar-gunluk", "add", "AAA"]) == 1 and cli.main(["karar-gunluk", "rm", "x"]) == 1
    capsys.readouterr()
    assert cli.main(["karar-gunluk", "score", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["summary"]["aldım"]["isabet"] == 1 and len(r["scored"]) == 1
    assert cli.main(["karar-gunluk", "list"]) == 0 and dj.context_block()["metrics"]["summary"]
    assert db.query_one("SELECT COUNT(*) n FROM trades")["n"] == 0
    c = _client()
    assert "saved" in c.post("/tez/gunluk/ekle", data={"symbol": "AAA", "action": "izliyorum", "reason": "<b>x</b>"}).text
    t = c.get("/tez/gunluk").text
    assert "&lt;b&gt;x" in t and "\x02" not in t
    assert "flash err" in c.post("/tez/gunluk/ekle", data={"symbol": "AAA", "action": "aldım", "reason": "x", "price": "abc"}).text
