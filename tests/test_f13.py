"""13F: parsing, amendments, CUSIP map, entries and exits, splits, signals, the stock block."""

import io
import json
import zipfile
from datetime import date

import pytest

from borsa_radar import cli, db, signals
from borsa_radar.collectors import f13


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


FUNDS = {k: {"name": k.upper(), "cik": i} for i, k in enumerate(("a", "b", "c"), 1)}
Q1, Q2 = "2026-06-30", "2026-09-30"


@pytest.fixture(autouse=True)
def three_funds(tmpdb, monkeypatch):
    monkeypatch.setattr(f13, "funds", lambda: FUNDS)
    monkeypatch.setattr(f13, "held", lambda: ["AAA"])
    db.execute("INSERT INTO cusip_map VALUES ('000000AAA','AAA','2026-11-01'), ('000000BBB','BBB','2026-11-01')")


def _file(fund, period, rows, form="13F-HR", amendment=None, filed=None, acc=None):
    filed = filed or period[:8] + "30"
    db.execute("INSERT INTO f13_filings VALUES (?,?,?,?,?,?,?,?,?)", (acc or f"{fund}{period}{form}{amendment}", fund, period, form, amendment, filed, "u", len(rows),
                                                                    json.dumps([[f"000000{s}", s, n, n * 10] for s, n in rows.items()])))
    f13.rebuild(fund, period)


def _row(cusip, shares, kind="SH", putcall=""):
    return (f"<infoTable><nameOfIssuer>X</nameOfIssuer><cusip>{cusip}</cusip><value>{shares * 10}</value><shrsOrPrnAmt><sshPrnamt>{shares}</sshPrnamt>"
            f"<sshPrnamtType>{kind}</sshPrnamtType></shrsOrPrnAmt>{putcall and f'<putCall>{putcall}</putCall>'}</infoTable>")


def test_table_sums_rows_and_leaves_out_options_and_bonds():
    xml = f'<informationTable xmlns="http://www.sec.gov/x">{_row("037833100", 5)}{_row("037833100", 7)}{_row("037833100", 99, putcall="Call")}{_row("1", 50, "PRN")}</informationTable>'
    assert f13.parse_table(xml.encode()) == [["037833100", "X", 12.0, 120.0]]


def test_amendments():
    _file("a", Q2, {"AAA": 100})
    _file("a", Q2, {"BBB": 5}, "13F-HR/A", "NEW HOLDINGS", "2026-11-01")
    got = lambda: {r["symbol"]: r["shares"] for r in db.query("SELECT * FROM f13_holdings")}  # noqa: E731
    assert got() == {"AAA": 100, "BBB": 5}
    _file("a", Q2, {"AAA": 70}, "13F-HR/A", "RESTATEMENT", "2026-11-02")
    assert got() == {"AAA": 70}


def test_actions_weight_and_split():
    _file("a", Q1, {"AAA": 100})
    _file("a", Q2, {"AAA": 400, "BBB": 1200})
    _file("b", Q1, {"BBB": 1})
    _file("b", Q2, {"AAA": 10})
    _file("c", Q1, {"AAA": 10})
    _file("c", Q2, {"BBB": 1})
    db.execute("INSERT INTO splits VALUES ('AAA','2026-08-01',4)")
    s = f13.stock("aaa")
    by = {x["fund"]: x for x in s["items"]}
    assert {k: x["action"] for k, x in by.items()} == {"A": "held", "B": "new", "C": "exit"} and by["A"]["change_pct"] == 0 and by["A"]["weight_pct"] == 25
    assert s["counts"]["new"] == 1 and s["holders"] == 2 and s["funds_compared"] == 3


def test_a_fund_without_both_quarters_is_not_an_entry():
    _file("a", Q2, {"AAA": 10})
    _file("b", "2026-03-31", {"BBB": 1})
    _file("b", Q2, {"AAA": 10})
    s = f13.stock("AAA")
    assert s["items"] == [] and s["not_compared"] == ["A", "B", "C"] and f13.found(f13.compute()) == ([], set())


