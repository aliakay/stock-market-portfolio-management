"""Price / level alerts ("NVDA 150 altına kapanırsa haber ver").

Conditions:
  below / above            — live quote crosses the level (checked every 15 min in US hours)
  close_below / close_above — daily close (checked after the closing price job)
  move                     — absolute day move ≥ level % (live)
One-shot by default; repeat=1 fires at most once per NY trading day.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from . import config, db, market, portfolio, prices, signals
from .util import fmt_local, iso, parse_dt, tr_n, utcnow_iso
from .i18n import N_, _tr, language, render, text_op

log = logging.getLogger(__name__)

COND_TR = {"below": N_("altına inerse"), "above": N_("üstüne çıkarsa"), "close_below": N_("altında kapanırsa"),
           "close_above": N_("üstünde kapanırsa"), "move": N_("günlük hareketi %{l} aşarsa")}
LIVE = ("below", "above", "move")
KIND = "price_alert"
OPEN_DAYS = 5             # trading days a fired alert stays an open signal
BACKFILL_DAYS = 10
BACKFILL_CURSOR = "alert_signals_backfill"


def label(a: dict) -> str:
    if a["cond"] == "move":
        return _tr("{0} günlük hareketi %{1} aşarsa", a['symbol'], text_op(tr_n(a['level'], 1), "nozero"))
    return _tr("{0} {1}$ {2}", a['symbol'], text_op(tr_n(a['level'], 2), "nozero"), _tr(COND_TR[a['cond']]))


def parse(text: str) -> dict:
    """'NVDA 150 altı', 'NVDA kapanış 150 altı', 'NVDA > 200', 'NVDA %5 hareket', 'NVDA close_below 150'."""
    t = text.strip().replace(",", ".")
    m = re.match(r"^\$?([A-Za-z.\-^=]+)\s+(.*)$", t)
    if not m:
        raise ValueError(_tr("biçim: SEMBOL SEVİYE altı|üstü  ·  SEMBOL kapanış SEVİYE altı  ·  SEMBOL %5 hareket"))
    sym, rest = m.group(1).upper(), m.group(2).lower()
    close = "kapan" in rest or "close" in rest
    num = re.search(r"(\d+(?:\.\d+)?)", rest)
    if not num:
        raise ValueError(_tr("seviye bulunamadı"))
    lvl = float(num.group(1))
    if "hareket" in rest or "move" in rest or "%" in rest and not any(w in rest for w in ("alt", "üst", "<", ">")):
        return {"symbol": sym, "cond": "move", "level": lvl}
    if any(w in rest for w in ("alt", "below", "<", "düş")):
        side = "below"
    elif any(w in rest for w in ("üst", "above", ">", "çık", "geç")):
        side = "above"
    else:
        raise ValueError(_tr("yön belirsiz: 'altı' ya da 'üstü' yaz"))
    return {"symbol": sym, "cond": ("close_" if close else "") + side, "level": lvl}


def add(symbol: str, cond: str, level: float, *, note: str | None = None, repeat: bool = False) -> int:
    if cond not in COND_TR:
        raise ValueError(_tr("bilinmeyen koşul: {0}", cond))
    return db.execute("INSERT INTO price_alerts(symbol, cond, level, note, repeat, created_at) VALUES (?,?,?,?,?,?)",
                      (symbol.upper(), cond, float(level), note, 1 if repeat else 0, utcnow_iso()))


def remove(aid: int) -> None:
    r = db.query_one("SELECT symbol FROM price_alerts WHERE id = ?", (aid,))
    db.execute("DELETE FROM price_alerts WHERE id = ?", (aid,))
    if r:
        signals.resolve(KIND, r["symbol"], f"alarm:{aid}")


def list_(symbol: str | None = None, include_inactive: bool = False) -> list[dict]:
    where, params = [], []
    if symbol:
        where.append("symbol = ?")
        params.append(symbol.upper())
    if not include_inactive:
        where.append("active = 1")
    rows = db.query("SELECT * FROM price_alerts" + (" WHERE " + " AND ".join(where) if where else "") +
                    " ORDER BY active DESC, symbol, level", params)
    return [dict(r) | {"label": label(dict(r))} for r in rows]


def _ny_day() -> str:
    return datetime.now(config.NY_TZ).date().isoformat()


def _value(a: dict, value: float) -> str:
    return f"%{tr_n(value, 1, True)}" if a["cond"] == "move" else f"{tr_n(value, 2)}$"


def _signal(a: dict, value: float, when: str, fired_at: str, day: str) -> None:
    """A fired alert as a signal. `open_from` is the day it was written: a late (backfilled) one stays open just as long."""
    signals.emit(KIND, a["symbol"], f"alarm:{a['id']}", 3, _tr("Fiyat alarmı çaldı: {0} → {1} ({2})", label(a), _value(a, value), when), value=value,
                 threshold=a["level"], crossed=f"fired:{day}", as_of=day,
                 payload={"note": a["note"], "at": fmt_local(fired_at), "fired_at": fired_at, "cond": a["cond"], "repeat": bool(a["repeat"]), "open_from": _ny_day()})


def _telegram_sent(a: dict) -> bool:
    """Did the message of this alert's last firing reach Telegram? It is queued right after fired_at is written."""
    with language("tr"):
        want = label(a)
    rows = db.query("SELECT text FROM notifications WHERE kind = 'price_alert' AND status = 'sent' AND created_at >= ? AND created_at <= ?",
                    (a["fired_at"], iso(parse_dt(a["fired_at"]) + timedelta(minutes=1))))
    return any(want in render(r["text"], "tr") for r in rows)


