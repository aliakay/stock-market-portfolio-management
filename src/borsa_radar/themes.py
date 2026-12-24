"""Theme baskets (ThemePulse). `borsa-radar themes --json`, page /piyasa/temalar.

Baskets come from themes.yaml (26 themes, kept by hand), equal weights, dividend-adjusted closes. A basket's return is the plain mean of
its members' returns; a member without a price on both ends is left out and counted. The quadrant is the same RRG approximation the
sector page uses (rotation.py): weekly relative strength against SPY. `portfolio` spreads the positions over their main theme.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import pandas as pd
import yaml

from . import db, portfolio, prices, rotation, signals
from .i18n import N_, _tr
from .util import tr_n, utcnow_iso

log = logging.getLogger(__name__)
KIND = "themes"
SOURCE = N_("themes.yaml sepetleri, Yahoo günlük kapanış (temettü düzeltilmiş)")
MIN_SHARE = 0.6                      # of a basket's members must have data for a number to be shown
STRENGTH = {"Lider": 3, "Toparlanan": 2, "Zayıflayan": 1, "Gecikmeli": 0}
HORIZONS = {"1d": 1, "1w": 5, "1m": 21}
NAMES = (N_("Yapay zekâ çipleri"), N_("Bellek ve depolama"), N_("Çip üretim ekipmanı"), N_("Ağ ve optik"), N_("Yapay zekâ bulutu"), N_("Büyük bulut şirketleri"), N_("Yapay zekâ yazılımı ve veri"),
         N_("Siber güvenlik"), N_("Elektrik üreticileri"), N_("Nükleer ve uranyum"), N_("Şebeke ve elektrik ekipmanı"), N_("Enerji depolama ve batarya"), N_("Güneş enerjisi"), N_("Uzay"), N_("Savunma"),
         N_("Kuantum bilişim"), N_("Kripto hisseleri"), N_("Finansal teknoloji"), N_("Robotik ve otomasyon"), N_("Elektrikli ve otonom araç"), N_("Gen teknolojisi ve yapay zekâ ile ilaç"),
         N_("Obezite ilaçları"), N_("Tüketici interneti"), N_("E-ticaret"), N_("Altın madencileri"), N_("Bakır ve kritik mineraller"),
         N_("EUV ve üretim ekipmanı"), N_("HBM ve bellek"), N_("Paketleme ve test"), N_("Hesaplama"), N_("Güç üretimi"), N_("Şebeke"), N_("Soğutma"))    # the yaml names, for the English catalogue


@lru_cache(maxsize=1)
def config_() -> dict:
    return yaml.safe_load((Path(__file__).parent / "themes.yaml").read_text(encoding="utf-8"))


def baskets(group: str = "themes") -> dict[str, dict]:
    return config_()[group]


def main_theme(symbol: str) -> str | None:
    return next((k for k, t in baskets().items() if symbol.upper() in t["symbols"]), None)


def symbols() -> list[str]:
    return sorted({s for g in ("themes", "ai_chain") for t in baskets(g).values() for s in t["symbols"]})


# ── prices ────────────────────────────────────────────────

def frame(syms: list[str], days: int = 420) -> pd.DataFrame:
    """Adjusted closes on SPY's trading days, one column per symbol. Not filled forward: a missing day stays missing."""
    start = (date.today() - timedelta(days=days)).isoformat()
    want = sorted({*syms, "SPY"})
    rows = db.query(f"SELECT symbol, day, COALESCE(adj_close, close) c FROM prices_daily WHERE day >= ? AND symbol IN ({','.join('?' * len(want))}) AND close IS NOT NULL", [start, *want])
    df = pd.DataFrame([tuple(r) for r in rows], columns=["symbol", "day", "c"])
    if df.empty or "SPY" not in set(df["symbol"]):
        return pd.DataFrame()
    w = df.pivot(index="day", columns="symbol", values="c")
    return w[w["SPY"].notna()]


def common_day(df: pd.DataFrame) -> str | None:
    """The newest day on which most stocks have a close (a half-refreshed last day would compare different days)."""
    n = df.notna().sum(axis=1)
    ok = n[n >= 0.8 * n.max()]
    return ok.index[-1] if len(ok) else None


def _ret(col: pd.Series, back: int) -> float | None:
    if len(col) <= back or pd.isna(col.iloc[-1]) or pd.isna(col.iloc[-1 - back]):
        return None
    return float((col.iloc[-1] / col.iloc[-1 - back] - 1) * 100)


