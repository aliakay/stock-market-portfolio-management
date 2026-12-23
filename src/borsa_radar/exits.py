"""Exit plan per position: a rule label, three price levels and what the exit would mean in dollars.

`borsa-radar exits --json`. The rules are fixed and live in technicals.exit_levels / exit_label:
  watch_level  the nearer of the 20-day average and the 20-day low under the price
  break_level  the 50-day average
  exit_price   chandelier: highest high of 22 days - 3 × ATR(22)
Only complete daily bars count, so a label never flips on an unfinished day.
"""

from __future__ import annotations

import json
import logging

from . import context, db, portfolio, signals, technicals
from .earnings import complete_bars
from .i18n import N_, _tr
from .util import tr_n

log = logging.getLogger(__name__)
KIND = "exits"
NEAR_PCT = 2.0
SOURCE = N_("radar defteri, Yahoo günlük kapanış, radar haberleri")
LABEL_TR = {"tut": N_("Tut"), "stop_siki": N_("Stop sıkı"), "hasar": N_("Hasar")}
WHY_TR = {"below50_falling": N_("50 günlük ortalamanın altında ve ortalama düşüyor"), "below50_by_atr": N_("50 günlük ortalamanın 1 ATR'den fazla altında"),
          "below50": N_("50 günlük ortalamanın altında"), "below20": N_("20 günlük ortalamanın altında"), "far_from_high": N_("52 hafta zirvesinden %25'ten fazla uzakta")}


def book() -> tuple[dict[str, dict], list[str]]:
    """Stock and ETF positions summed over sub-portfolios; options are named, not analysed."""
    agg: dict[str, dict] = {}
    skipped = []
    for p in portfolio.positions():
        if p["asset"] == "option":
            skipped.append(p["symbol"])
        elif p["value"] > 1:
            a = agg.setdefault(p["symbol"], {"qty": 0.0, "cost": 0.0, "value": 0.0, "weight": 0.0})
            a["qty"] += p["qty"] * p["multiplier"]
            a["cost"] += p["cost"]
            a["value"] += p["value"]
            a["weight"] += p["weight"] or 0
    return agg, skipped


def catalyst(symbol: str) -> dict | None:
    """The most important story of the last 48 hours, if any."""
    e = context.events_block(hours=48, min_imp=3, symbol=symbol, limit=1)
    return {k: e[0][k] for k in ("id", "title", "at", "importance", "direction", "summary")} if e else None


def plan(symbol: str, pos: dict, bars: list[dict]) -> dict | None:
    v = technicals.exit_levels(bars)
    if not v:
        return None
    label, why = technicals.exit_label(v)
    px, avg, ex = v["price"], pos["cost"] / pos["qty"], v["exit_price"]
    since = label_since(symbol, label, v["as_of"])
    return {"symbol": symbol, "as_of": v["as_of"], "label": label, "label_tr": _tr(LABEL_TR[label]), "why": [_tr(WHY_TR[k]) for k in why], "label_since": since[0],
            "previous_label": since[1], "price": round(px, 2), "watch_level": round(v["watch_level"], 2), "break_level": round(v["break_level"], 2),
            "exit_price": None if ex is None else round(ex, 2), "distance_to_watch_pct": round((px / v["watch_level"] - 1) * 100, 1),
            "distance_to_exit_pct": None if ex is None else round((px / ex - 1) * 100, 1), "closed_below_exit": ex is not None and px < ex,
            "qty": round(pos["qty"], 4), "avg_cost": round(avg, 2), "weight_pct": round(pos["weight"], 1),
            "pnl_now_usd": round((px - avg) * pos["qty"]), "pnl_at_exit_usd": None if ex is None else round((ex - avg) * pos["qty"]),
            "sma20": round(v["sma20"], 2), "sma50": round(v["sma50"], 2), "slope50_pct": round(v["slope50_pct"], 2),
            "atr22": None if v["atr22"] is None else round(v["atr22"], 2), "from_hi52_pct": round(v["from_hi52_pct"], 1), "catalyst": catalyst(symbol)}


def label_since(symbol: str, label: str, day: str) -> tuple[str, str | None]:
    """(first day of the current run of this label, the label before it) from the stored history."""
    first = day
    for r in db.query("SELECT day, label FROM label_history WHERE symbol = ? AND day < ? ORDER BY day DESC", (symbol, day)):
        if r["label"] != label:
            return first, r["label"]
        first = r["day"]
    return first, None


