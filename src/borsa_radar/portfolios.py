"""Separate portfolios, real or virtual (paper money), next to the main one.

The main portfolio is the ledger in portfolio.py (trades / cash_flows, sub-portfolios P1, P2 …). Every other portfolio
keeps its own append-only journal in `portfolio_entries`. Nothing here writes to the main ledger's tables, the watchlist,
theses or alerts, so an extra portfolio cannot change any real total, return, risk, tax or behavior number. The numbers
come from the same replay engine (`portfolio._build`), fed with the journal's events.

Journal lines (JSONL; see README): common fields id, ts, type, portfolio, then
  deposit     amount, currency
  buy | sell  symbol, qty, price, fee, currency, price_source, reason, sources, horizon, invalidation, confidence
  benchmark   symbol (SPY), qty, price, fee, price_source: what the same money bought of the index
  postmortem  ref, verdict (decision | market | luck), note
  correction  ref, note and the corrected fields. The original line stays; the numbers use the corrected values.

Nothing in this module can place an order: it only records and values what it is told.
"""

from __future__ import annotations

import json
import logging
import math
import re
import uuid
from datetime import date, datetime, timedelta, timezone

from . import config, db, portfolio, prices
from .i18n import N_, _tr, render
from .util import iso, utcnow, utcnow_iso

log = logging.getLogger(__name__)

KINDS = {"virtual": N_("Sanal"), "real": N_("Gerçek para")}
CONFIDENCE = {"low": N_("Düşük"), "medium": N_("Orta"), "high": N_("Yüksek")}
VERDICTS = {"decision": N_("Kararın kendisi"), "market": N_("Piyasa koşulu"), "luck": N_("Şans")}
BENCH = "SPY"
CODE = re.compile(r"[A-Z0-9]{2,12}")
SYMBOL = re.compile(r"[A-Z0-9^][A-Z0-9.\-=^]{0,14}")
CURRENCY = re.compile(r"[A-Z]{3}")
CASH_TOL = 0.005        # rounding allowed when a buy uses up the cash
FX_TOL = 0.01           # a currency's daily close still moves after the trade; a settled journal must stay valid
QTY_TOL = 1e-6
FUTURE_TOL = timedelta(minutes=5)

NUMBERS = {"amount", "qty", "price", "fee"}
FIELDS = {
    "deposit": ("amount", "currency"),
    "buy": ("symbol", "qty", "price", "fee", "currency", "price_source", "reason", "sources", "horizon", "invalidation", "confidence"),
    "benchmark": ("symbol", "qty", "price", "fee", "price_source"),
    "postmortem": ("ref", "verdict", "note"),
    "correction": ("ref", "note"),
}
FIELDS["sell"] = FIELDS["buy"]
# may be left out: a sale has no new horizon / invalidation / confidence, and a real portfolio needs only the numbers
OPTIONAL_SELL = {"sources", "horizon", "invalidation", "confidence"}
OPTIONAL_REAL = OPTIONAL_SELL | {"price_source", "reason"}


class EntryError(portfolio.LedgerError):
    """Why a portfolio or a journal line was refused."""


# ── portfolios ────────────────────────────────────────────

def list_(include_archived: bool = False) -> list[dict]:
    rows = db.query(f"SELECT * FROM portfolios {'' if include_archived else 'WHERE archived = 0'} ORDER BY is_main DESC, id")
    return [dict(r) for r in rows]


def get(code: str) -> dict:
    r = db.query_one("SELECT * FROM portfolios WHERE code = ?", (str(code).strip().upper(),))
    if not r:
        raise EntryError(_tr("portföy bulunamadı: {0}", code))
    return dict(r)


