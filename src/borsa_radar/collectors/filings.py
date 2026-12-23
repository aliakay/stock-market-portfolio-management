"""What the deep report reads straight from SEC filings: long quarterly history, revenue segments, revenue guidance.

  quarters(sym)   companyfacts → up to 44 quarters; 10-Q cash flows are year-to-date, so quarters come from differences
  segments(sym)   the XBRL instance of the newest 10-Q/10-K → revenue by segment / product / region
  guidance(sym)   press releases (8-K item 2.02, exhibit 99.1) → revenue range the company gave, next to what it then reported

Parsers are pure functions over the downloaded text. Whatever they cannot read with certainty is left out and
the caller reports it as "doğrulanamadı"; nothing is estimated.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from xml.etree import ElementTree as ET

from .. import stockdata as sd
from ..util import strip_html
from .sec import _get, cik_for

log = logging.getLogger(__name__)
PARSER = 4      # part of the cache keys: raise it when a parser changes, so old parses are not reused
FORMS = {"10-Q", "10-K", "10-Q/A", "10-K/A", "20-F", "20-F/A", "40-F", "6-K", "S-1", "S-1/A", "424B4"}
FLOWS = {
    "revenue": ["RevenuesNetOfInterestExpense", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet"],
    "gross_profit": ["GrossProfit"],
    "op_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "ocf": ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PaymentsToAcquireOtherPropertyPlantAndEquipment"],
    "sbc": ["ShareBasedCompensation"],
    "rnd": ["ResearchAndDevelopmentExpense"],
}
# basic, not diluted: in a loss quarter the "diluted" count leaves out options and converts, so diluted counts jump
# between profit and loss quarters and would show a dilution that never happened
AVERAGES = {"shares": ["WeightedAverageNumberOfSharesOutstandingBasic", "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
                       "WeightedAverageNumberOfDilutedSharesOutstanding"]}
INSTANTS = {
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"],
    "short_inv": ["ShortTermInvestments", "MarketableSecuritiesCurrent", "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
                  "DebtSecuritiesCurrent"],
    "debt_long": ["LongTermDebtNoncurrent", "LongTermDebt", "ConvertibleNotesPayableNoncurrent", "ConvertibleLongTermNotesPayable"],
    "debt_short": ["LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings"],
    "equity": ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
}


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _entries(fact: dict | None, unit: str) -> list[dict]:
    return [e for e in ((fact or {}).get("units") or {}).get(unit, []) if e.get("form") in FORMS]


def flow_quarters(entries: list[dict]) -> dict[str, dict]:
    """end → {"val", "filed"} per fiscal quarter. A reported quarter wins; otherwise it is the difference of two
    year-to-date values with the same start (Q2 = H1 - Q1 … Q4 = year - nine months)."""
    span: dict[tuple[str, str], dict] = {}
    for e in entries:
        if "start" in e and (e["start"], e["end"]) not in span or "start" in e and e["filed"] > span[(e["start"], e["end"])]["filed"]:
            span[(e["start"], e["end"])] = e
    out = {}
    for (s, end), e in span.items():
        if 80 <= _days(s, end) <= 100:
            out[end] = {"val": e["val"], "filed": e["filed"]}
    for (s, end), e in span.items():
        if end in out or not 170 <= _days(s, end) <= 380:
            continue
        prev = next((x for (s2, e2), x in span.items() if s2 == s and 80 <= _days(e2, end) <= 100), None)
        if prev:
            out[end] = {"val": e["val"] - prev["val"], "filed": e["filed"]}
    return out


def adjust_shares(rows: list[dict], splits) -> list[dict]:
    """Share counts on today's share basis: every split after the filing that reported them is applied."""
    out = []
    for r in rows:
        f = 1.0
        for day, ratio in splits:
            if r.get("shares_filed") and day > r["shares_filed"]:
                f *= ratio
        out.append(r | {"shares": r["shares"] * f if r["shares"] is not None else None})
    return out


