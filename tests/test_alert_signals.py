"""Fired price alerts and triggered thesis rules become signals, with Telegram off as well."""

import json

import pytest

from borsa_radar import alerts, cli, db, market, notifier, portfolio, prices, regime, signals, thesis

DAYS = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"]


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()
    db.set_setting("telegram_enabled", "0")
    monkeypatch.setattr(prices, "refresh", lambda *a, **k: {})
    monkeypatch.setattr(notifier, "send_telegram", lambda *a, **k: pytest.fail("no Telegram message in these tests"))
    portfolio.invalidate()
    yield
    portfolio.invalidate()


@pytest.fixture
def on(monkeypatch):
    """on(day, price): it is that New York day, the calendar reaches it and AAA trades at `price`."""
    def go(day, px=90.0):
        monkeypatch.setattr(alerts, "_ny_day", lambda: day)
        monkeypatch.setattr(alerts, "utcnow_iso", lambda: day + "T15:00:00+00:00")
        monkeypatch.setattr(market, "quotes", lambda syms: {s: {"price": px, "change_pct": 0.0} for s in syms})
        with db.tx() as c:
            c.executemany("INSERT OR IGNORE INTO prices_daily(symbol, day, close, source, updated_at) VALUES ('SPY', ?, 100, 't', 't')", [(d,) for d in DAYS if d <= day])
    return go


def _open():
    return [(s["key"], s["state"]) for s in signals.list_(kind="price_alert")]


def _fired_row(sym, day):
    aid = alerts.add(sym, "below", 100)
    db.execute("UPDATE price_alerts SET active = 0, fired_at = ?, fired_value = 95 WHERE id = ?", (day + "T15:00:00+00:00", aid))
    return aid


def test_one_shot_alert_is_news_once_and_closes_after_five_trading_days(on, capsys):
    on(DAYS[0])
    aid = alerts.add("AAA", "below", 100, note="test notu")
    assert alerts.check_live() == 1 and alerts.list_() == []
    assert notifier.flush() == 0 and db.query_one("SELECT status FROM notifications")["status"] == "queued"        # Telegram path unchanged
    assert cli.main(["signals", "--since", "last", "--json", "--mark-read"]) == 0
    s = json.loads(capsys.readouterr().out)["signals"]
    assert [(x["kind"], x["symbol"], x["key"], x["severity"], x["value"], x["threshold"], x["crossed"]) for x in s] == [("price_alert", "AAA", f"alarm:{aid}", 3, 90, 100, "fired:" + DAYS[0])]
    assert s[0]["payload"]["note"] == "test notu" and s[0]["payload"]["fired_at"].startswith(DAYS[0]) and s[0]["payload"]["at"]
    assert signals.report("last")["count"] == 0
    on(DAYS[4])
    alerts.check_close()
    assert _open() == [(f"alarm:{aid}", "new")]
    on(DAYS[5])
    alerts.check_close()
    assert _open() == [] and [x["state"] for x in signals.report("last")["signals"]] == ["resolved"]


def test_repeating_alert_is_news_again_the_next_day(on):
    on(DAYS[0])
    aid = alerts.add("AAA", "below", 100, repeat=True)
    alerts.check_live()
    signals.mark_read()
    alerts.check_live()                                              # same day: silent
    assert signals.report("last")["count"] == 0
    on(DAYS[1], 80.0)
    alerts.check_live()
    s = signals.report("last")["signals"]
    assert [(x["state"], x["crossed"], x["value"]) for x in s] == [("changed", "fired:" + DAYS[1], 80)]
    on(DAYS[5])
    alerts.check_close()
    assert _open() == [(f"alarm:{aid}", "changed")]                  # counted from the last firing


def test_deleting_an_alert_closes_its_signal(on):
    on(DAYS[0])
    aid = alerts.add("AAA", "below", 100)
    alerts.check_live()
    alerts.remove(aid)
    assert _open() == []


def test_setting_off_writes_no_signal(on):
    on(DAYS[0])
    db.set_setting("price_alerts", "0")
    alerts.add("AAA", "below", 100)
    assert alerts.check_live() == 1
    alerts.check_close()
    assert _open() == [] and not db.query("SELECT 1 FROM notifications")


def test_backfill_once_for_recent_alerts_telegram_never_sent(on):
    on(DAYS[11])
    old, sent, lost, off = _fired_row("OLD", DAYS[1]), _fired_row("SNT", DAYS[9]), _fired_row("LST", DAYS[2]), _fired_row("OFF", DAYS[9])
    for sym, status in (("SNT", "sent"), ("OFF", "queued")):
        db.execute("INSERT INTO notifications(kind, text, status, created_at) VALUES ('price_alert', ?, ?, ?)",
                   (f"🔔 <b>Fiyat alarmı · {sym}</b>\n{sym} 100$ altına inerse → şu an 95,00$ (anlık)", status, DAYS[9] + "T15:00:00+00:00"))
    alerts.check_close()
    assert {k for k, _ in _open()} == {f"alarm:{lost}", f"alarm:{off}"}      # the 10th trading day back counts; it stays open 5 days from now
    assert old and sent
    signals.resolve("price_alert", "LST", f"alarm:{lost}")
    _fired_row("NEW", DAYS[10])
    alerts.check_close()
    assert {k for k, _ in _open()} == {f"alarm:{off}"}


# ── thesis rules ──

@pytest.fixture
def close(monkeypatch):
    monkeypatch.setattr(regime, "latest", lambda *a, **k: None)
    px = {}
    monkeypatch.setattr(thesis, "_ctx", lambda: {"close": lambda s: px.get(s), "pos": {}, "regime": None})
    return px


def test_thesis_rule_life_cycle(close):
    close["AAA"] = ("2026-12-01", 100.0)
    tid = thesis.add("AAA", "uydurma tez", rules=["stop 95", "hedef 120"])
    stop, target = (f"rule:{r['id']}" for r in thesis.get(tid)["rules"])
    get = lambda: {s["key"]: (s["severity"], s["state"]) for s in signals.list_(kind="thesis")}  # noqa: E731
    thesis.daily_job()
    assert get() == {}
    close["AAA"] = ("2026-12-02", 90.0)
    thesis.daily_job()
    assert get() == {stop: (3, "new")}
    assert db.query_one("SELECT COUNT(*) n FROM notifications WHERE kind = 'thesis'")["n"] == 1
    del close["AAA"]                                                 # no price: unknown keeps the signal
    thesis.daily_job()
    assert thesis.get(tid)["rules"][0]["status"] == "unknown" and get() == {stop: (3, "new")}
    close["AAA"] = ("2026-12-04", 125.0)
    thesis.daily_job()
    assert get() == {target: (2, "new")}
    thesis.close(tid)
    thesis.daily_job()
    assert get() == {}
