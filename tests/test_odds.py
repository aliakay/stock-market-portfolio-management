"""Prediction market odds with their history: null without a reading, no stand-in from an older one, CLI, context. Made-up data."""

import json
from datetime import timedelta

import pytest

from borsa_radar import cli, context, db
from borsa_radar.collectors import kalshi
from borsa_radar.util import iso, utcnow


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


NOW = utcnow().replace(microsecond=0)


def _market(ticker, prob, label="Hike 25bps", series="KXFEDDECISION", age=0.0):
    db.execute("INSERT INTO kalshi_markets VALUES (?,?,?,?,?,?,?,?)", (ticker, f"{series}-X", series, "Test olayı?", label, prob, "2027-01-27T18:59:00Z", iso(NOW - timedelta(hours=age))))


def _hist(ticker, hours, prob):
    db.execute("INSERT INTO kalshi_history VALUES (?,?,?)", (ticker, iso(NOW - timedelta(hours=hours)), prob))


def test_without_history_the_past_is_null():
    _market("A", 0.6)
    r = kalshi.odds()
    o = r["events"][0]["options"][0]
    assert o == {"option": "Hike 25bps", "prob_pct": 60.0, "prob_24h_ago_pct": None, "prob_7d_ago_pct": None, "change_24h_pts": None, "change_7d_pts": None}
    assert any("24 saat" in m for m in r["missing"]) and any("7 gün" in m for m in r["missing"]) and r["events"][0]["read_at"] == iso(NOW)


def test_history_values_and_no_stand_in_from_an_older_reading():
    _market("A", 0.6)
    _market("B", 0.3, "Hold")
    for h, p in ((1, 0.59), (24.5, 0.5), (24 * 7 + 1, 0.2)):
        _hist("A", h, p)
    _hist("B", 40, 0.9)                                            # the collector was down: 40 hours ago is not 24 hours ago
    a, b = kalshi.odds()["events"][0]["options"]
    assert (a["prob_24h_ago_pct"], a["prob_7d_ago_pct"], a["change_24h_pts"], a["change_7d_pts"]) == (50.0, 20.0, 10.0, 40.0)
    assert b["prob_24h_ago_pct"] is None


def test_ladder_order_missing_probability_and_old_reading():
    for t, lab, p in (("C", "Above 10", 0.1), ("D", "Above 2", 0.8), ("E", "Above 5", None)):
        _market(t, p, lab, "KXPAYROLLS", age=5)
    r = kalshi.odds()
    assert [o["option"] for o in r["events"][0]["options"]] == ["Above 2", "Above 5", "Above 10"] and r["events"][0]["options"][1]["prob_pct"] is None
    assert any("1 seçeneğin" in m for m in r["missing"]) and any("3 saatten" in m for m in r["missing"])


def test_cli_and_context(capsys):
    assert context.snapshot()["odds"]["signal"] is None
    for i in range(8):
        _market(f"M{i}", 0.1 * i, f"Seçenek {i}")
    assert cli.main(["odds", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["events"][0]["options"]) == 8
    assert cli.main(["odds"]) == 0 and "Seçenek 7" in capsys.readouterr().out
    b = context.snapshot()["odds"]
    e = b["metrics"]["events"][0]
    assert len(e["options"]) == 5 and e["options_total"] == 8 and "%70" in b["headline"] and "24 saat önce %—" in b["headline"]