def _backfill() -> None:
    """Once per database: alerts that fired in the last 10 trading days, before signals existed, and never reached Telegram."""
    if db.get_cursor(BACKFILL_CURSOR):
        return
    if db.get_setting("price_alerts") != "0":
        today = date.fromisoformat(_ny_day())
        days = prices.trading_days((today - timedelta(days=30)).isoformat())[-BACKFILL_DAYS:]
        start = days[0] if days else (today - timedelta(days=14)).isoformat()
        known = {r["key"] for r in db.query("SELECT key FROM signals WHERE kind = ?", (KIND,))}
        for a in list_(include_inactive=True):
            if a["fired_at"] and f"alarm:{a['id']}" not in known and (day := portfolio.ny_day(a["fired_at"])) >= start and not _telegram_sent(a):
                _signal(a, a["fired_value"], _tr("geriye dönük kayıt, {0}", day), a["fired_at"], day)
    db.set_cursor(BACKFILL_CURSOR, utcnow_iso())


def sync_signals() -> None:
    """Close the signals of alerts that fired 5 trading days ago or no longer exist."""
    _backfill()
    ids = {f"alarm:{r['id']}" for r in db.query("SELECT id FROM price_alerts")}
    for s in signals.list_(kind=KIND):
        start = s["payload"]["open_from"]
        if s["key"] not in ids or sum(d > start for d in prices.trading_days(start)) >= OPEN_DAYS:
            signals.resolve(KIND, s["symbol"], s["key"])


def _fire(a: dict, value: float, when: str) -> None:
    if a["repeat"] and a["fired_at"] and a["fired_at"][:10] == _ny_day():
        return
    now = utcnow_iso()
    db.execute("UPDATE price_alerts SET fired_at = ?, fired_value = ?, fired_count = fired_count + 1, active = ? WHERE id = ?",
               (now, value, 1 if a["repeat"] else 0, a["id"]))
    if db.get_setting("price_alerts") == "0":
        return
    from . import notifier
    icon = "🔔"
    notifier.enqueue(_tr("{0} <b>Fiyat alarmı · {1}</b>\n{2} → şu an {3} ({4})", icon, a['symbol'], label(a), _value(a, value), when)
                     + (_tr("\nNot: {0}", a['note']) if a["note"] else "") + f"\n🔗 {config.PUBLIC_BASE_URL}/h/{a['symbol']}", kind="price_alert")
    _signal(a, value, when, now, _ny_day())


def check_live() -> int:
    rows = [a for a in list_() if a["cond"] in LIVE]
    if not rows:
        return 0
    q = market.quotes(sorted({a["symbol"] for a in rows}))
    n = 0
    for a in rows:
        v = q.get(a["symbol"]) or {}
        px, ch = v.get("price"), v.get("change_pct")
        if a["cond"] == "below" and px is not None and px < a["level"]:
            _fire(a, px, _tr("anlık")); n += 1
        elif a["cond"] == "above" and px is not None and px > a["level"]:
            _fire(a, px, _tr("anlık")); n += 1
        elif a["cond"] == "move" and ch is not None and abs(ch) >= a["level"]:
            _fire(a, ch, _tr("anlık")); n += 1
    return n


def check_close() -> int:
    rows = [a for a in list_() if a["cond"] in ("close_below", "close_above")]
    n = 0
    for a in rows:
        last = prices.series(a["symbol"], a["created_at"][:10]).last()
        if not last or last[0] < a["created_at"][:10]:
            continue
        d, px = last
        if a["repeat"] and a["fired_at"] and a["fired_at"][:10] >= d:
            continue
        if (a["cond"] == "close_below" and px < a["level"]) or (a["cond"] == "close_above" and px > a["level"]):
            _fire(a, px, _tr("{0} kapanışı", d)); n += 1
    sync_signals()
    return n
