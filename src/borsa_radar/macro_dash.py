"""Macro dashboard: 8 panels, data surprises and what the next releases could mean. `borsa-radar macro --json`.

Series come from FRED (the Atlanta Fed's GDPNow through its FRED mirror; the bank no longer publishes a CSV) and Yahoo (VIX, MOVE).
They are stored raw in `macro_series`; every figure below is computed from there, so reading the dashboard needs no network.

There is no free survey consensus. "Expected" is therefore a stated rule, the average of the last prints of the same series,
and a surprise is the miss measured in standard deviations of that rule's own past misses.
"""

from __future__ import annotations

import json
import logging
import statistics
from bisect import bisect_right
from datetime import date, timedelta

from . import db, signals
from .i18n import N_, _tr
from .util import fmt_local, iso, tr_n, utcnow, utcnow_iso

log = logging.getLogger(__name__)
KIND = "macro"
SOURCE = N_("FRED (GDPNow: Atlanta Fed), Yahoo (VIX, MOVE)")
YEARS = 11              # ten years of percentiles need one more for yearly changes

# id: (name, unit, transform, frequency, which side is bad). Transforms: level | yoy (% over 12 months) | diff (change to the previous print)
SERIES: dict[str, tuple[str, str, str, str, str | None]] = {
    "DFEDTARU": (N_("Fed faizi (üst sınır)"), "%", "level", "D", "high"),
    "DGS2": (N_("2 yıllık faiz"), "%", "level", "D", "high"),
    "PCEPILFE": (N_("Çekirdek PCE (yıllık)"), "%", "yoy", "M", "high"),
    "CPILFESL": (N_("Çekirdek TÜFE (yıllık)"), "%", "yoy", "M", "high"),
    "UNRATE": (N_("İşsizlik oranı"), "%", "level", "M", "high"),
    "PAYEMS": (N_("Tarım dışı istihdam (aylık değişim)"), N_("bin"), "diff", "M", "low"),
    "ICSA": (N_("Haftalık işsizlik başvurusu"), N_("kişi"), "level", "W", "high"),
    "GDPNOW": (N_("GDPNow (yıllıklandırılmış büyüme)"), "%", "level", "Q", "low"),
    "NFCI": (N_("Chicago Fed finansal koşullar"), N_("endeks"), "level", "W", "high"),
    "DTWEXBGS": (N_("Geniş dolar endeksi"), N_("endeks"), "level", "D", "high"),
    "BAMLH0A0HYM2": (N_("Yüksek getirili tahvil primi"), "%", "level", "D", "high"),
    "BAMLH0A3HYC": (N_("CCC ve altı tahvil primi"), "%", "level", "D", "high"),
    "DGS10": (N_("10 yıllık faiz"), "%", "level", "D", "high"),
    "DFII10": (N_("10 yıllık reel faiz"), "%", "level", "D", "high"),
    "T10Y2Y": (N_("10Y - 2Y faiz farkı"), "%", "level", "D", "low"),
    "WALCL": (N_("Fed bilançosu"), N_("milyon $"), "level", "W", None),
    "RRPONTSYD": (N_("Ters repo"), N_("milyar $"), "level", "D", None),
    "^VIX": ("VIX", N_("endeks"), "level", "D", "high"),
    "^MOVE": (N_("MOVE (tahvil oynaklığı)"), N_("endeks"), "level", "D", "high"),
}
PANELS = [("fed", N_("Fed ve kısa faiz"), ("DFEDTARU", "DGS2")), ("inflation", N_("Enflasyon"), ("PCEPILFE", "CPILFESL")),
          ("jobs", N_("İstihdam"), ("UNRATE", "PAYEMS", "ICSA")), ("growth", N_("Büyüme"), ("GDPNOW",)),
          ("conditions", N_("Finansal koşullar ve dolar"), ("NFCI", "DTWEXBGS")), ("credit", N_("Kredi"), ("BAMLH0A0HYM2", "BAMLH0A3HYC")),
          ("rates", N_("Uzun faiz ve eğri"), ("DGS10", "DFII10", "T10Y2Y")), ("liquidity", N_("Likidite ve oynaklık"), ("WALCL", "RRPONTSYD", "^VIX", "^MOVE"))]
