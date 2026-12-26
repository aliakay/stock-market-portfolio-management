"""Speaker scorecard: start price after the publication day, repeats, excess over SPY, limits, missing prices, CLI. Made-up data."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, prices, signals, youtube as yt, yt_score as ys

CAL = [d.isoformat() for d in (date(2026, 1, 5) + timedelta(days=i) for i in range(70)) if d.weekday() < 5]      # Monday 5 January onwards


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    yt.ensure_channels()
    _bars("SPY", {})


@pytest.fixture(autouse=True)
def fetched(monkeypatch):
    calls = []
    monkeypatch.setattr(prices, "refresh", lambda syms, **kw: calls.append(list(syms)) or {})
    return calls


def _bars(sym, change, days=CAL, updated="2026-12-01"):
    """100 every day except the indexes in `change`."""
    with db.tx() as c:
        c.executemany("INSERT INTO prices_daily(symbol, day, close, source, updated_at) VALUES (?,?,?,'t',?)", [(sym, d, change.get(i, 100.0), updated) for i, d in enumerate(days)])


def _video(i, sym="AAA", tone="olumlu", ch=0, hour="15:00", n=0, own=None):
    """A video on the i-th session of the calendar."""
    an = {"stocks": [{"symbol": sym, "tone": tone}] if sym else [], "own_trades": own or []}
    db.execute("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, first_seen, status, analysis) VALUES (?,?,'t','u',?,'t','done',?)",
               (f"v{i}-{ch}-{n}-{sym}", yt.CHANNELS[ch][0], f"{CAL[i]}T{hour}:00+00:00", json.dumps(an, ensure_ascii=False)))


def test_close_of_the_publication_day_is_never_used():
    _bars("AAA", {0: 50.0, 1: 100.0, 6: 110.0})                    # published on day 0 before the close: the jump to day 1 is not the speaker's
    _video(0)
    c = ys.report()["calls"][0]
    assert (c["start_day"], c["start_close"]) == (CAL[1], 100.0)
    assert c["results"]["5"] == {"verdict": "isabet", "excess_pct": 10.0, "end": CAL[6]}


def test_publication_day_is_the_new_york_day():
    _bars("AAA", {})
    _video(1, hour="02:00")                                        # 21:00 of the evening before in New York
    assert ys.report()["calls"][0]["start_day"] == CAL[1]


def test_excess_over_spy_and_direction():
    db.execute("UPDATE prices_daily SET close = 105 WHERE symbol = 'SPY' AND day = ?", (CAL[6],))
    _bars("AAA", {6: 110.0})
    _bars("BBB", {6: 106.0})
    _bars("CCC", {6: 95.0})
    _video(0, "AAA")
    _video(0, "BBB")
    _video(0, "CCC", "olumsuz")
    _video(0, "DDD", "nötr")
    r = ys.report()
    got = {c["symbol"]: (c["results"]["5"]["excess_pct"], c["results"]["5"]["verdict"]) for c in r["calls"]}
    assert got == {"AAA": (5.0, "isabet"), "BBB": (1.0, "yonsuz"), "CCC": (-10.0, "isabet")}
    s = r["channels"][0]["horizons"]["5"]
    assert (s["n"], s["hit_pct"], s["avg_excess_pct"], s["status"]) == (3, 100.0, 5.33, "yetersiz")
    assert ys.verdict(2.0) == "yonsuz" and ys.verdict(-2.01) == "yanlis"


def test_repeats_count_once():
    _bars("AAA", {})
    for i in (0, 3, 10, 11, 12):                                   # 11 is more than 10 sessions after the counted call; 12 repeats that one
        _video(i)
    _video(3, tone="olumsuz", n=1)                                 # the other direction is another call
    _video(3, ch=1)                                                # and so is another channel
    r = ys.report()
    assert sorted((c["channel"], c["call"], c["published"]) for c in r["calls"]) == sorted(
        [(yt.CHANNELS[0][2], "olumlu", CAL[0]), (yt.CHANNELS[0][2], "olumlu", CAL[11]), (yt.CHANNELS[0][2], "olumsuz", CAL[3]), (yt.CHANNELS[1][2], "olumlu", CAL[3])])
    assert r["repeats_not_counted"] == 3


def test_only_channels_with_enough_results_are_ranked():
    for k in range(20):
        sym = "A" + chr(65 + k)
        _bars(sym, {21: 110.0})
        _video(0, sym)
        if k < 19:
            _video(0, sym, ch=1)
    r = ys.report()
    assert [(x["channel"], x["rank"], x["horizons"]["20"]["n"], x["horizons"]["20"]["status"]) for x in r["channels"]] == [
        (yt.CHANNELS[0][2], 1, 20, "yeterli"), (yt.CHANNELS[1][2], None, 19, "yetersiz")]
    assert signals.list_() == []


def test_own_trades_are_a_separate_table():
    _bars("AAA", {6: 90.0})
    _video(0, None, own=[{"symbol": "AAA", "action": "sattı"}, {"symbol": "AAA (OPSİYON)", "action": "aldı"}])
    r = ys.report()
    assert r["channels"] == [] and r["own_trades"][0]["horizons"]["5"]["isabet"] == 1
    assert any("hisse sembolü değil" in m for m in r["missing"])


def test_missing_prices_are_named_and_fetched(fetched):
    _bars("OLD", {}, CAL[:3])
    _bars("AAA", {})
    _video(0, "NONE")
    _video(0, "OLD")
    _video(0, "SPY")
    _video(0, "AAA")
    _video(len(CAL) - 1, "NEW")                                    # no session after it yet
    r = ys.report()
    v = {c["symbol"]: c["results"]["5"]["verdict"] for c in r["calls"]}
    assert v == {"NONE": "fiyat_yok", "OLD": "fiyat_yok", "AAA": "yonsuz", "NEW": "bekliyor"}
    text = " ".join(r["missing"])
    assert "NONE" in text and "OLD" in text and "SPY için 1" in text
    assert ys.refresh_missing() == ["NEW", "NONE", "OLD"] and fetched == [["NEW", "NONE", "OLD"]]


def test_split_after_the_call_is_not_measured_on_mixed_closes():
    _bars("AAA", {}, updated="2026-01-06")
    db.execute("INSERT INTO splits VALUES ('AAA', ?, 10)", (CAL[4],))
    _video(0)
    r = ys.report()
    assert r["calls"][0]["results"]["5"]["verdict"] == "fiyat_yok" and "bölünme" in r["missing"][0]
    db.execute("UPDATE prices_daily SET updated_at = '2026-12-01' WHERE symbol = 'AAA'")       # downloaded again after the split
    assert ys.report()["calls"][0]["results"]["5"]["verdict"] == "yonsuz"


def test_cli_and_empty_database(capsys):
    assert cli.main(["yt", "karne", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["channels"] == []
    _bars("AAA", {})
    _video(0)
    assert cli.main(["yt", "karne"]) == 0 and "yetersiz" in capsys.readouterr().out
