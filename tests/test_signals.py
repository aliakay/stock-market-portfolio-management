"""Signal life cycle, the read cursor and the common context block shape."""

import json

import pytest

from borsa_radar import cli, context, db, i18n, prices, signals


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


def _emit(sev=2, crossed="x>=1", value=1.0, sym="AAA", key="k"):
    return signals.emit("t", sym, key, sev, "başlık", value=value, threshold=1, crossed=crossed, as_of="2026-12-01")


def test_life_cycle_new_ongoing_changed_resolved_and_new_again():
    assert _emit(value=1.0) == "new"
    first = signals.list_()[0]
    assert _emit(value=1.5) == "ongoing"
    s = signals.list_()[0]
    assert (s["value"], s["prev_value"], s["first_seen"], s["changed_at"]) == (1.5, 1.0, first["first_seen"], first["changed_at"])
    assert _emit(sev=3) == "changed"
    assert _emit(sev=3, crossed="x>=2") == "changed"
    assert signals.resolve("t", "AAA", "k") is True
    assert signals.resolve("t", "AAA", "k") is False
    assert signals.list_() == []
    assert _emit() == "new"
    assert signals.list_()[0]["first_seen"] > first["first_seen"]


def test_empty_symbol_stays_unique():
    assert _emit(sym=None) == "new"
    assert _emit(sym="") == "ongoing"
    assert _emit(sym=None) == "ongoing"
    assert db.query_one("SELECT COUNT(*) n FROM signals")["n"] == 1
    assert signals.list_()[0]["symbol"] is None


def test_sync_resolves_only_what_was_checked():
    _emit(sym="AAA")
    _emit(sym="BBB")
    out = signals.sync("t", [], checked={("AAA", "k")})          # BBB had no data today: its signal must survive
    assert out["resolved"] == 1
    assert [s["symbol"] for s in signals.list_()] == ["BBB"]
    signals.sync("t", [{"symbol": "CCC", "key": "k", "severity": 1, "headline": "h"}])
    assert [s["symbol"] for s in signals.list_()] == ["CCC"]


def test_read_cursor_shows_each_change_once():
    _emit()
    r = signals.report("last", mark=True)
    assert r["count"] == 1 and r["counts"]["new"] == 1
    assert signals.report("last")["count"] == 0
    _emit(value=9)                                               # ongoing is not news
    assert signals.report("last")["count"] == 0
    assert signals.report()["count"] == 1                        # but it is still open
    signals.resolve("t", "AAA", "k")
    assert [s["state"] for s in signals.report("last")["signals"]] == ["resolved"]


def test_min_severity_says_what_it_hides(capsys):
    _emit(sev=1, key="a")
    _emit(sev=4, key="b")
    assert cli.main(["signals", "--since", "last", "--min-severity", "3", "--json", "--mark-read"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["count"] == 1 and d["hidden_below_min_severity"] == 1 and d["signals"][0]["signal"] == "red"
    assert signals.read_at() == d["as_of"]
    assert cli.main(["signals", "--since", "dün"]) == 1


def test_context_has_the_unread_block_and_never_leaks_markers():
    with i18n.language(i18n.DEFER):                              # as a scheduler job writes it
        signals.emit("t", None, "k", 3, i18n._tr("{0} gün önce", 3), crossed="x")
    snap = context.snapshot()
    b = snap["signals_unread"]
    for k in ("as_of", "source", "signal", "severity", "headline", "metrics", "changes_since_last", "thresholds_crossed", "next_check", "missing"):
        assert k in b
    assert b["signal"] == "red" and b["metrics"]["unread"] == 1
    text = context.dumps(snap)
    assert "3 gün önce" in text and "\\u0002" not in text


def test_block_takes_the_worst_open_severity():
    _emit(sev=3)
    b = signals.block(kinds="t", as_of="2026-12-01", source="s", severity=0, headline="h", metrics={}, next_check=None)
    assert b["signal"] == "red" and b["thresholds_crossed"][0]["crossed"] == "x>=1" and b["changes_since_last"][0]["state"] == "new"


def test_split_factor_cache_is_used(monkeypatch):
    calls = []
    monkeypatch.setattr(prices, "split_factors", lambda s: calls.append(s) or [("2026-06-01", 10.0)])
    cache = {}
    assert prices.split_factor_after("AAA", "2026-01-01", cache) == 10
    assert prices.split_factor_after("AAA", "2026-07-01", cache) == 1
    assert calls == ["AAA"]
