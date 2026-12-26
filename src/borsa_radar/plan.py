"""The user's own plan per position: stop, target and largest weight, next to what the radar's exit rule says.

`borsa-radar plan [--json] | plan set SYM --stop X --target Y --max-weight Z --note ".." | plan rm SYM`
Rows are written only when the user says so. A stop or target the plan leaves open is read from the price_below / price_above
rules of the open thesis (origin "tez"); with several rules the one the price reaches first counts. Nothing here places an
order or changes the ledger: it reads the positions and describes where the last complete close stands.
"""

from __future__ import annotations

import math
import re
from datetime import date, timedelta

from . import db, exits, portfolio, prices, signals, thesis
from .earnings import complete_bars
from .i18n import N_, _tr
from .util import tr_n, utcnow_iso

KIND = "plan"
NEAR_PCT = 3.0
SOURCE = N_("kullanıcının planı ve tez kuralları, radar defteri, Yahoo günlük kapanış")
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.\-=^]{0,14}")


# ── stored plans ──────────────────────────────────────────

def _load(r) -> dict:
    """A stored plan on today's share basis (closes are split-adjusted, a level typed before a split is not)."""
    d = dict(r)
    f = prices.split_factor_after(d["symbol"], portfolio.ny_day(d["updated_at"]))
    return d | {k: d[k] / f if d[k] is not None else None for k in ("stop", "target")}


def plans() -> dict[str, dict]:
    return {r["symbol"]: _load(r) for r in db.query("SELECT * FROM position_plans ORDER BY symbol")}


def set_(symbol: str, *, stop: float | None = None, target: float | None = None, max_weight: float | None = None, note: str | None = None) -> dict:
    """Write the given fields; the others stay as they are."""
    sym = symbol.strip().upper()
    if not SYMBOL.fullmatch(sym):
        raise ValueError(_tr("geçersiz sembol"))
    new = {k: v for k, v in (("stop", stop), ("target", target), ("max_weight_pct", max_weight), ("note", note)) if v is not None}
    if not new:
        raise ValueError(_tr("en az bir alan ver: --stop, --target, --max-weight, --note"))
    if any(not math.isfinite(new[k]) or new[k] <= 0 for k in new if k != "note"):
        raise ValueError(_tr("stop, hedef ve en yüksek ağırlık 0'dan büyük olmalı"))
    if new.get("max_weight_pct", 0) > 100:
        raise ValueError(_tr("en yüksek ağırlık 100'ü geçemez"))
    if note is not None:
        new["note"] = note.strip() or None
    p = {"stop": None, "target": None, "max_weight_pct": None, "note": None} | plans().get(sym, {}) | new
    if p["stop"] is not None and p["target"] is not None and p["stop"] >= p["target"]:
        raise ValueError(_tr("stop hedefin altında olmalı"))
    db.execute("INSERT INTO position_plans(symbol, stop, target, max_weight_pct, note, updated_at) VALUES (?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
               "stop=excluded.stop, target=excluded.target, max_weight_pct=excluded.max_weight_pct, note=excluded.note, updated_at=excluded.updated_at",
               (sym, p["stop"], p["target"], p["max_weight_pct"], p["note"], utcnow_iso()))
    return plans()[sym]


def remove(symbol: str) -> bool:
    with db.tx() as c:
        return c.execute("DELETE FROM position_plans WHERE symbol = ?", (symbol.strip().upper(),)).rowcount > 0


# ── plan against the last complete close ──────────────────

def thesis_levels() -> dict[str, dict[str, float]]:
    """symbol → {stop, target} from the price rules of the open theses: the highest stop, the lowest target."""
    out: dict[str, dict[str, float]] = {}
    for t in thesis.all_(include_closed=False):
        if t["status"] == "idea":            # the nightly check skips ideas as well
            continue
        for r in t["rules"]:
            key, pick = {"price_below": ("stop", max), "price_above": ("target", min)}.get(r["kind"], (None, None))
            if key:
                lv, d = float(r["param"]), out.setdefault(t["symbol"], {})
                d[key] = pick(d.get(key, lv), lv)
    return out


def _r(v: float | None, d: int = 2) -> float | None:
    return None if v is None else round(v, d)


def _position(sym: str, pos: dict, own: dict | None, tez: dict) -> dict:
    lv = {}
    for k in ("stop", "target"):
        mine = (own or {}).get(k)
        v = mine if mine is not None else tez.get(k)
        lv[k] = None if v is None else {"price": v, "origin": "plan" if mine is not None else "tez"}
    bars = complete_bars(sym, (date.today() - timedelta(days=30)).isoformat())
    px = bars[-1]["close"] if bars else None
    stop, target = (lv[k]["price"] if lv[k] else None for k in ("stop", "target"))
    dist = (px / stop - 1) * 100 if px and stop else None
    avg, cap, radar = pos["cost"] / pos["qty"], (own or {}).get("max_weight_pct"), exits.latest(sym) or {}
    state = [k for k, hit in (("below_stop", dist is not None and dist < 0), ("near_stop", dist is not None and 0 <= dist < NEAR_PCT),
                              ("overweight", cap is not None and pos["weight"] > cap), ("above_target", bool(px and target and px > target))) if hit]
    return {"symbol": sym, "weight_pct": _r(pos["weight"], 1), "max_weight_pct": cap, "stop": lv["stop"] and lv["stop"] | {"price": _r(stop)},
            "target": lv["target"] and lv["target"] | {"price": _r(target)}, "note": (own or {}).get("note"), "plan_updated_at": (own or {}).get("updated_at"),
            "close": _r(px), "close_day": bars[-1]["day"] if bars else None, "distance_to_stop_pct": _r(dist, 1),
            "distance_to_target_pct": _r((target / px - 1) * 100, 1) if px and target else None, "qty": round(pos["qty"], 4), "avg_cost": _r(avg),
            "pnl_at_stop_usd": round((stop - avg) * pos["qty"]) if stop else None, "state": state,
            "radar_exit_price": radar.get("exit_price"), "radar_exit_day": radar.get("as_of")}