def add(code: str, name: str, kind: str = "virtual", currency: str = "USD", cash: float = 0) -> dict:
    """Create a portfolio; `cash` > 0 books the starting money as its first deposit."""
    code, currency, name = code.strip().upper(), (currency or "USD").strip().upper(), name.strip()
    if not CODE.fullmatch(code):
        raise EntryError(_tr("kod 2-12 harf/rakam olmalı (örn. CLAUDE)"))
    if not name:
        raise EntryError(_tr("ad boş olamaz"))
    if kind not in KINDS:
        raise EntryError(_tr("tür real veya virtual olmalı"))
    if not CURRENCY.fullmatch(currency):
        raise EntryError(_tr("para birimi 3 harf olmalı (örn. USD)"))
    if not math.isfinite(cash) or cash < 0:
        raise EntryError(_tr("başlangıç nakdi 0 ya da daha büyük olmalı"))
    if db.query_one("SELECT 1 FROM portfolios WHERE code = ? UNION SELECT 1 FROM subportfolios WHERE upper(code) = ?", (code, code)):
        raise EntryError(_tr("{0} zaten var", code))
    now = utcnow_iso()
    with db.tx() as c:
        pid = c.execute("INSERT INTO portfolios(code, name, kind, currency, created_at) VALUES (?,?,?,?,?)",
                        (code, name, kind, currency, now)).lastrowid
        if cash:
            _insert(c, pid, "start-cash", now, "deposit", {"amount": float(cash), "currency": currency}, "manual")
    return get(code)


def archive(code: str, archived: bool = True) -> dict:
    p = get(code)
    if p["is_main"]:
        raise EntryError(_tr("ana portföy arşivlenemez"))
    db.execute("UPDATE portfolios SET archived = ? WHERE id = ?", (int(archived), p["id"]))
    return get(code)


# ── journal lines ─────────────────────────────────────────

def _insert(c, pid: int, ext_id: str, ts: str, type_: str, body: dict, source: str) -> int:
    return c.execute("INSERT INTO portfolio_entries(portfolio_id, ext_id, ts, type, body, source, created_at) VALUES (?,?,?,?,?,?,?)",
                     (pid, ext_id, ts, type_, json.dumps(body, ensure_ascii=False, sort_keys=True), source, utcnow_iso())).lastrowid


def _entries(pid: int, c=None) -> list[dict]:
    sql = "SELECT * FROM portfolio_entries WHERE portfolio_id = ? ORDER BY id"
    rows = c.execute(sql, (pid,)).fetchall() if c else db.query(sql, (pid,))
    return [{"id": r["id"], "ext_id": r["ext_id"], "ts": r["ts"], "type": r["type"], "body": json.loads(r["body"])} for r in rows]


def _ts(value) -> str:
    try:
        if not isinstance(value, str) or "T" not in value.strip().replace(" ", "T"):   # a bare date has no time of day
            raise ValueError
        d = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        d = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise EntryError(_tr("ts ISO biçiminde tarih ve saat olmalı (UTC), örn. 2026-01-05T15:30:00Z")) from None
    if d > utcnow() + FUTURE_TOL:
        raise EntryError(_tr("ts gelecekte olamaz: {0}", value))
    return iso(d)