def build_quarters(gaap: dict, limit: int = 44) -> list[dict]:
    """Rows newest first; share counts as reported (see adjust_shares)."""
    def merged(names, unit, fn):
        out: dict = {}
        for n in names:
            for end, v in fn(_entries(gaap.get(n), unit)).items():
                out.setdefault(end, v)
        return out

    def averages(entries):
        out = {}
        for e in entries:
            if "start" in e and 80 <= _days(e["start"], e["end"]) <= 100 and (e["end"] not in out or e["filed"] > out[e["end"]]["filed"]):
                out[e["end"]] = {"val": e["val"], "filed": e["filed"]}
        for e in entries:      # the fourth quarter only has the yearly average
            if "start" in e and 350 <= _days(e["start"], e["end"]) <= 380 and e["end"] not in out:
                out[e["end"]] = {"val": e["val"], "filed": e["filed"]}
        return out

    def instants(entries):
        out = {}
        for e in entries:
            if "start" not in e and (e["end"] not in out or e["filed"] > out[e["end"]]["filed"]):
                out[e["end"]] = {"val": e["val"], "filed": e["filed"]}
        return out

    flows = {k: merged(v, "USD", flow_quarters) for k, v in FLOWS.items()}
    shares = merged(AVERAGES["shares"], "shares", averages)
    inst = {k: merged(v, "USD", instants) for k, v in INSTANTS.items()}
    ends = sorted({*flows["revenue"], *flows["net_income"]}, reverse=True)[:limit]
    rows = []
    for end in ends:
        r = {"end": end, "filed": min((s[end]["filed"] for s in flows.values() if end in s), default=None)}
        r |= {k: s[end]["val"] if end in s else None for k, s in flows.items()}
        r |= {k: s[end]["val"] if end in s else None for k, s in inst.items()}
        sh = shares.get(end)
        r["shares"], r["shares_filed"] = (sh["val"], sh["filed"]) if sh else (None, None)
        r["fcf"] = r["ocf"] - r["capex"] if r["ocf"] is not None and r["capex"] is not None else None
        rows.append(r)
    return rows


def quarters(sym: str, splits=(), ttl_hours: float = 20) -> sd.Fetched:
    def fn():
        cik = cik_for(sym)
        if not cik:
            return []
        facts = _get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json").json().get("facts") or {}
        return build_quarters(facts.get("us-gaap") or {})
    f = sd._cached(f"sec:quarters:v{PARSER}:{sym}", "SEC XBRL", timedelta(hours=ttl_hours), fn)     # cached unadjusted: a later split must still apply
    f.data = adjust_shares(f.data or [], splits)
    return f


def submissions(sym: str, ttl_hours: float = 6) -> sd.Fetched:
    """Recent filings: [{form, filed, accession, doc, items, period}], newest first."""
    def fn():
        cik = cik_for(sym)
        if not cik:
            return []
        r = _get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()["filings"]["recent"]
        keys = ("form", "filingDate", "accessionNumber", "primaryDocument", "items", "reportDate")
        return [dict(zip(("form", "filed", "accession", "doc", "items", "period"), row)) | {"cik": cik}
                for row in zip(*(r[k] for k in keys)) if row[0] in ("10-Q", "10-K", "20-F", "8-K", "6-K")][:200]
    return sd._cached(f"sec:submissions:{sym}", "SEC EDGAR", timedelta(hours=ttl_hours), fn)


def _base(f: dict) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{f['cik']}/{f['accession'].replace('-', '')}/"


# ── segments ──────────────────────────────────────────────

SEGMENT_AXES = [("segment", "StatementBusinessSegmentsAxis"), ("product", "ProductOrServiceAxis"), ("region", "StatementGeographicalAxis")]
_NEUTRAL = {"ConsolidationItemsAxis": {"OperatingSegmentsMember", "ReportableSegmentsMember"}}
_XI = "{http://www.xbrl.org/2003/instance}"
_XD = "{http://xbrl.org/2006/xbrldi}"
REVENUE_TAGS = FLOWS["revenue"]


def _member_name(m: str) -> str:
    m = re.sub(r"Member$", "", m)
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", m).strip()


def parse_segments(xml: bytes, period_end: str) -> dict:
    """{"period_end", "days", "total", "segment": [...], "product": [...], "region": [...]} for the period ending period_end."""
    root = ET.fromstring(xml)
    ctx = {}
    for c in root.iter(_XI + "context"):
        s, e = c.find(f".//{_XI}startDate"), c.find(f".//{_XI}endDate")
        if s is None or e is None or c.find(f".//{_XD}typedMember") is not None:
            continue
        ctx[c.get("id")] = (s.text.strip(), e.text.strip(), {(m.get("dimension") or "").split(":")[-1]: (m.text or "").strip().split(":")[-1]
                                                              for m in c.iter(_XD + "explicitMember")})
    vals: dict[tuple, dict[str, float]] = {}      # (axis, member) → "start|end" → value; axis None = company total
    for el in root:
        tag = el.tag.split("}")[-1]
        if tag not in REVENUE_TAGS or el.get("contextRef") not in ctx:
            continue
        s, e, dims = ctx[el.get("contextRef")]
        dims = {a: m for a, m in dims.items() if m not in _NEUTRAL.get(a, ())}
        if len(dims) > 1:
            continue
        try:
            v = float(el.text)
        except (TypeError, ValueError):
            continue
        k = next(iter(dims.items()), (None, None))
        vals.setdefault(k, {}).setdefault(f"{s}|{e}", v)

    def pick(d: dict[str, float], end: str, lo: int, hi: int, slack: int = 0):
        for key, v in d.items():
            s, e = key.split("|")
            if abs(_days(e, end)) <= slack and lo <= _days(s, e) <= hi:
                return v
        return None
    total_all = vals.get((None, None), {})
    lo, hi = (80, 100) if any(pick(d, period_end, 80, 100) is not None for d in vals.values()) else (350, 380)
    total = pick(total_all, period_end, lo, hi)
    prior = (date.fromisoformat(period_end) - timedelta(days=364)).isoformat()
    out = {"period_end": period_end, "days": "quarter" if lo == 80 else "year", "total": total}
    for name, axis in SEGMENT_AXES:
        rows = []
        for (a, m), d in vals.items():
            v = pick(d, period_end, lo, hi) if a == axis else None
            if v is None:
                continue
            p = pick(d, prior, lo, hi, slack=8)
            rows.append({"name": _member_name(m), "revenue": v, "share_pct": v / total * 100 if total else None,
                         "yoy_pct": (v / p - 1) * 100 if p and p > 0 else None})
        rows.sort(key=lambda r: -r["revenue"])
        out[name] = rows
        # parents and their children can both be tagged; then the shares add up to more than the whole
        out[name + "_overlap"] = bool(total and sum(r["revenue"] for r in rows) > total * 1.02)
    return out


