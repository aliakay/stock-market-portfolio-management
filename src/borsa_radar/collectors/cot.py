"""CFTC Commitments of Traders: what large speculators hold in eight futures. `borsa-radar cot --json`.

Source: the CFTC's open data (Socrata, no key), "Legacy - Futures Only". Net position = long minus short contracts of the
non-commercial traders (funds and other large speculators), the one trader group that every contract below has.
Positions are usually counted on a Tuesday and published on the Friday of that week, so the newest figure is always some days old.

COT Index = where today's net position sits between the lowest and highest of the last three years (0 to 100).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import httpx

from .. import db, signals
from ..i18n import N_, _tr
from ..util import tr_n, utcnow_iso

log = logging.getLogger(__name__)
KIND = "cot"
SOURCE = N_("CFTC COT raporu (yalnız vadeli, ticari olmayan yatırımcılar)")
URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
WINDOW, MIN_WEEKS = 156, 100          # three years; fewer than MIN_WEEKS give no index
LOW, HIGH = 20, 80
STALE_DAYS = 14
# key: (CFTC contract market code, name)
CONTRACTS = {"ES": ("13874A", N_("S&P 500 (E-mini)")), "NQ": ("209742", N_("Nasdaq 100 (E-mini)")), "RTY": ("239742", N_("Russell 2000 (E-mini)")), "VX": ("1170E1", "VIX"),
             "ZN": ("043602", N_("10 yıllık Hazine tahvili")), "DX": ("098662", N_("Dolar endeksi")), "GC": ("088691", N_("Altın")), "BTC": ("133741", "Bitcoin")}


def fetch(start: str) -> list[dict]:
    codes = ",".join(f"'{c}'" for c, _ in CONTRACTS.values())
    r = httpx.get(URL, timeout=60, params={
        "$select": "cftc_contract_market_code,report_date_as_yyyy_mm_dd,open_interest_all,noncomm_positions_long_all,noncomm_positions_short_all",
        "$where": f"cftc_contract_market_code in ({codes}) and report_date_as_yyyy_mm_dd >= '{start}'", "$order": "report_date_as_yyyy_mm_dd", "$limit": 5000})
    r.raise_for_status()
    return r.json()


def refresh() -> int:
    """Full window on the first run, then the last eight weeks (the CFTC sometimes corrects a report)."""
    last = {r["contract"]: r["d"] for r in db.query("SELECT contract, MAX(day) d FROM cot_weekly GROUP BY contract")}
    back = (date.today() - timedelta(weeks=WINDOW + 8)).isoformat()
    start = (date.fromisoformat(min(last.values())) - timedelta(weeks=8)).isoformat() if len(last) == len(CONTRACTS) else back
    key, rows, now = {c: k for k, (c, _) in CONTRACTS.items()}, [], utcnow_iso()
    for r in fetch(start):
        try:
            lo, sh = float(r["noncomm_positions_long_all"]), float(r["noncomm_positions_short_all"])
            rows.append((key[r["cftc_contract_market_code"].strip()], r["report_date_as_yyyy_mm_dd"][:10], float(r["open_interest_all"]) if r.get("open_interest_all") else None, lo, sh, lo - sh, now))
        except (KeyError, ValueError):          # a row without positions is not a zero position
            continue
    with db.tx() as c:
        c.executemany("INSERT INTO cot_weekly(contract, day, open_interest, nc_long, nc_short, net, fetched_at) VALUES (?,?,?,?,?,?,?) "
                      "ON CONFLICT(contract, day) DO UPDATE SET open_interest=excluded.open_interest, nc_long=excluded.nc_long, nc_short=excluded.nc_short, "
                      "net=excluded.net, fetched_at=excluded.fetched_at", rows)
    return len(rows)


def index(nets: list[float]) -> float | None:
    """COT Index of the last value within its own window."""
    w = nets[-WINDOW:]
    lo, hi = min(w), max(w)
    return round((w[-1] - lo) / (hi - lo) * 100, 1) if len(w) >= MIN_WEEKS and hi > lo else None


def view(key: str, rows: list) -> dict:
    """rows: oldest first."""
    nets, last = [r["net"] for r in rows], rows[-1]
    chg = [b - a for a, b in zip(nets[-3:], nets[-2:])]
    out = {"contract": key, "name": _tr(CONTRACTS[key][1]), "day": last["day"], "net": round(nets[-1]), "long": round(last["nc_long"]), "short": round(last["nc_short"]),
           "net_pct_oi": round(nets[-1] / last["open_interest"] * 100, 1) if last["open_interest"] else None, "chg_1w": round(chg[-1]) if chg else None,
           "prev_chg_1w": round(chg[-2]) if len(chg) > 1 else None, "index": index(nets), "prev_index": index(nets[:-1]) if len(nets) > 1 else None, "weeks": min(len(nets), WINDOW)}
    out["zone"] = None if out["index"] is None else "low" if out["index"] <= LOW else "high" if out["index"] >= HIGH else "mid"
    p, a, b = out["prev_index"], out["prev_chg_1w"], out["chg_1w"]
    # a turn: last week sat in an extreme and was still moving deeper (or flat), this week moved back
    out["turned"] = bool(p is not None and a is not None and (p >= HIGH and a >= 0 > b or p <= LOW and a <= 0 < b))
    return out


def compute(today: date | None = None) -> dict:
    """From the stored weeks only."""
    today, items, missing = today or date.today(), [], []
    for k in CONTRACTS:
        rows = db.query("SELECT * FROM cot_weekly WHERE contract = ? ORDER BY day DESC LIMIT ?", (k, WINDOW + 1))[::-1]
        if not rows:
            missing.append(_tr("{0}: COT verisi yok", k))
            continue
        v = view(k, rows)
        v["stale"] = (today - date.fromisoformat(v["day"])).days > STALE_DAYS
        if v["stale"]:
            missing.append(_tr("{0}: son COT verisi eski ({1})", k, v["day"]))
        if v["index"] is None:
            missing.append(_tr("{0}: COT Index için {1} hafta var, en az {2} gerekir", k, v["weeks"], MIN_WEEKS))
        items.append(v)
    return {"as_of": max((v["day"] for v in items), default=None), "source": _tr(SOURCE), "contracts": items, "missing": missing,
            "note": _tr("COT Index: net pozisyonun son 3 yılın en düşük (0) ve en yüksek (100) değeri arasındaki yeri. Uç değer bir yön tahmini değildir.")}


def found(r: dict) -> tuple[list[dict], set]:
    out, checked = [], set()
    for v in r["contracts"]:
        k = v["contract"]
        if v["index"] is None or v["stale"]:
            continue
        checked |= {("", f"zone:{k}"), ("", f"turn:{k}")}
        base = {"symbol": None, "as_of": v["day"], "value": v["index"], "payload": {f: v[f] for f in ("contract", "net", "chg_1w", "prev_index")}}
        if v["zone"] != "mid":
            hi = v["zone"] == "high"
            out.append(base | {"key": f"zone:{k}", "severity": 2, "threshold": HIGH if hi else LOW, "crossed": f"cot_index{'>=' if hi else '<='}{HIGH if hi else LOW}",
                               "headline": _tr("{0}: COT Index {1}, büyük spekülatörler son 3 yılın en alım yönlü bölgesinde.", v["name"], tr_n(v["index"], 0)) if hi else
                               _tr("{0}: COT Index {1}, büyük spekülatörler son 3 yılın en satım yönlü bölgesinde.", v["name"], tr_n(v["index"], 0))})
        if v["turned"]:
            out.append(base | {"key": f"turn:{k}", "severity": 3, "value": v["chg_1w"], "threshold": 0, "crossed": f"turn@{v['day']}",
                               "headline": _tr("{0}: uç bölgede yön değişti, net pozisyon haftada {1} kontrat (COT Index {2} → {3}).", v["name"], tr_n(v["chg_1w"], 0, True),
                                               tr_n(v["prev_index"], 0), tr_n(v["index"], 0))})
    return out, checked


def run(fetch_new: bool = True) -> dict:
    err = None
    if fetch_new:
        try:
            refresh()
        except Exception as exc:  # noqa: BLE001 - the stored weeks stay readable
            log.warning("CFTC COT refresh failed: %s", exc)
            err = str(exc)[:160]
    r = compute()
    if err:
        r["fetch_error"] = err
        r["missing"].append(_tr("CFTC'den yeni veri alınamadı; kayıtlı haftalar gösteriliyor"))
    f, checked = found(r)
    signals.sync(KIND, f, checked)
    return r


def headline(r: dict) -> str:
    hi, lo = ([v["contract"] for v in r["contracts"] if v["zone"] == z] for z in ("high", "low"))
    if not hi and not lo:
        return _tr("COT: {0} kontratın hiçbiri uç bölgede değil.", len(r["contracts"]))
    return _tr("COT uç bölgeler: 80 üstü {0}; 20 altı {1}.", ", ".join(hi) or "—", ", ".join(lo) or "—")


def context_block() -> dict:
    nxt = signals.next_run((0, 1, 5), 8, 10)
    r = compute()
    if not r["contracts"]:
        return signals.empty_block(_tr(SOURCE), "cot --json", nxt)
    keep = ("contract", "name", "day", "net", "chg_1w", "net_pct_oi", "index", "prev_index", "zone", "turned")
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=headline(r), metrics=[{k: v[k] for k in keep} for v in r["contracts"]],
                         next_check=nxt, missing=r["missing"], note=r["note"])