def _field(name: str, v):
    """One validated, normalised field value."""
    if name in NUMBERS:
        try:
            ok = not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
        except OverflowError:
            ok = False
        if not ok:
            raise EntryError(_tr("{0} sayı olmalı", name))
        if v < 0 or (v == 0 and name != "fee"):
            raise EntryError(_tr("{0} sıfırdan büyük olmalı", name) if name != "fee" else _tr("fee eksi olamaz"))
        return float(v)
    if name == "sources":
        v = [v] if isinstance(v, (str, dict)) else v
        if not isinstance(v, list) or not all((isinstance(x, str) and x.strip()) or (isinstance(x, dict) and (x.get("url") or x.get("title")))
                                              for x in v):
            raise EntryError(_tr("sources metinlerden ya da title/url nesnelerinden oluşan bir liste olmalı"))
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool) and name in ("ref", "horizon"):
        v = str(v)
    if not isinstance(v, str) or not v.strip():
        raise EntryError(_tr("{0} dolu bir metin olmalı", name))
    v = v.strip()
    if name == "symbol":
        v = re.sub(r"^([A-Z]+)\.([AB])$", r"\1-\2", v.upper())     # class shares: BRK.B → BRK-B
        if portfolio.parse_occ(v):
            raise EntryError(_tr("opsiyonlar bu defterde desteklenmiyor: {0}", v))
        if not SYMBOL.fullmatch(v):
            raise EntryError(_tr("geçersiz sembol: {0}", v))
    elif name == "currency":
        v = v.upper()
        if not CURRENCY.fullmatch(v):
            raise EntryError(_tr("para birimi 3 harf olmalı (örn. USD)"))
    elif name == "confidence" and v not in CONFIDENCE:
        raise EntryError(_tr("confidence low, medium ya da high olmalı"))
    elif name == "verdict" and v not in VERDICTS:
        raise EntryError(_tr("verdict decision, market ya da luck olmalı"))
    return v


def clean(type_: str, line: dict, kind: str = "virtual") -> dict:
    """The validated body of a line (without the common fields). Raises EntryError with the reason."""
    if type_ not in FIELDS:
        raise EntryError(_tr("bilinmeyen type: {0}", type_))
    optional = OPTIONAL_REAL if kind == "real" else OPTIONAL_SELL if type_ == "sell" else set()
    out, missing = {}, []
    for f in FIELDS[type_]:
        if line.get(f) is None:
            if type_ not in ("buy", "sell") or f not in optional:
                missing.append(f)
            continue
        out[f] = _field(f, line[f])
    if missing:
        raise EntryError(_tr("eksik alan: {0}", ", ".join(missing)))
    if type_ == "benchmark" and out["symbol"] != BENCH:
        raise EntryError(_tr("kıyas sembolü {0} olmalı", BENCH))
    if type_ == "correction":
        changes = {k: v for k, v in line.items() if k not in ("id", "ts", "type", "portfolio", "ref", "note")}
        if not changes:
            raise EntryError(_tr("düzeltilecek alan yok"))
        out["changes"] = changes          # checked against the referenced line in _accept
    return out


def _effective(entries: list[dict]) -> list[dict]:
    """The entries with corrections applied; each keeps what was changed under `corrections`."""
    out = [e | {"body": dict(e["body"]), "corrections": []} for e in entries if e["type"] != "correction"]
    by_id = {e["ext_id"]: e for e in out}
    for c in entries:
        t = by_id.get(c["body"]["ref"]) if c["type"] == "correction" else None
        if t:
            changes = c["body"]["changes"]
            t["corrections"].append({"id": c["ext_id"], "ts": c["ts"], "note": c["body"]["note"],
                                     "changes": [{"field": k, "old": t["body"].get(k), "new": v} for k, v in changes.items()]})
            t["body"].update(changes)
    return out


def _events(p: dict, eff: list[dict]) -> list[dict]:
    """Entries as replay-engine events, in time order (deposits first within the same second)."""
    ev = []
    for e in eff:
        b = e["body"]
        base = {"id": e["id"], "ts": e["ts"], "_day": portfolio.ny_day(e["ts"]), "sub_id": p["id"]}
        if e["type"] == "deposit":
            ev.append(base | {"_type": "cash", "kind": "deposit", "amount": b["amount"], "currency": b["currency"]})
        elif e["type"] in ("buy", "sell"):
            ev.append(base | {"_type": "trade", "side": e["type"].upper(), "symbol": b["symbol"], "qty": b["qty"], "price": b["price"],
                              "fees": b["fee"], "currency": b["currency"], "multiplier": 1.0,
                              "asset": "crypto" if b["symbol"].endswith(("-USD", "-EUR")) else "stock"})
    ev.sort(key=lambda e: (e["ts"], e["_type"] == "trade", e["id"]))
    return ev