MAX_AGE = {"D": 8, "W": 21, "M": 85, "Q": 130}     # days (a monthly print carries the first day of its month)

# release: (calendar key, name, unit, transform of the print, prints in the expectation, misses in the deviation, texts for a high / low print)
HOT = (N_("Enflasyon inatçı: faiz indirimi beklentisi geriler; uzun vadeli büyüme hisseleri için olumsuz."),
       N_("Enflasyon gevşiyor: faiz indirimi beklentisi güçlenir; büyüme hisseleri için olumlu."))
RELEASES: dict[str, tuple] = {
    "CPILFESL": ("cpi", N_("Çekirdek TÜFE (aylık)"), "%", "mom", 12, 36, HOT),
    "PCEPILFE": ("pce", N_("Çekirdek PCE (aylık)"), "%", "mom", 12, 36, HOT),
    "PAYEMS": ("nfp", N_("Tarım dışı istihdam"), N_("bin"), "diff", 12, 36,
               (N_("İstihdam güçlü: büyüme korkusu azalır ama faizler yükselebilir."), N_("İstihdam zayıf: faizler düşebilir ama büyüme korkusu artar."))),
    "UNRATE": ("nfp", N_("İşsizlik oranındaki değişim"), N_("puan"), "diff", 12, 36,
               (N_("İşsizlik artıyor: büyüme korkusu artar."), N_("İşsizlik düşüyor: ekonomi dayanıklı, faiz indirimi aceleye gelmez."))),
    "ICSA": ("claims", N_("Haftalık işsizlik başvurusu"), N_("kişi"), "level", 4, 52,
             (N_("Başvurular yükseliyor: iş piyasası zayıflıyor olabilir."), N_("Başvurular düşük: iş piyasası sağlam."))),
}


# ── fetch and store ───────────────────────────────────────

def _fred(series: str, start: str) -> list[tuple[str, float]]:
    from .collectors.macro import _fred as call
    out = []
    for o in call("series/observations", series_id=series, sort_order="asc", observation_start=start).get("observations", []):
        try:
            out.append((o["date"], float(o["value"])))
        except ValueError:              # '.' = no value that day
            continue
    return out


def _yahoo(symbol: str, start: str) -> list[tuple[str, float]]:
    import yfinance as yf

    from .stockdata import _yf_lock
    with _yf_lock:
        h = yf.Ticker(symbol).history(start=start, auto_adjust=False)
    return [(ts.date().isoformat(), float(v)) for ts, v in h["Close"].items() if v == v] if len(h) else []


def refresh() -> dict:
    """Daily series only fetch the last two months; the others are re-read in full because they get revised."""
    full, now, ok, failed = (date.today() - timedelta(days=YEARS * 366)).isoformat(), utcnow_iso(), {}, {}
    for s, (_, _, _, freq, _) in SERIES.items():
        last = db.query_one("SELECT MAX(day) d FROM macro_series WHERE series = ?", (s,))["d"]
        start = (date.fromisoformat(last) - timedelta(days=60)).isoformat() if last and freq == "D" else full
        try:
            rows = (_yahoo if s.startswith("^") else _fred)(s, start)
        except Exception as exc:  # noqa: BLE001 - one series down must not stop the others; the stored values stay
            log.warning("macro series %s failed: %s", s, exc)
            failed[s] = str(exc)[:120]
            continue
        with db.tx() as c:
            c.executemany("INSERT INTO macro_series(series, day, value, fetched_at) VALUES (?,?,?,?) "
                          "ON CONFLICT(series, day) DO UPDATE SET value = excluded.value, fetched_at = excluded.fetched_at", [(s, d, v, now) for d, v in rows])
        ok[s] = len(rows)
    return {"ok": ok, "failed": failed}


