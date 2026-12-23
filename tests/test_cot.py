"""CFTC COT: index, zones, turns, parsing, missing data, CLI."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, signals
from borsa_radar.collectors import cot


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


def _put(k, nets, end=None):
    end = end or date.today() - timedelta(days=4)
    with db.tx() as c:
        c.executemany("INSERT OR REPLACE INTO cot_weekly VALUES (?,?,?,?,?,?,'t')", [(k, (end - timedelta(weeks=len(nets) - 1 - i)).isoformat(), 1000, max(n, 0), max(-n, 0), n) for i, n in enumerate(nets)])


BASE = [0, 100] + [50] * 118


def test_index_needs_enough_weeks_and_uses_three_years():
    assert cot.index([0, 100] * 40) is None
    assert cot.index(BASE + [80]) == 80 and cot.index([1] * 120) is None
    assert cot.index([-1000] + [0, 100] + [50] * 153 + [25]) == 25         # the old extreme is outside the window


@pytest.mark.parametrize("tail,keys", [
    ([79], set()), ([80], {("zone:ES", 2)}), ([20], {("zone:ES", 2)}), ([21], set()),
    ([85, 90, 88], {("zone:ES", 2), ("turn:ES", 3)}),        # still extreme, moved back
    ([85, 90, 70], {("turn:ES", 3)}),                        # left the extreme this week
    ([15, 10, 12], {("zone:ES", 2), ("turn:ES", 3)}),
    ([90, 88, 86], {("zone:ES", 2)}),                        # already falling: no new turn
    ([85, 88, 90], {("zone:ES", 2)}),
])
def test_zones_and_turns(tail, keys):
    _put("ES", BASE + tail)
    f, checked = cot.found(cot.compute())
    assert {(x["key"], x["severity"]) for x in f} == keys and ("", "turn:ES") in checked


def test_old_data_is_named_and_says_nothing():
    _put("ES", BASE + [90], end=date.today() - timedelta(days=30))
    r = cot.compute()
    assert cot.found(r) == ([], set()) and any("eski" in m for m in r["missing"]) and any(m.startswith("NQ") for m in r["missing"])


def test_refresh_parses_and_skips_rows_without_positions(monkeypatch):
    row = {"cftc_contract_market_code": "13874A", "report_date_as_yyyy_mm_dd": "2026-12-15T00:00:00.000", "open_interest_all": "100", "noncomm_positions_long_all": "30", "noncomm_positions_short_all": "50"}
    monkeypatch.setattr(cot, "fetch", lambda start: [row, {k: v for k, v in row.items() if "long" not in k} | {"report_date_as_yyyy_mm_dd": "2026-12-08T00:00:00.000"}])
    assert cot.refresh() == 1
    r = db.query_one("SELECT * FROM cot_weekly")
    assert (r["contract"], r["day"], r["net"]) == ("ES", "2026-12-15", -20)


def test_cli_with_source_down(monkeypatch, capsys):
    assert cot.context_block()["signal"] is None
    _put("GC", BASE + [95])
    monkeypatch.setattr(cot, "fetch", lambda start: 1 / 0)
    assert cli.main(["cot", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["fetch_error"] and r["contracts"][0]["zone"] == "high"
    b = cot.context_block()
    assert b["signal"] == "yellow" and b["thresholds_crossed"][0]["key"] == "zone:GC"
    assert signals.list_(kind="cot")[0]["severity"] == 2
