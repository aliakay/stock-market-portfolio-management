"""Large investors: quarterly 13F-HR filings of about 30 funds. `borsa-radar funds [SYM] --json`.

Source: SEC EDGAR. A 13F lists US-listed long positions at the quarter end and is due 45 days later: it is always old news, it shows
no shorts, and here options and bonds are left out. Filings name a CUSIP, not a ticker; tickers come from the SEC's own
fails-to-deliver files (`cusip_map`), and a holding whose CUSIP is not there keeps symbol NULL and is counted in `missing`.

A change is the difference between a fund's two newest consecutive quarters. Funds that did not file both are not compared.
"""

from __future__ import annotations

import io
import json
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import yaml

from .. import db, signals
from ..i18n import N_, _tr
from ..util import tr_n
from .sec import _get

log = logging.getLogger(__name__)
KIND = "funds"
SOURCE = N_("SEC EDGAR 13F-HR (çeyreklik; opsiyon ve tahvil hariç)")
QUARTERS = 3                 # newest quarters kept per fund
MIN_FUNDS = 2                # a signal needs at least this many funds doing the same
MOVE_PCT = 10.0              # a smaller change in shares counts as "held"
FTD_FILES = 6                # half-month files read for the CUSIP map
FTD = "https://www.sec.gov/files/data/fails-deliver-data/cnsfails{}.zip"
ACTION_TR = {"new": N_("yeni giriş"), "exit": N_("çıkış"), "add": N_("artırdı"), "cut": N_("azalttı"), "held": N_("aynı")}


@lru_cache(maxsize=1)
def funds() -> dict[str, dict]:
    return yaml.safe_load((Path(__file__).parent.parent / "f13_funds.yaml").read_text(encoding="utf-8"))


# ── EDGAR ─────────────────────────────────────────────────

def _text(el, tag: str) -> str | None:
    x = el.find(f".//{{*}}{tag}")
    return x.text.strip() if x is not None and x.text else None


def parse_table(xml: bytes) -> list[list]:
    """[[cusip, issuer, shares, value]] summed per CUSIP (one stock is often split over several rows)."""
    out: dict[str, list] = {}
    for t in ET.fromstring(xml).iter():
        if not t.tag.endswith("}infoTable") and t.tag != "infoTable":
            continue
        if _text(t, "putCall") or _text(t, "sshPrnamtType") != "SH":
            continue
        cusip = (_text(t, "cusip") or "").upper().zfill(9)
        r = out.setdefault(cusip, [cusip, _text(t, "nameOfIssuer") or "", 0.0, 0.0])
        r[2] += float(_text(t, "sshPrnamt") or 0)
        r[3] += float(_text(t, "value") or 0)
    return [r for r in out.values() if r[2] > 0]


def list_filings(cik: int) -> list[dict]:
    r = _get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()["filings"]["recent"]
    return [{"form": f, "filed": d, "accession": a, "period": p, "cik": cik} for f, d, a, p in zip(r["form"], r["filingDate"], r["accessionNumber"], r["reportDate"])
            if f in ("13F-HR", "13F-HR/A")]


def fetch_filing(f: dict) -> dict:
    base = f"https://www.sec.gov/Archives/edgar/data/{f['cik']}/{f['accession'].replace('-', '')}/"
    amendment = None
    if f["form"].endswith("/A"):
        amendment = (_text(ET.fromstring(_get(base + "primary_doc.xml").content), "amendmentType") or "RESTATEMENT").upper()
    names = [i["name"] for i in _get(base + "index.json").json()["directory"]["item"] if i["name"].lower().endswith(".xml") and i["name"] != "primary_doc.xml"]
    if not names:
        raise ValueError("no information table")
    return f | {"amendment": amendment, "url": base, "table": parse_table(_get(base + names[0]).content)}


def rebuild(fund: str, period: str) -> None:
    """Holdings of one quarter from its filings in order: a restatement replaces, 'new holdings' adds."""
    held: dict[str, list] = {}
    for f in db.query("SELECT form, amendment, body FROM f13_filings WHERE fund = ? AND period = ? ORDER BY filed, accession", (fund, period)):
        if not (f["amendment"] or "").startswith("NEW"):
            held = {}
        for cusip, name, shares, value in json.loads(f["body"]):
            old = held.get(cusip)
            held[cusip] = [cusip, name, shares + (old[2] if old else 0), value + (old[3] if old else 0)]
    with db.tx() as c:
        c.execute("DELETE FROM f13_holdings WHERE fund = ? AND period = ?", (fund, period))
        c.executemany("INSERT INTO f13_holdings(fund, period, cusip, symbol, name, shares, value) VALUES (?,?,?,(SELECT symbol FROM cusip_map WHERE cusip = ?),?,?,?)",
                      [(fund, period, h[0], h[0], *h[1:]) for h in held.values()])