def compute() -> dict:
    pos, skipped = book()
    items, missing = [], [_tr("{0}: opsiyon, çıkış planı yok", s) for s in skipped]
    for sym, p in pos.items():
        bars = complete_bars(sym)
        x = plan(sym, p, bars)
        if x is None:
            missing.append(_tr("{0}: 60 günden kısa fiyat geçmişi", sym))
        else:
            items.append(x)
    order = {"hasar": 0, "stop_siki": 1, "tut": 2}
    items.sort(key=lambda x: (order[x["label"]], -x["weight_pct"]))
    return {"as_of": max((x["as_of"] for x in items), default=None), "source": _tr(SOURCE), "positions": items,
            "counts": {k: sum(x["label"] == k for x in items) for k in order}, "missing": missing,
            "note": _tr("Sabit kural çıktısıdır; emir ya da öneri değildir.")}


def found(r: dict) -> tuple[list[dict], set]:
    out, checked = [], set()
    for x in r["positions"]:
        s = x["symbol"]
        checked |= {(s, "hasar"), (s, "watch"), (s, "below_exit")}
        base = {"symbol": s, "as_of": x["as_of"]}
        if x["label"] == "hasar":
            out.append(base | {"key": "hasar", "severity": 3, "value": x["price"], "threshold": x["break_level"], "crossed": "label=hasar",
                               "headline": _tr("{0} hasar etiketinde: {1}.", s, x["why"][0]), "payload": {"since": x["label_since"], "from": x["previous_label"]}})
        if 0 <= x["distance_to_watch_pct"] <= NEAR_PCT:
            out.append(base | {"key": "watch", "severity": 2, "value": x["distance_to_watch_pct"], "threshold": NEAR_PCT, "crossed": f"watch<={NEAR_PCT:g}%",
                               "headline": _tr("{0} izleme seviyesine %{1} uzakta ({2}$).", s, tr_n(x["distance_to_watch_pct"], 1), tr_n(x["watch_level"], 2))})
        if x["closed_below_exit"]:
            out.append(base | {"key": "below_exit", "severity": 4, "value": x["price"], "threshold": x["exit_price"], "crossed": "close<exit_price",
                               "headline": _tr("{0} çıkış fiyatının altında kapandı ({1}$, çıkış {2}$).", s, tr_n(x["price"], 2), tr_n(x["exit_price"], 2)),
                               "payload": {"pnl_now_usd": x["pnl_now_usd"]}})
    return out, checked


def run() -> dict:
    r = compute()
    with db.tx() as c:
        c.executemany("INSERT INTO label_history(symbol, day, label, close, watch_level, break_level, exit_price, body) VALUES (?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(symbol, day) DO UPDATE SET label=excluded.label, close=excluded.close, watch_level=excluded.watch_level, "
                      "break_level=excluded.break_level, exit_price=excluded.exit_price, body=excluded.body",
                      [(x["symbol"], x["as_of"], x["label"], x["price"], x["watch_level"], x["break_level"], x["exit_price"], json.dumps(x, ensure_ascii=False, default=str))
                       for x in r["positions"]])
    f, checked = found(r)
    signals.sync(KIND, f, checked)
    signals.drop_symbols(KIND, book()[0])
    return r


def latest(symbol: str) -> dict | None:
    r = db.query_one("SELECT body FROM label_history WHERE symbol = ? ORDER BY day DESC LIMIT 1", (symbol.upper(),))
    return json.loads(r["body"]) if r else None


def context_block() -> dict:
    nxt = signals.next_run((1, 2, 3, 4, 5), 1, 20)
    held, skipped = book()
    items = [x for x in (latest(s) for s in held) if x]
    if not items:
        return signals.empty_block(_tr(SOURCE), "exits --json", nxt)
    n = {k: [x["symbol"] for x in items if x["label"] == k] for k in ("hasar", "stop_siki", "tut")}
    keep = ("symbol", "as_of", "label", "label_since", "price", "watch_level", "break_level", "exit_price", "distance_to_watch_pct", "closed_below_exit",
            "pnl_now_usd", "pnl_at_exit_usd", "weight_pct", "catalyst")
    missing = [_tr("{0}: çıkış planı yok", s) for s in held if s not in {x["symbol"] for x in items}] + [_tr("{0}: opsiyon, çıkış planı yok", s) for s in skipped]
    return signals.block(kinds=KIND, as_of=min(x["as_of"] for x in items), source=_tr(SOURCE), severity=0,
                         headline=_tr("{0} pozisyon hasar, {1} stop sıkı, {2} tut etiketinde.", len(n["hasar"]), len(n["stop_siki"]), len(n["tut"])),
                         metrics={"by_label": n, "positions": [{k: x[k] for k in keep} for x in items]}, next_check=nxt, missing=missing)