def load(series: str) -> list[tuple[str, float]]:
    return [(r["day"], r["value"]) for r in db.query("SELECT day, value FROM macro_series WHERE series = ? ORDER BY day", (series,))]


def num(v: float, digits: int = 2, sign: bool = False) -> str:
    """181.000 rather than 181.000,00: decimals say nothing on large counts."""
    return tr_n(v, 0 if v is not None and abs(v) >= 1000 else digits, sign)


# ── arithmetic ────────────────────────────────────────────

def _months(a: str, b: str) -> int:
    return (int(b[:4]) - int(a[:4])) * 12 + int(b[5:7]) - int(a[5:7])


def transform(obs: list[tuple[str, float]], how: str) -> list[tuple[str, float]]:
    """A missing month gives no value (rather than a two-month change passed off as one)."""
    if how == "level":
        return obs
    if how == "yoy":
        by = {d[:7]: v for d, v in obs}
        return [(d, (v / by[k] - 1) * 100) for d, v in obs if (k := f"{int(d[:4]) - 1}{d[4:7]}") in by]
    pairs = [(a, b) for a, b in zip(obs, obs[1:]) if _months(a[0], b[0]) == 1]
    return [(b[0], (b[1] / a[1] - 1) * 100 if how == "mom" else b[1] - a[1]) for a, b in pairs]


def change(xs: list[tuple[str, float]], days: int) -> float | None:
    """Last value minus the value in force `days` earlier."""
    target = (date.fromisoformat(xs[-1][0]) - timedelta(days=days)).isoformat()
    i = bisect_right([d for d, _ in xs], target)
    return xs[-1][1] - xs[i - 1][1] if i else None


def percentile10(xs: list[tuple[str, float]]) -> tuple[float, float]:
    """(share of the last ten years at or below today's value, years really covered)."""
    start = (date.fromisoformat(xs[-1][0]) - timedelta(days=3653)).isoformat()
    w = [x for x in xs if x[0] >= start]
    return sum(v <= xs[-1][1] for _, v in w) / len(w) * 100, (date.fromisoformat(w[-1][0]) - date.fromisoformat(w[0][0])).days / 365.25


def expectation(xs: list[float], n: int, k: int) -> tuple[float, float] | None:
    """(expected next print, standard deviation of the rule's last k misses). None without at least 12 past misses."""
    miss = [xs[i] - statistics.mean(xs[i - n:i]) for i in range(n, len(xs))][-k:]
    if len(miss) < 12:
        return None
    sd = statistics.pstdev(miss)
    return (statistics.mean(xs[-n:]), sd) if sd > 0 else None


def surprise(series: str, obs: list[tuple[str, float]]) -> dict | None:
    key, name, unit, how, n, k, _ = RELEASES[series]
    xs = transform(obs, how)
    if len(xs) < 2:
        return None
    e = expectation([v for _, v in xs[:-1]], n, k)
    if not e:
        return None
    return {"series": series, "release": key, "name": _tr(name), "unit": _tr(unit), "day": xs[-1][0], "actual": round(xs[-1][1], 3), "expected": round(e[0], 3),
            "std": round(e[1], 3), "z": round((xs[-1][1] - e[0]) / e[1], 2)}


# ── panels, signals, scenarios ────────────────────────────