def collect() -> dict:
    """New filings of every fund; returns counts and the funds that failed."""
    new, failed = 0, {}
    for key, f in funds().items():
        try:
            rows = [x for cik in (f["cik"], *f.get("also", [])) for x in list_filings(cik)]
            keep = sorted({x["period"] for x in rows}, reverse=True)[:QUARTERS]
            have = {r["accession"] for r in db.query("SELECT accession FROM f13_filings WHERE fund = ?", (key,))}
            touched = set()
            for x in sorted((x for x in rows if x["period"] in keep and x["accession"] not in have), key=lambda x: x["filed"]):
                d = fetch_filing(x)
                db.execute("INSERT OR REPLACE INTO f13_filings(accession, fund, period, form, amendment, filed, url, rows, body) VALUES (?,?,?,?,?,?,?,?,?)",
                           (d["accession"], key, d["period"], d["form"], d["amendment"], d["filed"], d["url"], len(d["table"]), json.dumps(d["table"])))
                touched.add(d["period"])
                new += 1
            for p in touched:
                rebuild(key, p)
            if keep:
                for t in ("f13_filings", "f13_holdings"):
                    db.execute(f"DELETE FROM {t} WHERE fund = ? AND period < ?", (key, keep[-1]))
        except Exception as exc:  # noqa: BLE001 - one fund must not stop the others; its stored quarters stay
            log.warning("13F %s failed: %s", key, exc)
            failed[key] = str(exc)[:160]
    return {"new": new, "failed": failed}


# ── CUSIP → ticker ────────────────────────────────────────

def _halves(today: date, n: int) -> list[str]:
    out, y, m, h = [], today.year, today.month, "b" if today.day > 15 else "a"
    while len(out) < n:
        out.append(f"{y}{m:02d}{h}")
        if h == "b":
            h = "a"
        else:
            h, m = "b", m - 1
            if m == 0:
                y, m = y - 1, 12
    return out


def parse_ftd(text: str) -> dict[str, tuple[str, str]]:
    """cusip → (symbol, day); the newest row of a CUSIP wins."""
    out: dict[str, tuple[str, str]] = {}
    for line in text.splitlines()[1:]:
        p = line.split("|")
        if len(p) < 5 or not re.fullmatch(r"\d{8}", p[0]) or not re.fullmatch(r"[A-Z][A-Z.]{0,6}", p[2]):
            continue
        day = f"{p[0][:4]}-{p[0][4:6]}-{p[0][6:]}"
        if p[1] not in out or day > out[p[1]][1]:
            out[p[1]] = (p[2].replace(".", "-"), day)
    return out


def refresh_cusips(today: date | None = None) -> int:
    """Read the half-month files not read yet. They appear about two to four weeks after the period, so 404 is normal for the newest."""
    done, n = set((db.get_cursor("f13_ftd_files") or "").split()), 0
    ok = set()
    for half in _halves(today or date.today(), FTD_FILES + 3):
        if len(ok) >= FTD_FILES:
            break
        if half in done:
            ok.add(half)
            continue
        try:
            z = zipfile.ZipFile(io.BytesIO(_get(FTD.format(half)).content))
        except Exception as exc:  # noqa: BLE001
            log.info("fails-to-deliver %s: %s", half, str(exc)[:80])
            continue
        m = parse_ftd(z.read(z.namelist()[0]).decode("latin-1"))
        with db.tx() as c:
            c.executemany("INSERT INTO cusip_map(cusip, symbol, day) VALUES (?,?,?) ON CONFLICT(cusip) DO UPDATE SET symbol = excluded.symbol, day = excluded.day "
                          "WHERE excluded.day > cusip_map.day", [(k, *v) for k, v in m.items()])
        ok.add(half)
        n += len(m)
    if n:
        db.set_cursor("f13_ftd_files", " ".join(sorted(ok)))
        db.execute("UPDATE f13_holdings SET symbol = (SELECT m.symbol FROM cusip_map m WHERE m.cusip = f13_holdings.cusip)")
    return n


