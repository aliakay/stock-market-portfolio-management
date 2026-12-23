"""Research list ("Araştırma listesi"): symbols that are only looked at.

Separate from the watchlist (`tickers`) by construction: symbols, scorecards and events live in the `research_*`
tables, which only this module and `context.stock` read. Alerts, digests, signals, the watchlist page and every
portfolio number read other tables, so nothing here can reach them. No model is called; event importance is a rule.

A symbol may be on both lists (a holding, for example). Its normal tracking then goes on unchanged.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta

from . import config, db, hub, market, prices, scorecard
from .collectors import news, ratings, sec
from .i18n import N_, _tr, render, render_deep
from .util import fmt_local, iso, jaccard, normalize_url, parse_dt, sha, title_key, title_tokens, utcnow, utcnow_iso

log = logging.getLogger(__name__)

EVENT_DAYS = 7
KEEP_DAYS = 30
MIN_IMPORTANCE = 3
MAX_EVENTS = 20
# what the scorecard reads; the other hub inputs would only spend the free FMP quota
FMP_INPUTS = {"quote", "ptc", "pts", "ratios", "km", "scores", "grades", "inc_q", "ratios_a"}

# A headline counts when it names the company and matches a topic; opinion pieces, lists and law-firm adverts do not.
# (topic, importance, pattern): the first match wins. Earnings come from the 8-K, so "earnings" alone is not a topic.
TOPICS = [
    (N_("Birleşme / satın alma"), 4, r"\bto acquire\b|\bacquires?\b|\bacquisition\b|\bmerger\b|\btakeover\b|\bbuyout\b"),
    (N_("FDA / ilaç onayı"), 4, r"\bFDA\b|\bdrug approval\b|\bpriority review\b"),
    (N_("Rekabet soruşturması"), 4, r"\bantitrust\b|\bmonopoly\b"),
    (N_("Yönetim değişikliği"), 4, r"\bsteps? down\b|\bresigns?\b|\b(?:names?|appoints?|new) (?:\w+ )?(?:CEO|CFO)\b"),
    (N_("Beklenti değişikliği"), 4, r"\b(?:raises?|cuts?|lowers?|boosts?|slashes|withdraws?) (?:\S+ ){0,3}(?:guidance|forecast|outlook)\b"),
    (N_("Siber olay"), 4, r"\bdata breach\b|\bcyber ?attack\b|\bransomware\b"),
    (N_("Geri çağırma"), 4, r"\bproduct recall\b|\brecall of\b|\brecalls? [\d,]+"),
    (N_("İflas / temerrüt"), 5, r"\bbankruptcy\b|\bchapter 11\b|\bdefaults? on\b"),
    (N_("Dava / soruşturma"), 3, r"\blawsuit\b|\bsue[sd]?\b|\bsettle(?:s|ment)?\b|\bprobe\b|\binvestigation\b|\bfined?\b"),
    (N_("İşten çıkarma"), 3, r"\blayoffs?\b|\bjob cuts\b|\bcuts? [\d,]+ jobs\b"),
    (N_("Geri alım / temettü kararı"), 3, r"\b(?:announces?|authorizes?|expands?|raises?|hikes?|cuts?|suspends?|declares?)\b.*\b(?:buyback|repurchase|dividend)\b"),
    (N_("Sözleşme / ortaklık"), 3, r"\b(?:wins?|awarded|signs?|secures?)\b.*\b(?:contract|deal|agreement)\b|\bpartnership\b"),
    (N_("Kesinti"), 3, r"\boutage\b"),
]
_TOPICS = [(t, imp, re.compile(rx, re.I)) for t, imp, rx in TOPICS]
_NOISE = re.compile(r"\?\s*$|\bstocks? to (?:buy|watch|sell)\b|\bshould you\b|\bbetter buy\b|\bhere['’]s\b|\bprediction|\bif you\b|\bvs\.?\s|"
                    r"\bdividend stocks?\b|\bnext \d+ years\b|\bmust-own\b|\bCramer\b|\bI(?:['’]d| can| would)\b|\bbuffett\b|"
                    r"\bLLP\b|\blaw (?:firm|offices)\b|\bclass action\b|\binvestors (?:have|who)\b|\bshareholder alert\b|\bForm 4\b", re.I)
MANY_OUTLETS = 4


class ResearchError(ValueError):
    pass


# ── the list ──────────────────────────────────────────────

def normalize(symbol: str) -> str:
    """Yahoo / SEC spelling: BRK.B and BRK/B → BRK-B. Exchange suffixes (SAP.DE, BP.L) are left alone."""
    s = symbol.upper().strip().lstrip("$")
    m = re.fullmatch(r"([A-Z]{1,5})[./]([A-C])", s)
    return f"{m[1]}-{m[2]}" if m else s


def get(symbol: str) -> dict | None:
    r = db.query_one("SELECT * FROM research_symbols WHERE symbol = ?", (normalize(symbol),))
    return dict(r) if r else None


def list_() -> list[dict]:
    return [dict(r) for r in db.query("SELECT * FROM research_symbols ORDER BY symbol")]


def add(symbol: str) -> dict:
    sym = normalize(symbol)
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,11}", sym):
        raise ResearchError(_tr("geçersiz sembol"))
    have = get(sym)
    if have:
        return {"symbol": sym, "status": "exists", "name": have["name"]}
    info = market.lookup(sym)
    if not info:
        raise ResearchError(_tr("{0} Yahoo Finance'te bulunamadı", sym))
    cik = sec.cik_for(sym)
    db.execute("INSERT INTO research_symbols(symbol, name, short_name, cik, added_at) VALUES (?,?,?,?,?)",
               (sym, info["name"], info["short_name"], cik, utcnow_iso()))
    return {"symbol": sym, "status": "added", "name": info["name"], "cik": cik}


def remove(symbol: str) -> dict:
    """Takes the symbol off this list with its stored cards and events; the watchlist and the portfolio are not touched."""
    sym = normalize(symbol)
    if not get(sym):
        raise ResearchError(_tr("{0} listede yok", sym))
    db.execute("DELETE FROM research_symbols WHERE symbol = ?", (sym,))
    return {"symbol": sym, "status": "removed"}


# ── events of the last days (rules only) ──────────────────

def _is_subject(cik: int, accession: str) -> bool:
    """A 13D also sits in the list of the company that filed it about somebody else (Berkshire): is `cik` the subject?"""
    head = sec._get(sec._doc_url(cik, accession, f"{accession}.txt")).text.split("<DOCUMENT>", 1)[0]
    m = re.search(r"SUBJECT COMPANY:.*?CENTRAL INDEX KEY:\s*(\d+)", head, re.S)
    return not m or int(m[1]) == cik


def _filings(t: dict, since) -> list[dict]:
    if not t["cik"]:
        return []
    sym, out = t["symbol"], []
    rec = sec._get(f"https://data.sec.gov/submissions/CIK{t['cik']:010d}.json").json()["filings"]["recent"]
    known = {r["key"] for r in db.query("SELECT key FROM research_events WHERE symbol = ? AND type = 'filing'", (sym,))}
    for i, form in enumerate(rec["form"]):
        at = parse_dt(rec["acceptanceDateTime"][i]) or parse_dt(rec["filingDate"][i])
        key = rec["accessionNumber"][i]
        if form not in sec.FORMS or not at or at < since or key in known:
            continue
        doc, imp, direction = rec["primaryDocument"][i], sec.FORMS[form], None
        if form == "4":
            f4 = sec._form4(t["cik"], key, doc)
            if not f4:
                continue                         # grants, option exercises, tax withholding
            title, imp, direction = sec._form4_event(sym, f4)
        elif form.startswith("8-K"):
            items = [sec.ITEMS_8K.get(x.strip(), (x.strip(), 2)) for x in (rec["items"][i] or "").split(",") if x.strip()]
            imp = max([lvl for _, lvl in items if lvl > 1] or [imp])
            title = _tr("{0}: 8-K — {1}", sym, ", ".join(_tr(lbl) for lbl, lvl in items if lvl > 1) or _tr("Önemli olay bildirimi"))
        else:
            if "13D" in form and not _is_subject(t["cik"], key):
                continue
            title = f"{sym}: {_tr(sec.FORM_TR[form]) if form in sec.FORM_TR else form}"
        out.append({"key": key, "type": "filing", "source": "SEC", "title": title, "url": sec._doc_url(t["cik"], key, doc), "at": at,
                    "importance": imp, "direction": direction, "why": _tr("SEC formu {0}", form)})
    return out


def _ratings(t: dict, since) -> list[dict]:
    sym, out = t["symbol"], []
    limit = float(db.get_setting("rating_pt_change_pct") or 10)
    for r in ratings._rows_yahoo(sym):
        if r["when"] < since:
            continue
        imp, direction, chg = ratings.classify(r["action"], r["to"], r["pt_old"], r["pt_new"], limit)
        out.append({"key": sha("rating", r["firm"].lower(), r["when"].date().isoformat(), r["action"], str(r["pt_new"])), "type": "rating",
                    "source": r["firm"], "url": None, "at": r["when"], "importance": imp, "direction": direction, "why": _tr("Analist işlemi"),
                    "title": f"{sym}: " + ratings.describe(sym, r["firm"], r["action"], r["from"], r["to"], r["pt_old"], r["pt_new"], chg)})
    return out


def rate_headline(title: str, publishers: int) -> tuple[int, str]:
    """PURE: (importance, topic) of a headline that names the company; publishers = outlets carrying the same story."""
    if _NOISE.search(title):
        return 1, N_("Yorum / liste yazısı")
    for topic, imp, rx in _TOPICS:
        if rx.search(title):
            return imp, topic
    return (3, N_("Çok sayıda yayında")) if publishers >= MANY_OUTLETS else (2, N_("Olağan haber"))


def _news(t: dict, since) -> tuple[list[dict], list[str]]:
    sym, items, errors = t["symbol"], [], []
    for name, fn in (("Finnhub", lambda: news._items_finnhub(sym, EVENT_DAYS)), ("Yahoo RSS", lambda: news._items_yahoo_rss(sym)),
                     ("Yahoo", lambda: news._items_yahoo_api(sym)), ("Google News", lambda: news._items_google(t))):
        try:
            items += fn()
        except Exception as exc:  # noqa: BLE001 - one bad source must not stop the rest; the text may hold a URL with a key
            log.warning("research news %s %s failed: %s", name, sym, type(exc).__name__)
            errors.append(name)
    groups: list[dict] = []
    for it in items:
        title = (it.get("title") or "").strip()
        if not title or not it.get("published") or it["published"] < since or not news.mentions(t, title):
            continue
        toks = title_tokens(title)
        g = next((g for g in groups if jaccard(toks, g["toks"]) >= news.NEAR_DUP), None)
        if not g:
            g = {"toks": toks, "title": title, "url": it.get("url"), "at": it["published"], "source": it.get("publisher") or it["source"], "pubs": set()}
            groups.append(g)
        pub = (it.get("publisher") or "").lower()
        if pub and "yahoo" not in pub:            # Yahoo republishes; it is not a second outlet
            g["pubs"].add(pub)
        g["at"] = min(g["at"], it["published"])
    out = []
    for g in groups:
        imp, why = rate_headline(g["title"], len(g["pubs"]))
        out.append({"key": sha("news", title_key(g["title"]) or normalize_url(g["url"])), "type": "news", "source": g["source"], "title": g["title"],
                    "url": g["url"], "at": g["at"], "importance": imp, "direction": None, "why": why})
    return out, errors


def collect_events(t: dict) -> list[str]:
    """Store the symbol's filings, analyst actions and headlines of the last week; returns the sources that failed."""
    sym, since = t["symbol"], utcnow() - timedelta(days=EVENT_DAYS)
    found, errors = [], []
    for name, fn in (("SEC", _filings), (_tr("Yahoo analist"), _ratings)):
        try:
            found += fn(t, since)
        except Exception as exc:  # noqa: BLE001
            log.warning("research events %s %s failed: %s", name, sym, exc)
            errors.append(name)
    if not t["cik"]:
        errors.append(_tr("SEC (CIK yok)"))
    items, bad = _news(t, since)
    stored = [title_tokens(r["title"]) for r in db.query("SELECT title FROM research_events WHERE symbol = ? AND type = 'news'", (sym,))]
    found += [e for e in items if not any(jaccard(title_tokens(e["title"]), x) >= news.NEAR_DUP for x in stored)]
    with db.tx() as c:
        c.executemany("INSERT OR IGNORE INTO research_events(symbol, key, type, source, title, url, published_at, importance, direction, why) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?)",
                      [(sym, e["key"], e["type"], e["source"], e["title"], e["url"], iso(e["at"]), e["importance"], e["direction"], e["why"]) for e in found])
        c.execute("DELETE FROM research_events WHERE symbol = ? AND published_at < ?", (sym, iso(utcnow() - timedelta(days=KEEP_DAYS))))
    return errors + bad