def _ytd(col: pd.Series) -> float | None:
    before = col[col.index < f"{col.index[-1][:4]}-01-01"]
    if before.empty or pd.isna(before.iloc[-1]) or pd.isna(col.iloc[-1]):
        return None
    return float((col.iloc[-1] / before.iloc[-1] - 1) * 100)


def mean(xs: list[float | None], n: int) -> float | None:
    """Mean over the members that have a value; None when too few do."""
    ok = [x for x in xs if x is not None]
    return round(sum(ok) / len(ok), 2) if ok and len(ok) >= MIN_SHARE * n else None


def rrg(df: pd.DataFrame, cols: list[str]) -> dict:
    """Quadrant now and one week earlier, from the equal-weight index of the basket divided by SPY."""
    r = df[cols].pct_change(fill_method=None)
    enough = r.notna().sum(axis=1) >= MIN_SHARE * len(cols)
    idx = (1 + r.mean(axis=1).where(enough).fillna(0)).cumprod()[enough.idxmax():]
    q = rotation.rrg(rotation.weekly((idx / df["SPY"]).dropna()))
    if len(q) < 2:
        return {"quadrant": None, "prev_quadrant": None, "ratio": None, "momentum": None, "tail": []}
    quad = [rotation.quadrant(a, b) for a, b in zip(q["ratio"], q["mom"])]
    return {"quadrant": quad[-1], "prev_quadrant": quad[-2], "ratio": round(float(q["ratio"].iloc[-1]), 2), "momentum": round(float(q["mom"].iloc[-1]), 2),
            "tail": [{"ratio": round(float(a), 2), "mom": round(float(b), 2)} for a, b in zip(q["ratio"].iloc[-6:], q["mom"].iloc[-6:])]}


def basket(key: str, t: dict, df: pd.DataFrame) -> dict:
    syms = t["symbols"]
    cols = [s for s in syms if s in df.columns and pd.notna(df[s].iloc[-1])]
    out = {"key": key, "name": _tr(t["name"]), "n": len(syms), "n_data": len(cols), "no_data": [s for s in syms if s not in cols]}
    out["returns"] = {h: mean([_ret(df[s], d) for s in cols], len(syms)) for h, d in HORIZONS.items()} | {"ytd": mean([_ytd(df[s]) for s in cols], len(syms))}
    spy = {h: _ret(df["SPY"], d) for h, d in HORIZONS.items()} | {"ytd": _ytd(df["SPY"])}
    out["vs_spy"] = {h: None if v is None or spy[h] is None else round(v - spy[h], 2) for h, v in out["returns"].items()}
    above = [float(df[s].iloc[-1] > df[s].iloc[-200:].mean()) * 100 for s in cols if df[s].iloc[-200:].notna().sum() >= 190]
    out["above_200d_pct"] = mean(above, len(syms))
    out |= rrg(df, cols) if len(cols) >= MIN_SHARE * len(syms) else {"quadrant": None, "prev_quadrant": None, "ratio": None, "momentum": None, "tail": []}
    return out


def positions() -> dict[str, float]:
    """symbol → weight % of the real portfolio; an option counts for its underlying."""
    out: dict[str, float] = {}
    for p in portfolio.positions():
        if p["value"] > 1 and p["weight"]:
            occ = portfolio.parse_occ(p["symbol"]) if p["asset"] == "option" else None
            s = occ["underlying"] if occ else p["symbol"]
            out[s] = out.get(s, 0) + p["weight"]
    return out


def exposure(items: list[dict]) -> dict:
    by = {i["key"]: i for i in items}
    spread, rest = {}, {}
    for s, w in positions().items():
        k = main_theme(s)
        if k:
            e = spread.setdefault(k, {"key": k, "name": _tr(baskets()[k]["name"]), "weight_pct": 0.0, "symbols": [], "quadrant": by[k]["quadrant"], "prev_quadrant": by[k]["prev_quadrant"]})
            e["weight_pct"] = round(e["weight_pct"] + w, 1)
            e["symbols"].append(s)
        else:
            rest[s] = round(w, 1)
    return {"themes": sorted(spread.values(), key=lambda e: -e["weight_pct"]), "without_theme": rest}


# ── run, signals, context ─────────────────────────────────