def series_view(s: str, today: date) -> dict:
    name, unit, how, freq, bad = SERIES[s]
    xs = transform(load(s), how)
    v = {"series": s, "name": _tr(name), "unit": _tr(unit), "day": None, "value": None, "chg_1w": None, "chg_3m": None, "chg_1y": None, "pct_10y": None,
         "pct_years": None, "signal": None, "stale": False}
    if not xs:
        return v
    p, years = percentile10(xs)
    r = lambda x: None if x is None else round(x, 3)  # noqa: E731
    side = p if bad == "high" else 100 - p if bad == "low" else 0
    enough = years >= 2
    return v | {"day": xs[-1][0], "value": r(xs[-1][1]), "chg_1w": r(change(xs, 7)) if freq in "DW" else None, "chg_3m": r(change(xs, 91)), "chg_1y": r(change(xs, 365)),
                "pct_10y": round(p) if enough else None, "pct_years": round(years, 1), "signal": signals.color(3 if side >= 90 else 2 if side >= 75 else 0) if enough else None,
                "stale": (today - date.fromisoformat(xs[-1][0])).days > MAX_AGE[freq]}


def found(data: dict[str, list[tuple[str, float]]]) -> tuple[list[dict], set]:
    out, checked = [], set()

    def add(key, sev, value, threshold, crossed, headline, day, payload=None):
        out.append({"symbol": None, "key": key, "severity": sev, "value": value, "threshold": threshold, "crossed": crossed, "headline": headline, "as_of": day, "payload": payload})
    for s in RELEASES:
        x = surprise(s, data.get(s) or [])
        if not x:
            continue
        checked.add(("", "surprise:" + s))
        if abs(x["z"]) >= 1:
            up = x["z"] > 0
            text = RELEASES[s][6][0 if up else 1]
            # the print's date is part of `crossed`, so a second surprise in a row is reported as a change
            add("surprise:" + s, 3, x["z"], 1 if up else -1, f"z{'>=1' if up else '<=-1'} {x['day']}",
                _tr("{0} beklentinin {1} geldi: {2}, beklenen {3} ({4} std).", x["name"], _tr("üstünde") if up else _tr("altında"), num(x["actual"]), num(x["expected"]),
                    tr_n(x["z"], 1, True)), x["day"], x | {"meaning": _tr(text)})
    hy, y2, fci = (data.get(k) or [] for k in ("BAMLH0A0HYM2", "DGS2", "NFCI"))
    if len(hy) > 20:
        checked.add(("", "hy_spread"))
        bp = round((hy[-1][1] - hy[-21][1]) * 100, 1)
        if bp >= 50:
            add("hy_spread", 3, bp, 50, "hy_20d>=+50bp", _tr("Yüksek getirili tahvil primi 20 günde {0} baz puan açıldı ({1}%).", tr_n(bp, 0, True), tr_n(hy[-1][1], 2)), hy[-1][0])
    if len(y2) > 5:
        checked.add(("", "y2_week"))
        bp = round((y2[-1][1] - y2[-6][1]) * 100, 1)
        if abs(bp) >= 25:
            add("y2_week", 2, bp, 25 if bp > 0 else -25, "2y_week>=+25bp" if bp > 0 else "2y_week<=-25bp",
                _tr("2 yıllık faiz bir haftada {0} baz puan oynadı ({1}%).", tr_n(bp, 0, True), tr_n(y2[-1][1], 2)), y2[-1][0])
    if len(fci) > 1:
        checked.add(("", "nfci_sign"))
        a, b = fci[-2][1], fci[-1][1]
        if (a < 0) != (b < 0):
            add("nfci_sign", 3, b, 0, "nfci>0" if b >= 0 else "nfci<0", _tr("Finansal koşullar ortalamadan sıkı bölgeye geçti (NFCI {0}).", tr_n(b, 2)) if b >= 0 else
                _tr("Finansal koşullar ortalamadan gevşek bölgeye geçti (NFCI {0}).", tr_n(b, 2)), fci[-1][0])
    return out, checked


