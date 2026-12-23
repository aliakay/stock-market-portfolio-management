"""Fair value board: quadrants, weekly rows, changes, missing and unverified values."""

import json
from datetime import date

import pytest

from borsa_radar import cli, db, fairvalue_board as fb, signals

TODAY = date(2026, 12, 12)          # a Saturday


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    monkeypatch.setattr(fb, "book", lambda: ({"AAA"}, {"AAA", "BBB"}))


def _card(sym, day, upside, trend, conf="orta", price=100.0):
    fair = None if upside is None else price * (1 + upside / 100)
    body = {"dims": [{"key": "temel", "score": 1}, {"key": "trend", "score": trend}], "fair": {"fair": fair, "upside": upside, "confidence": conf}, "sources": []}
    db.execute("INSERT INTO scorecards(symbol, created_at, as_of, price, dims, weights_ver) VALUES (?,?,?,?,?,'t')", (sym, day, day, price, json.dumps(body)))


def _open():
    return {(s["symbol"], s["key"]): s for s in signals.list_(kind=fb.KIND) if s["state"] != "resolved"}


@pytest.mark.parametrize("upside,trend,q", [(0, 50, "ucuz_guclu"), (-0.1, 50, "pahali_guclu"), (5, 49.9, "ucuz_kirik"), (-5, 0, "pahali_kirik")])
def test_quadrant_edges(upside, trend, q):
    assert fb.quadrant(upside, trend) == q


def test_last_usable_card_of_the_week_is_kept():
    _card("AAA", "2026-12-07", 10, 60)
    _card("AAA", "2026-12-10", 12, 61)
    _card("AAA", "2026-12-11", None, 61)
    fb.store({"AAA"}, TODAY)
    rows = [dict(r) for r in db.query("SELECT week, day, upside FROM fair_value_weekly")]
    assert rows == [{"week": "2026-12-07", "day": "2026-12-10", "upside": 12.0}]


def test_quadrant_change_and_upside_jump():
    for s in ("AAA", "BBB"):
        _card(s, "2026-12-04", 10, 60)
    _card("AAA", "2026-12-11", -5, 40)          # -15 points and both sides lost
    _card("BBB", "2026-12-11", 24.9, 40)        # 14.9 points: only the trend broke
    r = fb.run(TODAY)
    s = _open()
    assert set(s) == {("AAA", "quadrant"), ("AAA", "upside"), ("BBB", "quadrant")}
    assert (s["AAA", "quadrant"]["severity"], s["AAA", "quadrant"]["crossed"]) == (3, "ucuz_guclu->pahali_kirik")
    assert s["AAA", "upside"]["severity"] == 2 and s["AAA", "upside"]["value"] == -15 and s["BBB", "quadrant"]["severity"] == 2
    assert r["quadrants"] == {"ucuz_guclu": [], "pahali_guclu": [], "ucuz_kirik": ["BBB"], "pahali_kirik": ["AAA"]}
    fb.run(TODAY)
    assert {x["state"] for x in _open().values()} == {"ongoing"}                 # same week again: nothing new
    _card("AAA", "2026-12-18", -25, 40)
    _card("BBB", "2026-12-18", 25, 40)
    fb.run(date(2026, 12, 19))
    s = _open()
    assert set(s) == {("AAA", "upside")} and s["AAA", "upside"]["state"] == "changed"      # second jump is news; the quadrant change is over


def test_no_comparison_across_a_gap_or_without_history():
    _card("AAA", "2026-11-27", 10, 60)          # two weeks earlier
    _card("AAA", "2026-12-11", -40, 10)
    _card("BBB", "2026-12-11", 10, 60)
    r = fb.run(TODAY)
    assert _open() == {} and all(x["prev"] is None and x["upside_change"] is None for x in r["items"])


def test_missing_stale_and_unverified_are_named():
    _card("AAA", "2026-12-04", 200, 60, "düşük")
    _card("AAA", "2026-12-11", 260, 60, "düşük")
    r = fb.run(TODAY)
    assert _open()["AAA", "upside"]["severity"] == 1 and r["items"][0]["verified"] is False
    assert any(m.startswith("AAA") and "doğrulanamadı" in m for m in r["missing"]) and "BBB: karne yok" in r["missing"]
    _card("BBB", "2026-12-11", None, 60)
    assert any(m.startswith("BBB: adil değer") for m in fb.compute(TODAY)["missing"])
    late = fb.run(date(2026, 12, 25))
    assert late["items"] == [] and any("karne eski" in m for m in late["missing"])
    assert ("AAA", "upside") in _open()                                         # an old card does not mean the condition ended


def test_unfollowed_stock_is_closed(monkeypatch):
    _card("AAA", "2026-12-04", 10, 60)
    _card("AAA", "2026-12-11", 40, 60)
    fb.run(TODAY)
    assert _open()
    monkeypatch.setattr(fb, "book", lambda: (set(), {"BBB"}))
    fb.run(TODAY)
    assert _open() == {}


def test_context_block_and_cli(capsys):
    assert fb.context_block()["signal"] is None
    day = date.today().isoformat()
    _card("AAA", day, 10, 60)
    assert cli.main(["fairvalue", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["quadrants"]["ucuz_guclu"] == ["AAA"]
    b = fb.context_block()
    assert b["signal"] == "green" and b["next_check"] and [x["symbol"] for x in b["metrics"]["held"]] == ["AAA"]
    assert cli.main(["fairvalue"]) == 0 and "Ucuz ve Güçlü" in capsys.readouterr().out


def test_unverified_values_stay_out_of_quadrants_average_and_signals():
    _card("AAA", "2026-12-04", 10, 60)
    _card("AAA", "2026-12-11", -10, 60, "düşük")          # low confidence, close to the price
    _card("BBB", "2026-12-04", 90, 60)
    _card("BBB", "2026-12-11", 101, 40)                   # fair confidence, too far from the price
    r = fb.run(TODAY)
    assert sorted(r["unverified"]) == ["AAA", "BBB"] and not any(r["quadrants"].values()) and r["average"] == {"n": 0, "upside": None}
    assert {k for k in _open()} == {("AAA", "upside")} and _open()["AAA", "upside"]["severity"] == 1
    h = fb.history({"AAA", "BBB"}, today=TODAY)
    assert [(a["n"], a["upside"]) for a in h["average"]] == [(2, 50.0), (0, None)] and [x["verified"] for x in h["by_symbol"]["BBB"]] == [True, False]


def test_page(monkeypatch):
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    c = TestClient(app)
    assert "Henüz adil değer kaydı yok" in c.get("/portfolio/adil-deger").text
    day = date.today().isoformat()
    _card("AAA", day, 10, 60)
    _card("BBB", day, 400, 60, "düşük")
    fb.run()
    c.cookies.set("lang", "en")
    t = c.get("/portfolio/adil-deger").text
    svg = t[t.index("<svg viewBox"):t.index("</svg>", t.index("<svg viewBox"))]
    assert "AAA" in svg and "BBB" not in svg and "Unconfirmed" in t and "\x02" not in t
