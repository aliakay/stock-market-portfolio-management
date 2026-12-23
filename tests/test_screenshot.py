"""Trades from a screenshot: nothing is saved before the user confirms, nothing is guessed, no tools for the model."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, llm, portfolio, prices
from borsa_radar.importers import screenshot as sh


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


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
ROW = {"side": "BUY", "symbol": "BRK.B", "qty": 2, "price": 450.5, "fees": 1, "currency": "USD", "date": "2026-12-01"}


def _n():
    return db.query_one("SELECT COUNT(*) n FROM trades")["n"]


def _reply(*rows):
    return lambda raw, media: json.dumps({"trades": list(rows)})


def test_rows_are_validated_not_completed():
    r = sh.extract(PNG, _reply(ROW, ROW | {"date": None}, ROW | {"date": "2999-01-01"}, ROW | {"qty": "çok"}, ROW | {"qty": -1}, ROW | {"side": "HOLD", "price": None}, "x"))
    assert [x["errors"] for x in r] == [[], ["tarih"], ["tarih"], ["adet"], ["adet"], ["yön", "fiyat"]] and r[0]["symbol"] == "BRK-B" and _n() == 0
    assert sh._num("1,5") == 1.5 and sh._num("nan") is None and sh._num(True) is None


def test_only_images_and_a_size_limit():
    for raw in (b"%PDF-1.4", b"", PNG + b"0" * sh.MAX_BYTES):
        with pytest.raises(portfolio.LedgerError):
            sh.extract(raw, _reply(ROW))
    assert sh.media_type(b"\xff\xd8\xff\xe0") == "image/jpeg" and sh.media_type(b"RIFF0000WEBP") == "image/webp"


def test_saving_twice_adds_nothing_but_two_equal_fills_are_two_trades():
    assert sh.save([ROW, ROW], "P1") == {"saved": 2, "skipped": 0} and sh.save([ROW, ROW], "P1") == {"saved": 0, "skipped": 2} and _n() == 2
    assert sh.extract(PNG, _reply(ROW))[0]["duplicate"]
    with pytest.raises(portfolio.LedgerError):
        sh.save([ROW | {"symbol": "NEW"}, ROW | {"date": ""}], "P1")
    assert _n() == 2                                                      # one bad row: none is saved


def test_the_model_gets_the_picture_and_no_tools(monkeypatch):
    seen = {}

    def run(cmd, input, **kw):
        seen.update(cmd=cmd, msg=json.loads(input))
        return type("P", (), {"stdout": '{"type":"system"}\n{"type":"result","is_error":false,"result":"{\\"trades\\": []}"}\n', "stderr": "", "returncode": 0})
    monkeypatch.setattr(llm, "claude_available", lambda: True)
    monkeypatch.setattr(sh.subprocess, "run", run)
    assert sh.extract(PNG) == []
    assert seen["cmd"][seen["cmd"].index("--tools") + 1] == "" and seen["msg"]["message"]["content"][0]["source"]["media_type"] == "image/png" and llm.usage_today() == 1


def test_page_shows_a_table_first(monkeypatch):
    c = _client()
    monkeypatch.setattr(sh, "ask_model", _reply(ROW, ROW | {"symbol": "XYZ", "date": None}))
    t = c.post("/portfolio/trades/screenshot", files={"file": ("a.png", PNG, "image/png")}, data={"sub": "P1"}).text
    assert "Nothing has been saved yet" in t and 'value="BRK-B"' in t and "missing" in t and "\x02" not in t and _n() == 0
    form = {"n": "2", "sub": "P1", "use1": "1"} | {f"{k}1": str(v or "") for k, v in (ROW | {"symbol": "XYZ", "date": None}).items()}
    t = c.post("/portfolio/trades/screenshot/save", data=form).text
    assert _n() == 0 and "missing or invalid row" in t and 'value="XYZ"' in t          # still incomplete: back to the table
    c.post("/portfolio/trades/screenshot/save", data=form | {"date1": "2026-12-02"})
    assert [r["symbol"] for r in db.query("SELECT symbol FROM trades")] == ["XYZ"]                                     # only the ticked row
    assert "flash err" in c.post("/portfolio/trades/screenshot/save", data={"n": "2", "sub": "P1"}).text
    monkeypatch.setattr(sh, "ask_model", lambda *a: "sorry")
    assert "could not be read" in c.post("/portfolio/trades/screenshot", files={"file": ("a.png", PNG, "image/png")}, data={"sub": "P1"}).text


def test_cli_is_a_dry_run(tmp_path, monkeypatch, capsys):
    p = tmp_path / "a.png"
    p.write_bytes(PNG)
    monkeypatch.setattr(sh, "ask_model", _reply(ROW))
    assert cli.main(["screenshot", str(p), "--json"]) == 0 and json.loads(capsys.readouterr().out)["dry_run"] and _n() == 0
    assert cli.main(["screenshot", str(p), "--save"]) == 0 and _n() == 1
    assert cli.main(["screenshot", str(tmp_path / "yok.png")]) == 1