def compute() -> dict | None:
    df = frame(symbols())
    day = common_day(df) if not df.empty else None
    if not day:
        return None
    df = df.loc[:day]
    items = [basket(k, t, df) for k, t in baskets().items()]
    missing = [_tr("{0}: fiyatı eksik üyeler {1}", i["name"], ", ".join(i["no_data"])) for i in items if i["no_data"]]
    missing += [_tr("{0}: kadran için yeterli geçmiş yok", i["name"]) for i in items if not i["quadrant"]]
    gaps = {h: sum(i["returns"][h] is None for i in items) for h in (*HORIZONS, "ytd")}
    missing += [_tr("{0} temada {1} getirisi yok (karşılaştırma günü kapanışı eksik)", n, h) for h, n in gaps.items() if n]
    moved = [{k: i[k] for k in ("key", "name", "prev_quadrant", "quadrant")} for i in items if i["quadrant"] and i["quadrant"] != i["prev_quadrant"]]
    items.sort(key=lambda i: -(i["vs_spy"]["1m"] if i["vs_spy"]["1m"] is not None else -999))
    ex = exposure(items)
    if ex["without_theme"]:
        missing.append(_tr("teması olmayan pozisyonlar: {0}", ", ".join(ex["without_theme"])))
    return {"as_of": day, "created_at": utcnow_iso(), "source": _tr(SOURCE), "themes": items, "quadrant_changes": moved, "portfolio": ex, "missing": missing,
            "note": _tr("Kadran, haftalık göreli gücün yaklaşık RRG hesabıdır; tahmin ya da öneri değildir.")}


def save(kind: str, r: dict) -> None:
    db.execute("INSERT INTO theme_runs(kind, day, body) VALUES (?,?,?) ON CONFLICT(kind, day) DO UPDATE SET body = excluded.body", (kind, r["as_of"], json.dumps(r, ensure_ascii=False, default=str)))


def latest(kind: str = KIND) -> dict | None:
    r = db.query_one("SELECT body FROM theme_runs WHERE kind = ? ORDER BY day DESC LIMIT 1", (kind,))
    return json.loads(r["body"]) if r else None


def found(r: dict) -> tuple[list[dict], set]:
    top = next(iter(r["portfolio"]["themes"]), None)
    if not top or not top["quadrant"]:
        return [], set()
    if STRENGTH[top["quadrant"]] >= STRENGTH[top["prev_quadrant"]]:
        return [], {("", "top_theme")}
    return [{"symbol": None, "key": "top_theme", "severity": 2, "value": top["weight_pct"], "threshold": None, "crossed": f"{top['key']}:{top['prev_quadrant']}->{top['quadrant']}",
             "headline": _tr("Portföyün en büyük teması {0} (%{1}) zayıfladı: {2} → {3}.", top["name"], tr_n(top["weight_pct"], 0), _tr(top["prev_quadrant"]), _tr(top["quadrant"])),
             "payload": {"symbols": top["symbols"]}}], {("", "top_theme")}


def run(fetch: bool = True) -> dict | None:
    if fetch:
        try:
            prices.refresh(symbols())
        except Exception as exc:  # noqa: BLE001 - the stored closes still answer
            log.warning("theme prices: %s", exc)
    r = compute()
    if not r:
        return None
    save(KIND, r)
    f, checked = found(r)
    signals.sync(KIND, f, checked, as_of=r["as_of"])
    return r


def name(key: str, group: str = "themes") -> str:
    """From the yaml rather than the stored run, so it follows the reader's language."""
    return _tr(baskets(group)[key]["name"]) if key in baskets(group) else key


def headline(r: dict) -> str:
    lead = [name(i["key"]) for i in r["themes"] if i["quadrant"] == "Lider"][:3]
    top = next(iter(r["portfolio"]["themes"]), None)
    s = _tr("26 temanın {0} tanesi lider kadranda; {1} tema kadran değiştirdi.", sum(i["quadrant"] == "Lider" for i in r["themes"]), len(r["quadrant_changes"]))
    if lead:
        s += _tr(" Son ayın güçlüleri: {0}.", ", ".join(lead))
    return s + (_tr(" Portföyün en büyük teması {0} (%{1}).", name(top["key"]), tr_n(top["weight_pct"], 0)) if top else "")


def context_block() -> dict:
    r, nxt = latest(), signals.next_run((1, 2, 3, 4, 5), 4, 15)
    if not r:
        return signals.empty_block(_tr(SOURCE), "themes --json", nxt)
    keep = ("key", "name", "returns", "above_200d_pct", "quadrant", "prev_quadrant")
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=headline(r),
                         metrics={"themes": [{k: i[k] for k in keep} for i in r["themes"]], "quadrant_changes": r["quadrant_changes"], "portfolio": r["portfolio"]}, next_check=nxt, missing=r["missing"])


def of_symbol(symbol: str) -> list[dict]:
    r = latest() or {"themes": []}
    return [{k: i[k] for k in ("key", "name", "returns", "quadrant", "prev_quadrant")} for i in r["themes"] if symbol.upper() in baskets()[i["key"]]["symbols"]]