def test_early_filer_of_the_next_quarter_waits():
    for f in "abc":
        _file(f, Q2, {"AAA": 1})
    _file("a", "2026-12-31", {"AAA": 1})
    assert f13.period_now() == Q2 and f13._next_quarter(Q2) == "2026-12-31" and f13._next_quarter("2026-12-31") == "2027-03-31"


def test_signal_needs_two_funds(monkeypatch):
    for f in "ab":
        _file(f, Q1, {"BBB": 1})
        _file(f, Q2, {"AAA": 1})
    _file("c", Q1, {"AAA": 1})
    _file("c", Q2, {"BBB": 1})
    f13.run(fetch=False)
    assert [(s["symbol"], s["key"], s["severity"], s["value"]) for s in signals.list_(kind="funds")] == [("AAA", "new", 2, 2)]
    monkeypatch.setattr(f13, "held", lambda: [])                          # sold: the signal ends
    f13.run(fetch=False)
    assert signals.list_(kind="funds") == []


def test_unknown_cusip_is_missing_not_zero():
    _file("a", Q1, {"AAA": 1})
    _file("a", Q2, {"AAA": 1, "ZZZ": 1})
    r = f13.compute(["ZZZ"])
    assert any(m.startswith("ZZZ") for m in r["missing"]) and any("hisse kodu" in m for m in r["missing"]) and f13.found(r) == ([], set())


def test_cusip_files(monkeypatch):
    assert f13._halves(date(2026, 1, 10), 3) == ["202601a", "202512b", "202512a"]
    text = "SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE\n20261102|084670702|BRK.B|1|X|1\n20261105|084670702|BRKB|1|X|1\n20261105|1|9X|1|X|1\nTrailer"
    assert f13.parse_ftd(text) == {"084670702": ("BRKB", "2026-11-05")}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.txt", text)
    calls = []

    def get(url):
        calls.append(url)
        if "202612" in url:
            raise RuntimeError("404")
        return type("R", (), {"content": buf.getvalue()})
    monkeypatch.setattr(f13, "_get", get)
    assert f13.refresh_cusips(date(2026, 12, 23)) == f13.FTD_FILES
    calls.clear()
    f13.refresh_cusips(date(2026, 12, 23))
    assert all("202612" in u for u in calls)                                # files already read are not fetched again
    assert f13._why_unknown("BRK-B") is None


def test_collect_keeps_going_when_a_fund_fails(monkeypatch):
    def filings(cik):
        if cik == 2:
            raise RuntimeError("HTTP 500")
        return [{"form": "13F-HR", "filed": "2026-11-14", "accession": f"{cik}-{p}", "period": p, "cik": cik} for p in (Q2, Q1, "2026-03-31", "2025-12-31")]
    monkeypatch.setattr(f13, "list_filings", filings)
    monkeypatch.setattr(f13, "fetch_filing", lambda f: f | {"amendment": None, "url": "u", "table": [["000000AAA", "AAA", 1.0, 1.0]]})
    r = f13.collect()
    assert r["new"] == 2 * f13.QUARTERS and list(r["failed"]) == ["b"] and f13.collect()["new"] == 0


def test_real_fund_list(monkeypatch):
    monkeypatch.undo()
    f = f13.funds()
    assert len(f) == 30 and len({x["cik"] for x in f.values()}) == 30 and all(isinstance(x["cik"], int) and x["name"] for x in f.values())


def test_cli_and_block(capsys):
    assert f13.context_block()["signal"] is None
    for f in "abc":
        _file(f, Q1, {"AAA": 1})
        _file(f, Q2, {"AAA": 2})
    assert cli.main(["funds", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stocks"][0]["counts"]["add"] == 3
    assert cli.main(["funds", "AAA"]) == 0 and "artırdı" in capsys.readouterr().out
    assert f13.context_block()["metrics"]["stocks"][0]["holders"] == 3