def segments(sym: str, ttl_hours: float = 24 * 7) -> sd.Fetched:
    subs = submissions(sym).data or []
    f = next((x for x in subs if x["form"] in ("10-Q", "10-K", "20-F")), None)
    if not f:
        return sd.Fetched(None, None, "SEC XBRL", error="no 10-Q / 10-K")

    def fn():
        doc = re.sub(r"\.html?$", "_htm.xml", f["doc"])
        out = parse_segments(_get(_base(f) + doc).content, f["period"])
        return out | {"form": f["form"], "filed": f["filed"], "url": _base(f) + f["doc"]}
    return sd._cached(f"sec:segments:v{PARSER}:{f['accession']}", "SEC XBRL", timedelta(hours=ttl_hours), fn)


# ── guidance ──────────────────────────────────────────────

_MONEY = r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(billion|million|bn|mn|B|M)?\b"
_LEAD = r"(?:net\s+)?revenues?\b(?:\s*\(\d\))?[^$.;•]{0,70}?"
RX_PM = re.compile(_LEAD + _MONEY + r",?\s*(?:±|\+/-|\+/–|plus or minus)\s*(?:\$\s?(\d[\d,]*(?:\.\d+)?)\s*(billion|million|bn|mn|B|M)?|(\d+(?:\.\d+)?)\s?%)", re.I)
RX_RANGE = re.compile(_LEAD + _MONEY + r"\s*(?:-|–|—|to|and)\s*" + _MONEY, re.I)
RX_ABOUT = re.compile(_LEAD + r"(?:approximately|about|roughly)\s+" + _MONEY, re.I)
RX_KEY = re.compile(r"\b(outlook|guidance|expects?|expected|forecasts?|reaffirm\w*|range)\b", re.I)
RX_YEAR = re.compile(r"\b(full[- ]year|fiscal year|fiscal 20\d\d|(?:for|in) 20\d\d|20\d\d (?:guidance|outlook))\b", re.I)
RX_QUARTER = re.compile(r"\b((?:first|second|third|fourth|next|current)[- ]quarter|F?Q[1-4])\b", re.I)
RX_PAST = re.compile(r"\b(compared (?:to|with)|versus|vs\.?|increase[ds]? from|grew|up from|prior[- ]year|a year ago|backlog)\b", re.I)

RX_ADJ = re.compile(r"\b(core|adjusted|non-gaap|organic|pro forma)\s*$", re.I)            # right before "revenue"
RX_PRELIM = re.compile(r"\bpreliminary\b", re.I)                                          # a pre-announcement of the past quarter


def _money(num: str, unit: str | None, fallback: str | None = None) -> float | None:
    u = (unit or fallback or "").lower()
    mult = 1e9 if u in ("billion", "bn", "b") else 1e6 if u in ("million", "mn", "m") else None
    return float(num.replace(",", "")) * mult if mult else None