def upcoming(data: dict[str, list[tuple[str, float]]], days: int = 45) -> list[dict]:
    """Next date of each release with three outcomes: one standard deviation above, in line, one below."""
    now, out = utcnow(), []
    for r in db.query("SELECT key, name, MIN(release_at) at FROM macro_calendar WHERE release_at >= ? AND release_at <= ? AND key IN ('cpi','pce','nfp','claims','fomc') "
                      "GROUP BY key ORDER BY at", (iso(now), iso(now + timedelta(days=days)))):
        row = {"release": r["key"], "name": _tr(r["name"]), "at": fmt_local(r["at"], "%Y-%m-%d %H:%M"), "scenarios": [], "expected": None, "missing": None}
        out.append(row)
        if r["key"] == "fomc":
            ff, y2 = data.get("DFEDTARU"), data.get("DGS2")
            if ff and y2:
                row["expected"] = {"policy_rate": ff[-1][1], "y2_minus_policy_bp": round((y2[-1][1] - ff[-1][1]) * 100),
                                   "note": _tr("2 yıllık faiz politika faizinin üstündeyse piyasa artırım, altındaysa indirim yönüne ağırlık veriyor demektir.")}
            row["scenarios"] = [{"case": "hawkish", "if": _tr("faiz artırımı ya da indirimlerin ötelenmesi"), "meaning": _tr("Kısa faizler ve dolar yükselir; yüksek çarpanlı hisseler için olumsuz.")},
                                {"case": "in_line", "if": _tr("faiz ve mesaj değişmez"), "meaning": _tr("Sınırlı tepki; dikkat basın toplantısına kayar.")},
                                {"case": "dovish", "if": _tr("faiz indirimi ya da indirim sinyali"), "meaning": _tr("Faizler geriler; büyüme hisseleri için olumlu, gerekçe zayıf ekonomiyse etkisi terse dönebilir.")}]
            continue
        s = next(k for k, v in RELEASES.items() if v[0] == r["key"])
        _, name, unit, how, n, k, (hi, lo) = RELEASES[s]
        e = expectation([v for _, v in transform(data.get(s) or [], how)], n, k)
        if not e:
            row["missing"] = _tr("beklenti için yeterli geçmiş yok")
            continue
        a, b = e[0] - e[1], e[0] + e[1]
        row["expected"] = {"series": s, "what": _tr(name), "unit": _tr(unit), "value": round(e[0], 2), "std": round(e[1], 2), "rule": _tr("son {0} açıklamanın ortalaması", n)}
        row["scenarios"] = [{"case": "high", "if": f"> {num(b)}", "above": round(b, 3), "meaning": _tr(hi)}, {"case": "in_line", "if": f"{num(a)} … {num(b)}", "meaning": _tr("Beklenti aralığında: sınırlı tepki.")},
                            {"case": "low", "if": f"< {num(a)}", "below": round(a, 3), "meaning": _tr(lo)}]
    return out


def snapshot(panels: list[dict], today: date) -> None:
    body = {i["series"]: [i["day"], i["value"], i["signal"]] for p in panels for i in p["series"] if i["day"]}
    if body:
        db.execute("INSERT INTO macro_snapshots(day, created_at, body) VALUES (?,?,?) ON CONFLICT(day) DO UPDATE SET created_at = excluded.created_at, body = excluded.body",
                   (today.isoformat(), utcnow_iso(), json.dumps(body)))


def day_changes(panels: list[dict], today: date) -> dict:
    """What is different from the last stored day before today: new observations, revised values, changed colours."""
    r = db.query_one("SELECT day, body FROM macro_snapshots WHERE day < ? ORDER BY day DESC LIMIT 1", (today.isoformat(),))
    if not r:
        return {"since": None, "items": []}
    old, out = json.loads(r["body"]), []
    for p in panels:
        for i in p["series"]:
            o = old.get(i["series"])
            if not o or not i["day"] or o == [i["day"], i["value"], i["signal"]]:
                continue
            out.append({"series": i["series"], "name": i["name"], "unit": i["unit"], "panel": p["key"], "prev_day": o[0], "prev_value": o[1], "day": i["day"], "value": i["value"],
                        "change": round(i["value"] - o[1], 3), "prev_signal": o[2], "signal": i["signal"], "kind": "new" if i["day"] > o[0] else "revised" if i["value"] != o[1] else "colour",
                        "colour_changed": o[2] != i["signal"]})
    out.sort(key=lambda x: not x["colour_changed"])
    return {"since": r["day"], "items": out}