def _check(p: dict, entries: list[dict]) -> None:
    """Replay the whole journal: a portfolio never spends money or sells shares it does not have."""
    events = _events(p, _effective(entries))
    curs = {e["currency"] for e in events} | {p["currency"]}
    closes = prices.series_many({s for s in map(prices.fx_symbol, curs) if s})
    cash, held, splits = 0.0, {}, {}
    for e in events:
        fx = portfolio.fx_rate(closes, e["currency"], p["currency"], e["_day"])
        if fx is None:
            raise EntryError(_tr("{0} → {1} kuru yok ({2}); önce fiyatları yenile", e["currency"], p["currency"], e["_day"]))
        if e["_type"] == "cash":
            cash += e["amount"] * fx
            continue
        sym, gross = e["symbol"], e["qty"] * e["price"]
        q = e["qty"] * (prices.split_factor_after(sym, e["_day"], splits) if e["asset"] == "stock" else 1.0)
        if e["side"] == "BUY":
            need = (gross + e["fees"]) * fx
            if need > cash + CASH_TOL + (need * FX_TOL if fx != 1 else 0):
                raise EntryError(_tr("nakit yetersiz: {0} alımı {1:.2f} {3} istiyor, eldeki {2:.2f} {3}", sym, need, cash, p["currency"]))
            cash = max(cash - need, 0.0)
            held[sym] = held.get(sym, 0.0) + q
        else:
            have = held.get(sym, 0.0)
            if q > have + QTY_TOL:
                raise EntryError(_tr("eldekinden fazla satış: {0} {1:g} adet, eldeki {2:g}", sym, q, have))
            cash += (gross - e["fees"]) * fx
            held[sym] = max(have - q, 0.0)
            if cash < -CASH_TOL:
                raise EntryError(_tr("ücret satış gelirini ve nakdi aşıyor: {0}", sym))


def _accept(c, line: dict, source: str) -> tuple[str, dict]:
    """Validate one line and store it. Returns ('added' | 'duplicate', portfolio)."""
    if not isinstance(line, dict):
        raise EntryError(_tr("satır bir JSON nesnesi olmalı"))
    missing = [k for k in ("id", "ts", "type", "portfolio") if line.get(k) in (None, "")]
    if missing:
        raise EntryError(_tr("eksik alan: {0}", ", ".join(missing)))
    ext_id = line["id"]
    if isinstance(ext_id, bool) or not isinstance(ext_id, (str, int)) or not str(ext_id).strip() or len(str(ext_id)) > 120:
        raise EntryError(_tr("id en çok 120 karakterlik bir metin olmalı"))
    ext_id = str(ext_id).strip()
    r = c.execute("SELECT * FROM portfolios WHERE code = ?", (str(line["portfolio"]).strip().upper(),)).fetchone()
    if not r:
        raise EntryError(_tr("portföy bulunamadı: {0}", str(line["portfolio"])))
    p = dict(r)
    if p["is_main"]:
        raise EntryError(_tr("ana portföyün defteri ayrıdır: `borsa-radar trade add` ya da `borsa-radar import` kullan"))
    type_ = str(line["type"]).strip().lower()
    ts, body = _ts(line["ts"]), clean(type_, line, p["kind"])
    entries = _entries(p["id"], c)
    by_id = {e["ext_id"]: e for e in entries}

    if type_ in ("postmortem", "correction"):
        ref = by_id.get(body["ref"])
        allowed = ("buy", "sell") if type_ == "postmortem" else ("deposit", "buy", "sell", "benchmark", "postmortem")
        if not ref:
            raise EntryError(_tr("ref bulunamadı: {0}", body["ref"]))
        if ref["type"] not in allowed:
            raise EntryError(_tr("{0} satırı {1} türündeki bir kayda bağlanamaz", type_, ref["type"]))
        if type_ == "correction":
            bad = [k for k in body["changes"] if k not in FIELDS[ref["type"]] or k == "ref"]
            if bad:
                raise EntryError(_tr("düzeltilemeyen alan: {0}", ", ".join(bad)))
            body["changes"] = {k: _field(k, v) for k, v in body["changes"].items()}
            if ref["type"] == "benchmark" and body["changes"].get("symbol", BENCH) != BENCH:
                raise EntryError(_tr("kıyas sembolü {0} olmalı", BENCH))

    old = by_id.get(ext_id)
    if old:
        if (old["ts"], old["type"], old["body"]) == (ts, type_, body):
            return "duplicate", p
        raise EntryError(_tr("bu id farklı içerikle kayıtlı; değiştirmek için correction satırı ekle"))
    if p["archived"]:
        raise EntryError(_tr("{0} arşivde; önce arşivden çıkar", p["code"]))
    if type_ in ("deposit", "buy", "sell", "correction"):
        _check(p, entries + [{"id": math.inf, "ext_id": ext_id, "ts": ts, "type": type_, "body": body}])
    _insert(c, p["id"], ext_id, ts, type_, body, source)
    return "added", p