# ── reading ───────────────────────────────────────────────

def _symbols(symbol: str) -> tuple[str, str]:
    """BRK-B is BRKB in some SEC files."""
    s = symbol.upper()
    return s, s.replace("-", "")


def quarters() -> dict[str, list[dict]]:
    """fund → its stored quarters, newest first, with the first filing day."""
    out: dict[str, list[dict]] = {}
    for r in db.query("SELECT fund, period, MIN(filed) filed, (SELECT url FROM f13_filings x WHERE x.fund = f.fund AND x.period = f.period ORDER BY filed DESC LIMIT 1) url "
                      "FROM f13_filings f GROUP BY fund, period ORDER BY period DESC"):
        out.setdefault(r["fund"], []).append(dict(r))
    return out


def _next_quarter(period: str) -> str:
    d = date.fromisoformat(period) + timedelta(days=1)
    m = d.month + 3
    first = date(d.year + (m - 1) // 12, (m - 1) % 12 + 1, 1)
    return (first - timedelta(days=1)).isoformat()


def period_now() -> str | None:
    """The newest quarter that most funds have filed; early filers of the next one wait for the others."""
    r = db.query("SELECT period, COUNT(DISTINCT fund) n FROM f13_filings GROUP BY period ORDER BY period DESC")
    top = max((x["n"] for x in r), default=0)
    return next((x["period"] for x in r if x["n"] >= top / 2), None)


def _split(symbol: str, a: str, b: str) -> float:
    f = 1.0
    for r in db.query("SELECT ratio FROM splits WHERE symbol = ? AND day > ? AND day <= ?", (symbol.upper(), a, b)):
        f *= r["ratio"]
    return f


def stock(symbol: str, qs: dict | None = None, period: str | None = None) -> dict | None:
    """What each fund did in this stock in the newest quarter. None = nothing stored at all."""
    qs, period = qs or quarters(), period or period_now()
    if not period:
        return None
    syms = _symbols(symbol)
    rows: dict[tuple, dict] = {}
    for r in db.query("SELECT fund, period, SUM(shares) shares, SUM(value) value FROM f13_holdings WHERE symbol IN (?,?) GROUP BY fund, period", syms):
        rows[(r["fund"], r["period"])] = dict(r)
    totals = {r["fund"]: r["v"] for r in db.query("SELECT fund, SUM(value) v FROM f13_holdings WHERE period = ? GROUP BY fund", (period,))} if rows else {}
    items, compared, not_compared = [], 0, []
    for key, f in funds().items():
        have = {q["period"]: q for q in qs.get(key, [])}
        prev = next((p for p in have if _next_quarter(p) == period), None)
        if period not in have or prev is None:
            not_compared.append(f["name"])
            continue
        compared += 1
        a, b = rows.get((key, prev)), rows.get((key, period))
        if not a and not b:
            continue
        old, new = (a["shares"] * _split(symbol, prev, period) if a else 0.0), (b["shares"] if b else 0.0)
        chg = (new / old - 1) * 100 if old else None
        act = "new" if not old else "exit" if not new else "add" if chg >= MOVE_PCT else "cut" if chg <= -MOVE_PCT else "held"
        total = totals.get(key)
        items.append({"fund": f["name"], "action": act, "action_tr": _tr(ACTION_TR[act]), "shares": round(new), "prev_shares": round(old), "change_pct": None if chg is None else round(chg, 1),
                      "value_usd": round(b["value"]) if b else 0, "weight_pct": round(b["value"] / total * 100, 2) if b and total else 0, "filed": have[period]["filed"], "url": have[period]["url"]})
    order = list(ACTION_TR)
    items.sort(key=lambda x: (order.index(x["action"]), -x["value_usd"]))
    n = {k: sum(x["action"] == k for x in items) for k in order}
    return {"symbol": symbol.upper(), "period": period, "source": _tr(SOURCE), "funds_compared": compared, "not_compared": not_compared, "counts": n, "holders": sum(x["shares"] > 0 for x in items), "items": items}


def held() -> list[str]:
    """Stocks of the real portfolio (never the separate portfolios)."""
    from .. import portfolio
    return list(dict.fromkeys(p["symbol"] for p in portfolio.positions() if p["asset"] in ("stock", "etf") and p["value"] > 1))


def _why_unknown(symbol: str) -> str | None:
    return None if db.query_one("SELECT 1 FROM cusip_map WHERE symbol IN (?,?) LIMIT 1", _symbols(symbol)) else _tr("{0}: CUSIP eşlemesi yok, fon verisi doğrulanamadı", symbol)


def compute(symbols: list[str] | None = None) -> dict:
    qs, period = quarters(), period_now()
    syms = held() if symbols is None else symbols
    items = [s for s in (stock(x, qs, period) for x in syms) if s]
    missing = [m for m in (_why_unknown(s) for s in syms) if m]
    late = [f["name"] for k, f in funds().items() if period and period not in {q["period"] for q in qs.get(k, [])}]
    if late:
        missing.append(_tr("{0} dönemi bildirimi olmayan fonlar: {1}", period, ", ".join(late)))
    u = db.query_one("SELECT COUNT(*) n, SUM(symbol IS NULL) u FROM f13_holdings WHERE period = ?", (period,)) if period else None
    if u and u["u"]:
        missing.append(_tr("{0} pozisyondan {1} tanesinin hisse kodu bulunamadı", u["n"], u["u"]))
    return {"as_of": period, "source": _tr(SOURCE), "filed_until": max((q["filed"] for v in qs.values() for q in v if q["period"] == period), default=None),
            "funds": len(qs), "stocks": items, "missing": missing,
            "note": _tr("13F çeyrek sonundaki uzun pozisyonları 45 güne kadar gecikmeyle gösterir; açığa satış ve opsiyonlar yoktur.")}


def found(r: dict) -> tuple[list[dict], set]:
    out, checked = [], set()
    for s in r["stocks"]:
        if not s["funds_compared"] or _why_unknown(s["symbol"]):
            continue
        for act, text in (("new", N_("{0}: {1} büyük fon yeni girdi ({2}, {3} dönemi).")), ("exit", N_("{0}: {1} büyük fon tamamen çıktı ({2}, {3} dönemi)."))):
            checked.add((s["symbol"], act))
            who = [x["fund"] for x in s["items"] if x["action"] == act]
            if len(who) >= MIN_FUNDS:
                out.append({"symbol": s["symbol"], "key": act, "severity": 2, "value": len(who), "threshold": MIN_FUNDS, "crossed": f"funds_{act}>={MIN_FUNDS} @{s['period']}",
                            "headline": _tr(text, s["symbol"], len(who), ", ".join(who), s["period"]), "as_of": s["period"], "payload": {"funds": who}})
    return out, checked


def run(fetch: bool = True) -> dict:
    res = {"failed": {}}
    if fetch:
        res = collect()
        refresh_cusips()
    r = compute()
    r["fetch_errors"] = res["failed"]
    if res["failed"]:
        r["missing"].append(_tr("bu çalışmada okunamayan fonlar: {0}", ", ".join(funds()[k]["name"] for k in res["failed"])))
    f, checked = found(r)
    signals.sync(KIND, f, checked)
    signals.drop_symbols(KIND, held())
    return r


def brief(s: dict) -> dict:
    keep = ("fund", "action", "shares", "change_pct", "value_usd", "weight_pct")
    return {k: s[k] for k in ("symbol", "period", "holders", "counts", "funds_compared")} | {"items": [{k: x[k] for k in keep} for x in s["items"]]}


def context_block() -> dict:
    nxt = signals.next_run((1, 2, 3, 4, 5), 3, 50)
    if not db.query_one("SELECT 1 FROM f13_filings LIMIT 1"):
        return signals.empty_block(_tr(SOURCE), "funds --json", nxt)
    r = compute()
    both = [s for s in r["stocks"] if s["counts"]["new"] >= MIN_FUNDS or s["counts"]["exit"] >= MIN_FUNDS]
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0,
                         headline=_tr("{0} dönemi: portföydeki {1} hisseden {2} tanesine en az {3} büyük fon girdi ya da çıktı.", r["as_of"], len(r["stocks"]), len(both), MIN_FUNDS),
                         metrics={"funds": r["funds"], "filed_until": r["filed_until"], "stocks": [brief(s) for s in r["stocks"]]}, next_check=nxt, missing=r["missing"], note=r["note"])