def compute() -> dict:
    book, skipped = exits.book()
    own, tez = plans(), thesis_levels()
    items = [_position(s, p, own.get(s), tez.get(s, {})) for s, p in book.items()]
    items.sort(key=lambda x: -x["weight_pct"])
    missing = [_tr("{0}: opsiyon, plan karşılaştırması yok", s) for s in skipped]
    missing += [_tr("{0}: son 30 günde tam kapanış yok", x["symbol"]) for x in items if x["close"] is None]
    missing += [_tr("{0}: Radar çıkış fiyatı yok", x["symbol"]) for x in items if x["radar_exit_price"] is None]
    if not items:
        missing.append(_tr("portföyde pozisyon yok"))
    return {"as_of": max((x["close_day"] for x in items if x["close_day"]), default=None), "source": _tr(SOURCE), "positions": items,
            "without_stop": [x["symbol"] for x in items if x["stop"] is None],
            "plans_without_position": [{k: p[k] for k in ("symbol", "stop", "target", "max_weight_pct", "note")} for s, p in own.items() if s not in book],
            "missing": missing, "note": _tr("Durum tarifidir; emir ya da öneri değildir. radar_exit_price yalnız karşılaştırma içindir.")}


# ── signals ───────────────────────────────────────────────

def found(r: dict) -> tuple[list[dict], set]:
    out, checked = [], {("", "no_stop")}
    for x in r["positions"]:
        s, px, stop, target = x["symbol"], x["close"], x["stop"], x["target"]
        # without a close a level cannot be judged, but a level that was taken back is over
        checked |= {(s, "overweight")} | ({(s, "below_stop"), (s, "near_stop")} if px or not stop else set()) | ({(s, "above_target")} if px or not target else set())
        base = {"symbol": s, "as_of": x["close_day"]}
        if "below_stop" in x["state"]:
            out.append(base | {"key": "below_stop", "severity": 3, "value": px, "threshold": stop["price"], "crossed": "close<stop", "payload": {"origin": stop["origin"], "pnl_at_stop_usd": x["pnl_at_stop_usd"]},
                               "headline": _tr("{0} stop'un altında kapandı ({1}$, stop {2}$).", s, tr_n(px), tr_n(stop["price"]))})
        if "near_stop" in x["state"]:
            out.append(base | {"key": "near_stop", "severity": 2, "value": x["distance_to_stop_pct"], "threshold": NEAR_PCT, "crossed": f"stop<{NEAR_PCT:g}%", "payload": {"origin": stop["origin"], "stop": stop["price"]},
                               "headline": _tr("{0} stop'a %{1} uzakta ({2}$).", s, tr_n(x["distance_to_stop_pct"], 1), tr_n(stop["price"]))})
        if "overweight" in x["state"]:
            out.append(base | {"key": "overweight", "severity": 2, "value": x["weight_pct"], "threshold": x["max_weight_pct"], "crossed": "weight>max",
                               "headline": _tr("{0} ağırlığı %{1}, plandaki sınır %{2}.", s, tr_n(x["weight_pct"], 1), tr_n(x["max_weight_pct"], 1))})
        if "above_target" in x["state"]:
            out.append(base | {"key": "above_target", "severity": 2, "value": px, "threshold": target["price"], "crossed": "close>target", "payload": {"origin": target["origin"]},
                               "headline": _tr("{0} hedefin üstünde kapandı ({1}$, hedef {2}$).", s, tr_n(px), tr_n(target["price"]))})
    if none := sorted(r["without_stop"]):
        # the names are part of `crossed`: a new position without a stop is news even when the count stays the same
        out.append({"symbol": None, "key": "no_stop", "severity": 1, "value": len(none), "threshold": 0, "crossed": "no_stop:" + ",".join(none), "as_of": r["as_of"],
                    "headline": _tr("{0} pozisyonun yazılı stop'u yok.", len(none)), "payload": {"symbols": none}})
    return out, checked


def run() -> dict:
    r = compute()
    f, checked = found(r)
    signals.sync(KIND, f, checked)
    signals.drop_symbols(KIND, [x["symbol"] for x in r["positions"]])
    return r


def context_block() -> dict:
    r = compute()
    pos, n = r["positions"], lambda k: sum(k in x["state"] for x in r["positions"])
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0,
                         headline=_tr("{0} pozisyonun {1} tanesinde stop var; {2} stop altında, {3} stop'a yakın, {4} ağırlık sınırının üstünde, {5} hedefin üstünde.",
                                      len(pos), len(pos) - len(r["without_stop"]), n("below_stop"), n("near_stop"), n("overweight"), n("above_target")),
                         metrics={k: r[k] for k in ("positions", "without_stop", "plans_without_position")},
                         next_check=signals.next_run((1, 2, 3, 4, 5), 1, 30), missing=r["missing"], note=r["note"])