def _ensure_fx(lines: list) -> None:
    """Fetch the currency rates the lines need when none are stored yet."""
    curs, days = {p["currency"] for p in list_()}, []
    for x in lines:
        if isinstance(x, dict):
            curs |= {x["currency"].strip().upper()} if isinstance(x.get("currency"), str) and CURRENCY.fullmatch(x["currency"].strip().upper()) else set()
            try:
                days.append(portfolio.ny_day(_ts(x.get("ts"))))
            except EntryError:
                pass
    need = [s for s in map(prices.fx_symbol, curs) if s and (not (have := prices.series(s)) or (days and have.at(min(days)) is None))]
    if need and days:
        prices.refresh(need, start=date.fromisoformat(min(days)) - timedelta(days=10))


def import_lines(text: str, *, dry_run: bool = False, source: str = "jsonl") -> dict:
    """Import a JSONL journal. Good lines are stored, bad ones are listed with the reason; known ids are skipped."""
    res: dict = {"lines": 0, "added": 0, "duplicates": 0, "rejected": [], "portfolios": [], "dry_run": dry_run}
    parsed: list[tuple[int, object]] = []
    for n, raw in enumerate(text.lstrip("﻿").split("\n"), start=1):
        if not raw.strip():
            continue
        res["lines"] += 1
        try:
            parsed.append((n, json.loads(raw)))
        except (ValueError, RecursionError):
            res["rejected"].append({"line": n, "id": None, "reason": _tr("geçerli JSON değil")})
    _ensure_fx([x for _, x in parsed])
    c = db.connect()
    try:
        c.execute("BEGIN IMMEDIATE")
        for n, x in parsed:
            try:
                status, p = _accept(c, x, source)
            except EntryError as exc:
                res["rejected"].append({"line": n, "id": x.get("id") if isinstance(x, dict) else None, "reason": str(exc)})
                continue
            res["added" if status == "added" else "duplicates"] += 1
            if p["code"] not in res["portfolios"]:
                res["portfolios"].append(p["code"])
        c.execute("ROLLBACK" if dry_run else "COMMIT")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise
    finally:
        c.close()
    res["rejected"].sort(key=lambda r: r["line"])
    return res


def add_entry(code: str, type_: str, *, id: str | None = None, ts: str | None = None, **fields) -> str:
    """Add one line by hand (CLI). Returns its id."""
    eid = id or f"{type_}-{uuid.uuid4().hex[:10]}"
    line = {"id": eid, "ts": ts or utcnow_iso(), "type": type_, "portfolio": code} | {k: v for k, v in fields.items() if v is not None}
    _ensure_fx([line])
    with db.tx() as c:
        if _accept(c, line, "manual")[0] == "duplicate":
            raise EntryError(_tr("{0} zaten var", eid))
    return eid