def events(symbol: str, days: int = EVENT_DAYS, min_importance: int = MIN_IMPORTANCE, limit: int = MAX_EVENTS) -> list[dict]:
    """The important events, highest first. Headlines on one topic are one entry (the newest); `similar` counts the others."""
    rows = db.query("""SELECT * FROM research_events WHERE symbol = ? AND published_at >= ? AND importance >= ?
                       ORDER BY importance DESC, published_at DESC""", (normalize(symbol), iso(utcnow() - timedelta(days=days)), min_importance))
    out, topics = [], {}
    for r in rows:
        if r["type"] == "news" and r["why"] in topics:
            topics[r["why"]]["similar"] += 1
            continue
        e = {"at": fmt_local(r["published_at"]), "type": r["type"], "source": r["source"], "title": r["title"], "url": r["url"],
             "importance": r["importance"], "direction": r["direction"], "why": r["why"], "similar": 0}
        if r["type"] == "news":
            topics[r["why"]] = e
        out.append(e)
    return out[:limit]


# ── nightly run ───────────────────────────────────────────

def update(t: dict) -> str | None:
    """Scorecard (with fair value and trend) and events of one symbol; returns what is missing. Expects fresh prices."""
    sym = t["symbol"]
    missing = collect_events(t)
    x = hub.fetch(sym, fmp_only=FMP_INPUTS)
    card, tech = scorecard.compute(sym, x), x.get("tech")
    if card["overall"] is None or not card["price"] or not card["as_of"]:
        raise ResearchError(_tr("{0}: fiyat ya da karne verisi yok", sym))
    missing += [d["name"] for d in card["dims"] if d["score"] is None]
    card["summary"] = scorecard.template_summary(card)
    card["trend"] = {"label": tech["trend_label"], "score": tech["trend_score"]} | {k: tech[k] for k in ("chg_20d", "chg_63d", "rs63_vs_spy", "rsi14", "from_hi52")}
    db.execute("INSERT OR REPLACE INTO research_cards(symbol, as_of, created_at, body) VALUES (?,?,?,?)",
               (sym, card["as_of"], utcnow_iso(), json.dumps(card, ensure_ascii=False, default=str)))
    return _tr("eksik: ") + ", ".join(missing) if missing else None


