"""Kalshi prediction markets: Fed decision odds, rate-cut count, CPI / jobs / unemployment / GDP / recession.

Probabilities = bid/ask midpoint (fallback last price). Big moves (>= 10 pts in ~24h) become macro events.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

import httpx

from .. import db
from ..util import fmt_local, iso, parse_dt, sha, tr_n, utcnow
from ..i18n import N_, _tr

log = logging.getLogger(__name__)
BASE = "https://api.elections.kalshi.com/trade-api/v2"

# series -> (Turkish label, how many upcoming events to keep, kind)
SERIES = {
    "KXFEDDECISION": (N_("Fed kararı"), 2, "categorical"),
    "KXRATECUTCOUNT": (N_("Yıl içi faiz indirimi sayısı"), 1, "categorical"),
    "KXCPIYOY": (N_("CPI yıllık"), 1, "ladder"),
    "KXCPI": (N_("CPI aylık"), 1, "ladder"),
    "KXPAYROLLS": (N_("Tarım dışı istihdam"), 1, "ladder"),
    "KXU3": (N_("İşsizlik oranı"), 1, "ladder"),
    "KXGDP": (N_("GSYİH büyümesi"), 1, "ladder"),
    "KXRECSSNBER": (N_("Resesyon"), 1, "categorical"),
}
SHIFT_PTS = 0.10
SHIFT_SERIES = {"KXFEDDECISION", "KXRECSSNBER", "KXRATECUTCOUNT"}


def _f(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _prob(m: dict) -> float | None:
    bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    last = _f(m.get("last_price_dollars"))
    if bid is not None and ask is not None and 0 < ask - bid <= 0.15:
        return round((bid + ask) / 2, 4)
    return last if last is not None else bid


def collect() -> int:
    now = iso(utcnow())
    n = 0
    for series, (_, keep, _) in SERIES.items():
        try:
            r = httpx.get(f"{BASE}/events", timeout=30, params={
                "series_ticker": series, "status": "open", "with_nested_markets": "true", "limit": 10})
            r.raise_for_status()
            events = sorted(r.json().get("events") or [], key=lambda e: min(
                (m.get("close_time") or "9") for m in (e.get("markets") or [{}])))[:keep]
        except Exception as exc:  # noqa: BLE001
            log.warning("kalshi %s failed: %s", series, exc)
            continue
        for e in events:
            for m in e.get("markets") or []:
                p = _prob(m)
                label = m.get("yes_sub_title") or m.get("subtitle") or m["ticker"]
                db.execute(
                    """INSERT INTO kalshi_markets(market_ticker, event_ticker, series, event_title, label, prob, close_time, updated_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(market_ticker) DO UPDATE SET prob = excluded.prob, label = excluded.label,
                         event_title = excluded.event_title, close_time = excluded.close_time, updated_at = excluded.updated_at""",
                    (m["ticker"], e["event_ticker"], series, e.get("title"), label, p, m.get("close_time"), now),
                )
                if p is not None:
                    db.execute("INSERT OR IGNORE INTO kalshi_history(market_ticker, ts, prob) VALUES (?,?,?)", (m["ticker"], now, p))
                n += 1
    # drop markets of closed events
    db.execute("DELETE FROM kalshi_markets WHERE updated_at < ?", (iso(utcnow() - timedelta(days=2)),))
    db.execute("DELETE FROM kalshi_history WHERE ts < ?", (iso(utcnow() - timedelta(days=60)),))
    _detect_shifts()
    return n


def _detect_shifts() -> None:
    """Create a macro event when a headline probability moves >= 10 pts vs ~24h ago."""
    first_run = db.get_cursor("kalshi_seen") is None
    db.set_cursor("kalshi_seen", "1")
    if first_run:
        return
    ago = iso(utcnow() - timedelta(hours=24))
    for m in db.query(f"SELECT * FROM kalshi_markets WHERE series IN ({','.join('?' * len(SHIFT_SERIES))}) AND prob IS NOT NULL",
                      tuple(SHIFT_SERIES)):
        old = db.query_one("SELECT prob FROM kalshi_history WHERE market_ticker = ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                           (m["market_ticker"], ago))
        if not old or old["prob"] is None:
            continue
        delta = m["prob"] - old["prob"]
        if abs(delta) < SHIFT_PTS:
            continue
        day = utcnow().strftime("%Y-%m-%d")
        title = (_tr("🎲 Kalshi: \"{0} — {1}\" olasılığı %{2:.0f} → %{3:.0f} ({4:+.0f} puan, 24 saat)", m['event_title'], m['label'], old['prob']*100, m['prob']*100, delta*100))
        db.insert_event(
            type="macro", source="Kalshi", title=title, url=f"https://kalshi.com/markets/{m['series'].lower()}",
            body=_tr("Tahmin piyasası olasılık değişimi. Güncel dağılım: {0}", summary_text(m['event_ticker'])),
            published_at=iso(utcnow()), dedupe_key=sha("kalshi-shift", m["market_ticker"], day),
            status="pending", extra={"market": m["market_ticker"], "prob": m["prob"], "prob_24h": old["prob"]},
        )


def implied_median(event_ticker: str) -> tuple[str | None, float | None]:
    """For 'Above X' ladders: threshold where P(above) crosses 50%."""
    rows = db.query("SELECT label, prob FROM kalshi_markets WHERE event_ticker = ? AND prob IS NOT NULL", (event_ticker,))
    pts = []
    for r in rows:
        lab = (r["label"] or "").replace(",", "")
        m = re.search(r"(-?\d+(?:\.\d+)?)", lab)
        if lab.lower().startswith("above") and m:
            pts.append((float(m.group(1)), r["prob"]))
    pts.sort()
    for (x1, p1), (x2, p2) in zip(pts, pts[1:]):
        if p1 >= 0.5 >= p2:
            frac = 0 if p1 == p2 else (p1 - 0.5) / (p1 - p2)
            return (rows[0]["label"] if rows else None), round(x1 + frac * (x2 - x1), 3)
    return None, None


def summary_text(event_ticker: str, top: int = 6) -> str:
    rows = db.query("SELECT label, prob FROM kalshi_markets WHERE event_ticker = ? AND prob IS NOT NULL ORDER BY prob DESC", (event_ticker,))
    return ", ".join(f"{r['label']}: %{r['prob']*100:.0f}" for r in rows[:top])


def overview() -> list[dict]:
    """Grouped data for the UI / digest / research context."""
    out = []
    for series, (label, _, kind) in SERIES.items():
        evs = db.query("SELECT DISTINCT event_ticker, event_title, MIN(close_time) ct FROM kalshi_markets WHERE series = ? GROUP BY event_ticker ORDER BY ct",
                       (series,))
        for e in evs:
            rows = db.query("SELECT * FROM kalshi_markets WHERE event_ticker = ? AND prob IS NOT NULL", (e["event_ticker"],))
            if kind == "categorical":
                items = sorted(rows, key=lambda r: -r["prob"])
            else:
                items = sorted(rows, key=lambda r: r["label"])
            ago = iso(utcnow() - timedelta(hours=24))
            enriched = []
            for r in items:
                old = db.query_one("SELECT prob FROM kalshi_history WHERE market_ticker = ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                                   (r["market_ticker"], ago))
                enriched.append({"label": r["label"], "prob": r["prob"],
                                 "delta": (r["prob"] - old["prob"]) if old and old["prob"] is not None else None})
            med = implied_median(e["event_ticker"])[1] if kind == "ladder" else None
            out.append({"series": series, "label": label, "kind": kind, "event_ticker": e["event_ticker"],
                        "title": e["event_title"], "close": e["ct"], "items": enriched, "median": med})
    return out


# ── odds with their history (`odds --json`, context, daily brief) ──

SOURCE = N_("Kalshi, alış-satış ortası")
# how far before the wanted moment a stored reading may lie; older than that is not "24 hours ago" any more
LOOKBACK = {"24h": (timedelta(hours=24), timedelta(hours=6)), "7d": (timedelta(days=7), timedelta(hours=24))}
STALE = timedelta(hours=3)
CONTEXT_OPTIONS = 5


def _pct(p: float | None) -> float | None:
    return None if p is None else round(p * 100, 1)


def _before(ticker: str, at: datetime, key: str) -> float | None:
    back, slack = LOOKBACK[key]
    r = db.query_one("SELECT prob FROM kalshi_history WHERE market_ticker = ? AND ts <= ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                     (ticker, iso(at - back), iso(at - back - slack)))
    return r["prob"] if r else None


def _option_order(r, kind: str):
    m = re.search(r"-?\d+(?:\.\d+)?", (r["label"] or "").replace(",", ""))
    return (float(m.group()) if m else 0.0, r["label"] or "") if kind == "ladder" else (-(r["prob"] if r["prob"] is not None else -1), r["label"] or "")


def odds() -> dict:
    """Every followed event: each option's probability now, 24 hours and 7 days before the reading. Null = no reading then."""
    events, missing, reads, gaps, empty = [], [], [], dict.fromkeys(LOOKBACK, 0), 0
    for series, (label, _, kind) in SERIES.items():
        rows = db.query("SELECT * FROM kalshi_markets WHERE series = ?", (series,))
        if not rows:
            missing.append(_tr("{0}: açık olay okunmadı", _tr(label)))
        by: dict[str, list] = {}
        for r in rows:
            by.setdefault(r["event_ticker"], []).append(r)
        for ticker, rs in sorted(by.items(), key=lambda x: min(r["close_time"] or "9" for r in x[1])):
            options = []
            for r in sorted(rs, key=lambda r: _option_order(r, kind)):
                old = {k: _before(r["market_ticker"], parse_dt(r["updated_at"]), k) for k in LOOKBACK}
                empty += r["prob"] is None
                for k, v in old.items():
                    gaps[k] += v is None
                options.append({"option": r["label"], "prob_pct": _pct(r["prob"])} | {f"prob_{k}_ago_pct": _pct(v) for k, v in old.items()}
                               | {f"change_{k}_pts": _pct(r["prob"] - v) if v is not None and r["prob"] is not None else None for k, v in old.items()})
            read = max(r["updated_at"] for r in rs)
            reads.append(read)
            events.append({"event": rs[0]["event_title"], "event_ticker": ticker, "series": series, "topic": _tr(label), "kind": kind, "read_at": read,
                           "closes_at": min((r["close_time"] for r in rs if r["close_time"]), default=None), "implied_median": implied_median(ticker)[1] if kind == "ladder" else None, "options": options})
    total = sum(len(e["options"]) for e in events)
    for k, name in (("24h", N_("24 saat")), ("7d", N_("7 gün"))):
        if gaps[k]:
            missing.append(_tr("{0} / {1} seçenekte {2} önceki okuma yok", gaps[k], total, _tr(name)))
    if empty:
        missing.append(_tr("{0} seçeneğin olasılığı yok", empty))
    old = [e["topic"] for e in events if utcnow() - parse_dt(e["read_at"]) > STALE]
    if old:
        missing.append(_tr("3 saatten eski okuma: {0}", ", ".join(old)))
    return {"as_of": max(reads, default=None), "source": _tr(SOURCE), "events": events, "missing": missing,
            "note": _tr("Piyasanın fiyatladığı olasılıktır, tahmin ya da öneri değildir. ladder türünde seçenekler 'bu değerin üstünde' olasılığıdır, toplamı 100 etmez.")}


def context_block() -> dict:
    """The odds in short: the likeliest options of an event, or the steps of a ladder nearest to 50%."""
    from .. import signals
    r = odds()
    if not r["events"]:
        return signals.empty_block(_tr(SOURCE), "run")
    short = []
    for e in r["events"]:
        known = [o for o in e["options"] if o["prob_pct"] is not None]
        top = sorted(known, key=lambda o: abs(o["prob_pct"] - 50) if e["kind"] == "ladder" else -o["prob_pct"])[:CONTEXT_OPTIONS]
        short.append({k: e[k] for k in ("event", "topic", "kind", "read_at", "closes_at", "implied_median")} | {"options": [o for o in known if o in top], "options_total": len(e["options"])})
    lead = next((e for e in short if e["options"] and e["kind"] == "categorical"), None)
    if lead:
        o = lead["options"][0]
        head = _tr("{0}: en olası sonuç {1}, %{2} (24 saat önce %{3}, 7 gün önce %{4}).", lead["event"], o["option"], tr_n(o["prob_pct"], 1), tr_n(o["prob_24h_ago_pct"], 1), tr_n(o["prob_7d_ago_pct"], 1))
    else:
        head = _tr("{0} olayın olasılıkları okundu.", len(short))
    return signals.block(as_of=fmt_local(r["as_of"], "%Y-%m-%d %H:%M"), source=r["source"], severity=0, headline=head, metrics={"events": short}, next_check=None, missing=r["missing"],
                         note=r["note"], how_to_read="borsa-radar odds --json")


def context_text() -> str:
    """Compact text for LLM prompts."""
    lines = []
    for g in overview():
        if g["kind"] == "categorical":
            top = ", ".join(f"{i['label']} %{i['prob']*100:.0f}" for i in g["items"][:4])
            lines.append(f"- {g['label']} ({g['title']}): {top}")
        elif g["median"] is not None:
            lines.append(_tr("- {0} ({1}): piyasa medyan beklentisi ≈ {2}", g['label'], g['title'], g['median']))
    return "\n".join(lines)