# ── prices ────────────────────────────────────────────────

def refresh_prices(skip=()) -> dict[str, int]:
    """Daily bars for the symbols of the separate portfolios (called by portfolio.refresh_prices). Bars only: these
    symbols are not added to the watchlist, so they bring no news, no alerts and no scorecards."""
    syms, first = set(), None
    for p in list_():
        if p["is_main"]:
            continue
        for e in _effective(_entries(p["id"])):
            day = portfolio.ny_day(e["ts"])
            first = min(first or day, day)
            if e["type"] in ("buy", "sell"):
                syms.add(e["body"]["symbol"])
            syms |= {BENCH} | {s for s in map(prices.fx_symbol, (e["body"].get("currency"), p["currency"])) if s}
    syms -= set(skip)
    if not syms:
        return {}
    # never store a short history: the stock pages assume the default window once a symbol has any bars
    start = min(date.fromisoformat(first) - timedelta(days=10), date.today() - timedelta(days=prices.DEFAULT_HISTORY_DAYS))
    return prices.refresh(syms, start=start)


# ── read models ───────────────────────────────────────────

def _benchmark(p: dict, eff: list[dict], led: portfolio.Ledger) -> dict | None:
    """The same deposits in SPY: the journal's own benchmark lines, or (when it has none) each deposit bought at the
    close of its day. No dividends on either side."""
    if not led.days:
        return None
    start = (date.fromisoformat(led.days[0]) - timedelta(days=10)).isoformat()
    closes = prices.series_many({BENCH} | {prices.fx_symbol(p["currency"]) or BENCH}, start)
    spy = closes[BENCH]
    lines = sorted((portfolio.ny_day(e["ts"]), e["id"], e["body"]) for e in eff if e["type"] == "benchmark")
    traded, splits = set(spy.days), {}
    cash = shares = prev = deposits = 0.0
    idx, i, rows = 1.0, 0, []
    for t in led.total:
        day, flow = t["day"], t["flow"]
        fx, px = portfolio.fx_rate(closes, "USD", p["currency"], day), spy.at(day)
        if fx is None or px is None:
            return None
        cash += flow
        deposits += flow
        while i < len(lines) and lines[i][0] <= day:
            d, _, b = lines[i]
            shares += b["qty"] * prices.split_factor_after(BENCH, d, splits)
            cash -= (b["qty"] * b["price"] + b["fee"]) * fx
            i += 1
        if not lines and day in traded and cash > 0:
            shares += cash / (px * fx)
            cash = 0.0
        value = cash + shares * px * fx
        base = prev + flow
        idx *= value / base if base > 0.01 else 1.0
        rows.append({"day": day, "value": value, "idx": idx})
        prev = value
    return {"symbol": BENCH, "mode": "journal" if lines else "auto", "value": prev, "pnl": prev - deposits, "pct": (idx - 1) * 100,
            "uninvested": cash, "price_sources": sorted({b["price_source"] for _, _, b in lines}), "rows": rows}