def refresh(symbols: list[str] | None = None) -> dict:
    """Recompute the listed symbols (default: all). One failing symbol keeps its last card and does not stop the rest."""
    want = {normalize(s) for s in symbols} if symbols else None
    todo = [t for t in list_() if want is None or t["symbol"] in want]
    if want and len(todo) < len(want):
        raise ResearchError(_tr("{0} listede yok", ", ".join(sorted(want - {t["symbol"] for t in todo}))))
    done, failed = [], {}
    if todo:
        prices.refresh([t["symbol"] for t in todo] + [config.CALENDAR_SYMBOL])
    for t in todo:
        try:
            if not t["cik"]:
                t["cik"] = sec.cik_for(t["symbol"])
                db.execute("UPDATE research_symbols SET cik = ? WHERE symbol = ?", (t["cik"], t["symbol"]))
            note = update(t)
            db.execute("UPDATE research_symbols SET updated_at = ?, error = ? WHERE symbol = ?", (utcnow_iso(), note, t["symbol"]))
            done.append(t["symbol"])
        except Exception as exc:  # noqa: BLE001
            log.exception("research list %s failed", t["symbol"])
            failed[t["symbol"]] = str(exc)[:200]
            db.execute("UPDATE research_symbols SET error = ? WHERE symbol = ?", (_tr("son hesap başarısız: ") + str(exc)[:200], t["symbol"]))
    return {"done": done, "failed": failed}


