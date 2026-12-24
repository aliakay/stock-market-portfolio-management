"""VIX term structure, VVIX, index IV Rank: labels, same-day rule, thresholds, missing data, CLI."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, config, db, prices, protect, pulse, signals


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


def _put(sym, vals, end=None):
    end = end or date.today()
    with db.tx() as c:
        c.executemany("INSERT OR REPLACE INTO prices_daily(symbol, day, close, source, updated_at) VALUES (?,?,?,'t','t')",
                      [(sym, (end - timedelta(days=len(vals) - 1 - i)).isoformat(), v) for i, v in enumerate(vals)])


def _open():
    return {s["key"]: s["severity"] for s in signals.list_(kind=pulse.VOL_KIND)}


@pytest.mark.parametrize("v,label", [((12, 15, 18), "contango"), ((30, 25, 22), "backwardation"), ((20, 18, 19), "karisik"), ((15, 15, 18), "karisik")])
def test_curve_label(v, label):
    assert pulse.curve_label(*v) == label


def test_thresholds_and_life_cycle(monkeypatch):
    for s, v in (("^VIX9D", 30), ("^VIX", 25), ("^VIX3M", 22), ("^VIX6M", 21), ("^VVIX", 100.5)):
        _put(s, [15, v])
    pulse.vol_run(fetch=False)
    assert _open() == {"curve": 3, "vvix": 2, "vix20": 2}
    for s, v in (("^VIX9D", 18), ("^VIX", 20), ("^VIX3M", 22), ("^VIX6M", 23), ("^VVIX", 100)):
        _put(s, [v], end=date.today() + timedelta(days=1))
    pulse.vol_run(fetch=False)
    assert _open() == {}                                                  # exactly on a threshold is not above it


def test_points_of_different_days_are_not_mixed():
    _put("^VIX9D", [30], end=date.today() - timedelta(days=1))
    _put("^VIX", [12, 25])
    _put("^VIX3M", [18, 22])
    r = pulse.vol_compute()
    assert r["as_of"] == (date.today() - timedelta(days=1)).isoformat() and r["points"]["vix"] == 12 and r["points"]["vvix"] is None
    assert any("VVIX" in m for m in r["missing"]) and any("SPY IV Rank" in m for m in r["missing"]) and r["vix_rank_1y"] is None


def test_missing_curve_does_not_close_an_open_signal():
    for s, v in (("^VIX9D", 30), ("^VIX", 25), ("^VIX3M", 22)):
        _put(s, [v])
    pulse.vol_run(fetch=False)
    db.execute("DELETE FROM prices_daily WHERE symbol = '^VIX9D'")
    r = pulse.vol_run(fetch=False)
    assert r["curve"] is None and "curve" in _open()


def test_ranks():
    assert pulse.iv_rank([10, 30, 20]) == 50 and pulse.iv_rank([5, 5]) is None
    _put("^VIX", [10 + (i % 21) for i in range(250)])
    assert pulse.vol_compute()["vix_rank_1y"]["days"] == 250
    for i in range(20):
        db.execute("INSERT INTO iv_history VALUES (?,?,?)", (pulse.IV_KEY, f"2026-11-{i + 1:02d}", 0.10 + i / 100))
    db.execute("INSERT INTO iv_history VALUES ('SPY','2026-12-01',0.9)")   # the nearest-expiry value of the stock hub is another series
    r = pulse.vol_compute()["spy_iv_rank"]
    assert (r["rank"], r["iv_pct"], r["days"]) == (100, 29.0, 20)


def test_index_iv_is_the_strike_at_the_price(monkeypatch):
    ch = {"spot": 500, "calls": [{"strike": 500, "iv": 0.2}, {"strike": 520, "iv": 0.1}], "puts": [{"strike": 500, "iv": 0.22}, {"strike": 480, "iv": 0.3}]}
    assert pulse.atm_iv(ch) == pytest.approx(0.21)
    assert pulse.atm_iv(ch | {"puts": [{"strike": 500, "iv": 0.00001}]}) is None and pulse.atm_iv(ch | {"spot": 700}) is None
    monkeypatch.setattr(protect, "index_chain", lambda s: protect.sd.Fetched(ch, "2026-12-01T20:00:00+00:00", "x"))
    pulse.store_index_iv()
    assert dict(db.query_one("SELECT * FROM iv_history")) == {"symbol": pulse.IV_KEY, "day": "2026-12-01", "atm_iv": pytest.approx(0.21)}
    monkeypatch.setattr(protect, "index_chain", lambda s: protect.sd.Fetched(ch, "2026-12-02T20:00:00+00:00", "x", stale=True))
    assert pulse.store_index_iv() is None


def test_cli_and_block(capsys, monkeypatch):
    assert pulse.vol_context_block()["signal"] is None
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: 1 / 0)          # Yahoo down: the stored closes still answer
    for s, v in (("^VIX9D", 12), ("^VIX", 15), ("^VIX3M", 18), ("^VIX6M", 20), ("^VVIX", 80)):
        _put(s, [v, v])
    assert cli.main(["vol", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["curve"] == "contango"
    assert cli.main(["vol", "--no-fetch"]) == 0 and "contango" in capsys.readouterr().out
    b = pulse.vol_context_block()
    assert b["signal"] == "green" and set(config.VOL_TERM) <= set(config.market_universe())