def compute() -> dict:
    today = date.today()
    data = {s: load(s) for s in SERIES}
    panels = []
    for key, name, ids in PANELS:
        items = [series_view(s, today) for s in ids]
        worst = max(({"red": 3, "yellow": 2, "green": 0}.get(i["signal"], -1) for i in items), default=-1)
        panels.append({"key": key, "name": _tr(name), "signal": signals.color(worst) if worst >= 0 else None, "series": items})
    flat = [i for p in panels for i in p["series"]]
    missing = [_tr("{0}: veri yok", i["name"]) for i in flat if i["value"] is None] + [_tr("{0}: son veri eski ({1})", i["name"], i["day"]) for i in flat if i["stale"]]
    missing += [_tr("{0}: yüzdelik {1} yıllık veriyle", i["name"], tr_n(i["pct_years"], 1)) for i in flat if i["pct_10y"] is not None and i["pct_years"] < 9.5]
    missing.append(_tr("anket konsensüsü (ücretsiz kaynak yok; beklenti son açıklamaların ortalamasıdır)"))
    up = upcoming(data)
    dated = {u["release"] for u in up}
    missing += [_tr("{0}: sonraki tarih takvimde yok", _tr(n)) for k, n in (("cpi", N_("TÜFE")), ("nfp", N_("İstihdam")), ("pce", "PCE"), ("fomc", "FOMC")) if k not in dated]
    days = [i["day"] for i in flat if i["day"]]
    moved = day_changes(panels, today)
    if moved["since"] is None:
        missing.append(_tr("önceki günün makro kaydı (karşılaştırma ilk kayıttan sonraki gün başlar)"))
    return {"as_of": max(days, default=None), "source": _tr(SOURCE), "panels": panels, "surprises": [x for s in RELEASES if (x := surprise(s, data[s]))],
            "upcoming": up, "since_yesterday": moved, "missing": missing,
            "colour_rule": _tr("Renk, serinin olumsuz yöndeki 10 yıllık yüzdeliğidir: 75 üstü sarı, 90 üstü kırmızı.")}


def run(fetch: bool = True) -> dict:
    res = refresh() if fetch else {"failed": {}}
    r = compute()
    r["fetch_errors"] = res["failed"]
    snapshot(r["panels"], date.today())
    f, checked = found({s: load(s) for s in SERIES})
    signals.sync(KIND, f, checked)
    return r


def context_block() -> dict:
    nxt = min(signals.next_run((0, 1, 2, 3, 4, 5), 7, 20), signals.next_run((0, 1, 2, 3, 4), 15, 20))
    if not db.query_one("SELECT 1 FROM macro_series LIMIT 1"):
        return signals.empty_block(_tr(SOURCE), "macro --json", nxt)
    r = compute()
    red, yellow = ([p["name"] for p in r["panels"] if p["signal"] == c] for c in ("red", "yellow"))
    keep = ("series", "name", "unit", "day", "value", "chg_1w", "chg_3m", "chg_1y", "pct_10y", "signal")
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=2 if red else 0,
                         headline=_tr("8 makro panelin {0} tanesi kırmızı, {1} tanesi sarı.", len(red), len(yellow)),
                         metrics={"panels": [{"key": p["key"], "name": p["name"], "signal": p["signal"], "series": [{k: i[k] for k in keep} for i in p["series"]]} for p in r["panels"]],
                                  "surprises": [x for x in r["surprises"] if abs(x["z"]) >= 1], "upcoming": r["upcoming"][:3], "since_yesterday": r["since_yesterday"]}, next_check=nxt, missing=r["missing"])