def nightly_job() -> None:
    r = refresh()
    if r["failed"]:
        raise RuntimeError("research list: " + "; ".join(f"{s}: {render(e, 'tr')}" for s, e in r["failed"].items()))


# ── reads ─────────────────────────────────────────────────

def card(symbol: str) -> dict | None:
    """Last stored card, in the shape of `scorecard.latest`."""
    r = db.query_one("SELECT body FROM research_cards WHERE symbol = ? ORDER BY as_of DESC LIMIT 1", (normalize(symbol),))
    return json.loads(r["body"]) if r else None


def newer_card(symbol: str, own: dict | None) -> dict | None:
    """The radar's own card (holdings, watchlist) unless this list has a card of a later price day."""
    c = card(symbol)
    return c if c and (not own or c["as_of"] > (own["as_of"] or "")) else own


def block(symbol: str) -> dict | None:
    """The research part of `context --symbol`; None when the symbol is not on the list."""
    t = get(symbol)
    if not t:
        return None
    c = card(t["symbol"])
    fv = (c or {}).get("fair") or {}
    rnd = lambda v, d=1: round(v, d) if isinstance(v, float) else v  # noqa: E731
    return render_deep({
        "added_at": t["added_at"], "updated_at": t["updated_at"], "note": t["error"], "day": (c or {}).get("as_of"),
        "karne": {"overall": rnd(c["overall"], 0), "label": c["label"], "dims": {d["key"]: rnd(d["score"], 0) for d in c["dims"]}} if c else None,
        "fair_value": {"fair": rnd(fv.get("fair"), 2), "upside_pct": rnd(fv.get("upside")), "confidence": fv.get("confidence"),
                       "verified": fv.get("fair") is not None and scorecard.fair_warning(fv) is None, "warning": scorecard.fair_warning(fv),
                       "methods": [{"name": m["name"], "value": rnd(m["value"], 2), "how": m["how"]} for m in fv.get("methods") or []]} if c else None,
        "trend": {k: rnd(v) for k, v in c["trend"].items()} if c else None,
        "events_7d": events(t["symbol"]),
        "events_note": _tr("Önem puanı kural tabanlıdır (form türü, not değişikliği, başlık sözcükleri); model yorumu yoktur."),
    })