def parse_guidance(text: str, last_quarter_revenue: float | None) -> dict | None:
    """The first revenue range that is clearly guidance. Period 'quarter' / 'year' must be named near the number and fit
    the size of the business; otherwise nothing is returned."""
    hits = []
    for rx, how in ((RX_PM, "pm"), (RX_RANGE, "range"), (RX_ABOUT, "about")):
        for m in rx.finditer(text):
            before = text[max(0, m.start() - 260):m.start()]
            near = text[max(0, m.start() - 160):m.end()]
            if not RX_KEY.search(near if how != "about" else m.group(0) + text[max(0, m.start() - 70):m.start()]) or RX_PAST.search(m.group(0)):
                continue
            if RX_PRELIM.search(before):
                continue
            g = m.groups()
            if how == "pm":
                mid = _money(g[0], g[1])
                if mid is None:
                    continue
                d = mid * float(g[4]) / 100 if g[4] else _money(g[2], g[3], g[1])
                if d is None or d > mid:
                    continue
                lo, hi = mid - d, mid + d
            elif how == "range":
                lo, hi = _money(g[0], g[1], g[3]), _money(g[2], g[3], g[1])
            else:
                lo = hi = _money(g[0], g[1])
            if lo is None or hi is None or lo > hi or lo <= 0:
                continue
            zone = before + m.group(0)
            y, q = [x.end() for x in RX_YEAR.finditer(zone)], [x.end() for x in RX_QUARTER.finditer(zone)]
            after = text[m.end():m.end() + 60]
            period = None
            if y or q:
                period = "year" if (y[-1] if y else -1) > (q[-1] if q else -1) else "quarter"
            elif RX_YEAR.search(after):
                period = "year"
            mid = (lo + hi) / 2
            if last_quarter_revenue and last_quarter_revenue > 0:
                x = mid / last_quarter_revenue
                fits = {"quarter": 0.4 <= x <= 2.5, "year": 1.8 <= x <= 12}
                if period == "year" and not fits["year"] and fits["quarter"] and q:
                    period = "quarter"          # 'fourth quarter of fiscal 2027' names both
                if period is None or not fits[period]:
                    continue
            if period:
                hits.append({"period": period, "low": lo, "high": hi, "mid": mid, "point": how == "about",
                             "adjusted": bool(RX_ADJ.search(before)), "pos": m.start(),
                             "quote": " ".join(text[max(0, m.start() - 60):m.end() + 40].split())[:260]})
    if not hits:
        return None
    hits.sort(key=lambda h: (h["period"] != "quarter", h["adjusted"], h["point"], h["pos"]))
    h = hits[0]
    h.pop("pos")
    return h


def _press_release(f: dict) -> tuple[str, str] | None:
    """(url, plain text) of exhibit 99.1 of an 8-K."""
    html = _get(f"{_base(f)}{f['accession']}-index.html").text
    docs = re.findall(r'<a href="[^"]*?/([^"/]+\.html?)">[^<]*</a>.*?</td>\s*<td[^>]*>([^<]*)</td>', html, re.S)
    name = next((d for d, t in docs if t.strip().upper().startswith("EX-99.1")), None) or \
        next((d for d, t in docs if t.strip().upper().startswith("EX-99")), None)
    if not name:
        return None
    return _base(f) + name, strip_html(_get(_base(f) + name).text)


def guidance(sym: str, quarter_rows: list[dict], n: int = 5) -> list[dict]:
    """Newest first: what each earnings release guided for revenue and, once reported, the actual figure."""
    subs = submissions(sym).data or []
    rel = [f for f in subs if f["form"] == "8-K" and "2.02" in (f["items"] or "")][:n]
    asc = sorted((r for r in quarter_rows if r.get("revenue")), key=lambda r: r["end"])
    out = []
    for f in rel:
        done = [r for r in asc if r["end"] < f["filed"]]
        row = {"filed": f["filed"], "period": None, "low": None, "high": None, "actual": None, "result": "doğrulanamadı", "url": None, "quote": None}
        out.append(row)
        base = done[-1]["revenue"] if done and _days(done[-1]["end"], f["filed"]) <= 100 else None

        def fn(f=f, base=base):
            pr = _press_release(f)
            return {"url": pr[0], "g": parse_guidance(pr[1], base)} if pr else {"url": None, "g": None}
        d = sd._cached(f"sec:guidance:v{PARSER}:{f['accession']}", "SEC 8-K Ex-99.1", timedelta(days=30 if base else 0), fn).data or {}
        row["url"] = d.get("url")
        g = d.get("g")
        if not g:
            continue
        row |= {k: g[k] for k in ("period", "low", "high", "mid", "point", "adjusted", "quote")}
        if g["period"] == "quarter":
            nxt = next((r for r in asc if done and 80 <= _days(done[-1]["end"], r["end"]) <= 100), None)
            if nxt is None:
                row["result"] = "bekleniyor" if done and done[-1] is asc[-1] else "doğrulanamadı"
            elif g["adjusted"]:                # guided on a company-defined revenue; the filing reports GAAP revenue
                row["result"] = "doğrulanamadı"
                row["note"] = "non-GAAP"
            else:
                a = row["actual"] = nxt["revenue"]
                row["actual_period_end"] = nxt["end"]
                row["vs_mid_pct"] = (a / g["mid"] - 1) * 100
                row["result"] = "üstünde" if a > g["high"] else "altında" if a < g["low"] else "aralıkta"
        else:
            row["result"] = "yıllık hedef"
    return out