def report(code: str) -> dict:
    """Everything about one separate portfolio: value, cash, positions, return vs SPY, and the full journal."""
    p = get(code)
    if p["is_main"]:
        raise EntryError(_tr("ana portföy için: borsa-radar portfolio"))
    eff = _effective(_entries(p["id"]))
    led = portfolio._build(_events(p, eff), {p["id"]: p}, p["currency"])
    perf, bench = portfolio.total_perf(led), _benchmark(p, eff, led)
    per = perf["periods"]
    value, deposits = perf.get("value", 0.0), perf.get("deposits", 0.0)
    pct = per["all"]["pct"] if per else None
    posts: dict[str, list] = {}
    for e in eff:
        if e["type"] == "postmortem":
            posts.setdefault(e["body"]["ref"], []).append({"id": e["ext_id"], "ts": e["ts"], "corrections": e["corrections"]} | e["body"])
    trades, other = [], []
    for e in sorted(eff, key=lambda e: (e["ts"], e["id"]), reverse=True):
        row = {"id": e["ext_id"], "ts": e["ts"], "type": e["type"], "corrections": e["corrections"]} | e["body"]
        if e["type"] in ("buy", "sell"):
            st = led.trade_state.get(e["id"], {})
            trades.append(row | {"amount": row["qty"] * row["price"], "realized": st.get("realized"), "realized_pct": st.get("realized_pct"),
                                 "qty_after": st.get("qty_after"), "postmortems": posts.get(e["ext_id"], [])})
        elif e["type"] != "postmortem":
            other.append(row)
    rows = bench.pop("rows") if bench else []
    if bench:
        bench |= {"diff": value - bench["value"], "diff_pct": pct - bench["pct"]}
    pos = [{k: x[k] for k in ("symbol", "asset", "qty", "avg", "cost", "price", "price_day", "stale", "day_pct", "value", "unreal",
                              "unreal_pct", "weight", "realized", "first_day")} for x in portfolio.positions(led=led)]
    return {"code": p["code"], "name": p["name"], "kind": p["kind"], "virtual": p["kind"] == "virtual", "currency": p["currency"],
            "archived": bool(p["archived"]), "as_of": perf["as_of"], "price_source": "Yahoo", "value": value,
            "cash": perf.get("cash", 0.0), "deposits": deposits, "pnl": value - deposits, "pct": pct,
            "day": {k: per["day"][k] for k in ("pct", "pnl", "from")} if len(led.days) > 1 else None,
            "drawdown_pct": (perf.get("ath") or {}).get("dd_pct"), "realized": sum(t["realized"] or 0 for t in trades),
            "closed": [{k: t[k] for k in ("symbol", "open", "close", "realized", "pct")} for t in led.closed],
            "positions": pos, "benchmark": bench, "trades": trades, "other": other, "warnings": led.warnings,
            "chart": {"portfolio": [{"time": r["day"], "value": round((r["idx"] - 1) * 100, 4)} for r in led.total],
                      "bench": [{"time": r["day"], "value": round((r["idx"] - 1) * 100, 4)} for r in rows]}}


def _round(v, d: int = 2):
    return round(v, d) if isinstance(v, float) else v


def context_block(max_trades: int = 15) -> list[dict]:
    """Compact view of the active virtual portfolios for `borsa-radar context --json`."""
    out = []
    for p in list_():
        if p["kind"] != "virtual":
            continue
        r = report(p["code"])
        b = r["benchmark"]
        keep = ("id", "ts", "type", "symbol", "qty", "price", "fee", "currency", "price_source", "reason", "sources", "horizon", "invalidation",
                "confidence", "realized", "realized_pct")
        out.append({"code": r["code"], "name": r["name"], "virtual": True, "note": "sanal, gerçek para değil; ana portföyün hiçbir sayısına girmez",
                    "currency": r["currency"], "as_of": r["as_of"], "source": "sanal defter, Yahoo kapanış",
                    **{k: _round(r[k]) for k in ("value", "cash", "deposits", "pnl", "pct", "drawdown_pct")},
                    "benchmark": {k: _round(b[k]) for k in ("symbol", "mode", "value", "pct", "diff", "diff_pct")} if b else None,
                    "positions": [{k: _round(x[k], 4 if k == "qty" else 2) for k in ("symbol", "qty", "avg", "price", "price_day", "value", "weight",
                                                                                     "unreal", "unreal_pct", "first_day")} for x in r["positions"]],
                    "trades": [{k: _round(t[k], 6 if k == "qty" else 2) for k in keep if t.get(k) is not None}
                               | {"postmortems": [{k: m[k] for k in ("verdict", "note", "ts")} for m in t["postmortems"]]}
                               for t in r["trades"][:max_trades]],
                    "trades_total": len(r["trades"]), "warnings": [render(w) for w in r["warnings"]]})
    return out
