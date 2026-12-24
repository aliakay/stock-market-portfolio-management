"""Macro dashboard: transforms, surprises, thresholds, scenarios, missing data."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, macro_dash as md, signals
from borsa_radar.util import iso, utcnow


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


def _put(series, rows):
    with db.tx() as c:
        c.executemany("INSERT OR REPLACE INTO macro_series(series, day, value, fetched_at) VALUES (?,?,?,'t')", [(series, d, v) for d, v in rows])


def _months(vals, end=(2026, 11)):
    y, m = end
    out = []
    for v in reversed(vals):
        out.append((f"{y}-{m:02d}-01", v))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def _days(vals, end=None, step=1):
    end = end or date.today()
    return [((end - timedelta(days=step * (len(vals) - 1 - i))).isoformat(), v) for i, v in enumerate(vals)]


def test_transforms_do_not_bridge_a_missing_month():
    obs = _months([100.0] * 12 + [103.0])
    assert md.transform(obs, "yoy") == [("2026-11-01", pytest.approx(3.0))]
    assert md.transform(obs, "diff")[-1] == ("2026-11-01", 3.0)
    gap = obs[:-2] + obs[-1:]                                        # October was never published
    assert md.transform(gap, "mom")[-1][0] == "2026-09-01"
    assert md.transform(obs[1:], "yoy") == []


def test_change_and_percentile():
    xs = _days([1.0, 2.0, 3.0, 4.0], end=date(2026, 12, 1), step=7)
    assert md.change(xs, 7) == 1 and md.change(xs, 8) == 2 and md.change(xs, 91) is None
    p, years = md.percentile10(xs)
    assert p == 100 and years < 0.1


def test_surprise_is_measured_against_the_rules_own_misses():
    calm = [100.0 + (i % 2) for i in range(40)]
    x = md.surprise("ICSA", _days(calm + [100.5], step=7))
    assert x["expected"] == 100.5 and x["z"] == 0
    hot = md.surprise("ICSA", _days(calm + [110.0], step=7))
    assert hot["z"] > 1
    assert md.surprise("ICSA", _days([1.0] * 5, step=7)) is None      # not enough history to judge


@pytest.mark.parametrize("series,vals,key,sev,crossed", [
    ("BAMLH0A0HYM2", [3.0] * 20 + [3.5], "hy_spread", 3, "hy_20d>=+50bp"),
    ("DGS2", [4.0] * 5 + [4.25], "y2_week", 2, "2y_week>=+25bp"),
    ("DGS2", [4.0] * 5 + [3.75], "y2_week", 2, "2y_week<=-25bp"),
    ("NFCI", [-0.1, 0.05], "nfci_sign", 3, "nfci>0"),
    ("NFCI", [0.1, -0.05], "nfci_sign", 3, "nfci<0"),
])
def test_thresholds(series, vals, key, sev, crossed):
    f, checked = md.found({series: _days(vals)})
    assert [(x["key"], x["severity"], x["crossed"]) for x in f] == [(key, sev, crossed)] and ("", key) in checked


def test_below_thresholds_and_missing_series_say_nothing():
    f, checked = md.found({"BAMLH0A0HYM2": _days([3.0] * 20 + [3.49]), "DGS2": _days([4.0] * 5 + [4.24]), "NFCI": _days([-0.2, -0.1])})
    assert f == [] and checked == {("", "hy_spread"), ("", "y2_week"), ("", "nfci_sign")}
    assert md.found({}) == ([], set())


def test_second_surprise_in_a_row_is_news_again():
    base = [100.0 + (i % 2) for i in range(40)]
    states = []
    for extra in ([120.0], [120.0, 140.0]):
        f, checked = md.found({"ICSA": _days(base + extra, end=date(2026, 12, 5) + timedelta(days=7 * len(extra)), step=7)})
        signals.sync(md.KIND, f, checked)
        states.append(signals.list_(kind="macro")[0]["state"])
    assert states == ["new", "changed"]


def test_scenarios_for_the_next_release():
    _put("CPILFESL", _months([100 * 1.002 ** i * (1 + 0.0004 * (i % 3)) for i in range(60)]))
    _put("DFEDTARU", _days([4.25] * 3))
    _put("DGS2", _days([4.0] * 10))
    for k, d in (("cpi", 5), ("cpi", 33), ("fomc", 10), ("nfp", 90)):
        db.execute("INSERT INTO macro_calendar(key, name, release_at, importance) VALUES (?, ?, ?, 5)", (k, k.upper(), iso(utcnow() + timedelta(days=d))))
    up = md.upcoming({s: md.load(s) for s in md.SERIES})
    assert [u["release"] for u in up] == ["cpi", "fomc"]
    c = up[0]
    assert len(c["scenarios"]) == 3 and c["scenarios"][2]["below"] < c["expected"]["value"] < c["scenarios"][0]["above"]
    assert up[1]["expected"]["y2_minus_policy_bp"] == -25 and len(up[1]["scenarios"]) == 3


def test_run_with_one_source_down(monkeypatch, capsys):
    def fred(s, start):
        if s == "WALCL":
            raise RuntimeError("HTTP 500")
        return _days([4.0 + i / 1000 for i in range(900)]) if s in ("DGS2", "DGS10") else []
    monkeypatch.setattr(md, "_fred", fred)
    monkeypatch.setattr(md, "_yahoo", lambda s, start: _days([20.0] * 5, end=date.today() - timedelta(days=30)))
    assert md.context_block()["signal"] is None                       # nothing stored yet
    assert cli.main(["macro", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["fetch_errors"] == {"WALCL": "HTTP 500"} and len(r["panels"]) == 8
    s = {i["series"]: i for p in r["panels"] for i in p["series"]}
    assert s["DGS2"]["pct_10y"] == 100 and s["DGS2"]["signal"] == "red" and s["WALCL"]["value"] is None and s["^VIX"]["stale"] and s["^VIX"]["signal"] is None
    assert any("Fed bilançosu" in m for m in r["missing"]) and any("VIX" in m and "eski" in m for m in r["missing"])
    b = md.context_block()
    assert b["signal"] == "yellow" and b["next_check"]   # a red panel is a state, not an event: the block stays yellow
    assert len(b["metrics"]["panels"]) == 8


def test_since_yesterday_names_new_revised_and_recoloured(monkeypatch):
    t = date.today()
    _put("DGS10", _days([4.0] * 899 + [3.0]))
    _put("DGS2", _days([4.0] * 5, end=t - timedelta(days=1)))
    r = md.compute()
    assert r["since_yesterday"] == {"since": None, "items": []} and any("önceki günün" in m for m in r["missing"])
    md.snapshot(r["panels"], t - timedelta(days=1))
    md.snapshot(r["panels"], t)                                            # today's own record is never the comparison
    assert md.compute()["since_yesterday"] == {"since": (t - timedelta(days=1)).isoformat(), "items": []}
    _put("DGS10", [((t + timedelta(days=1)).isoformat(), 4.6)])
    _put("DGS2", [((t - timedelta(days=1)).isoformat(), 4.1)])
    x = {i["series"]: i for i in md.compute()["since_yesterday"]["items"]}
    assert x["DGS10"]["kind"] == "new" and x["DGS10"]["change"] == 1.6 and x["DGS10"]["colour_changed"] and x["DGS2"]["kind"] == "revised"


def test_page_shows_eight_panels(monkeypatch):
    from fastapi.testclient import TestClient
    from borsa_radar import market
    from borsa_radar.web.app import app
    monkeypatch.setattr(market, "quotes", lambda s: {})
    c = TestClient(app)
    assert "Makro pano henüz hesaplanmadı" in c.get("/macro").text
    _put("DGS10", _days([4.0 + i / 1000 for i in range(900)]))
    db.execute("INSERT INTO macro_calendar(key, name, release_at, importance) VALUES ('fomc', 'FOMC', ?, 5)", (iso(utcnow() + timedelta(days=5)),))
    c.cookies.set("lang", "en")
    t = c.get("/macro").text
    assert t.count('class="panel mp-') == 8 and "What changed since yesterday" in t and "scenarios" in t and "\x02" not in t
