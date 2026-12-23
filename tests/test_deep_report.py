"""Deep report: SEC parsers, valuation maths, the number audit, the model flow with a fake model, signals, page."""

import json
from datetime import date, timedelta

import pytest

from borsa_radar import cli, db, deep_report as dr, llm, signals
from borsa_radar.collectors import filings


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


# ── SEC parsers ───────────────────────────────────────────

def _e(start, end, val, filed="2026-01-01", form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form}


def test_quarters_come_from_year_to_date_differences():
    q = filings.flow_quarters([_e("2025-01-01", "2025-03-31", 10), _e("2025-01-01", "2025-06-30", 25), _e("2025-01-01", "2025-09-30", 45),
                               _e("2025-01-01", "2025-12-31", 70)])
    assert {k: v["val"] for k, v in q.items()} == {"2025-03-31": 10, "2025-06-30": 15, "2025-09-30": 20, "2025-12-31": 25}


def test_quarter_without_its_predecessor_is_left_out():
    assert filings.flow_quarters([_e("2025-01-01", "2025-09-30", 45)]) == {}


def test_shares_use_the_basic_count_and_later_splits():
    def fact(v):
        return {"units": {"shares": [_e("2025-01-01", "2025-03-31", v, "2025-05-01")]}}
    gaap = {"Revenues": {"units": {"USD": [_e("2025-01-01", "2025-03-31", 5)]}}, "WeightedAverageNumberOfSharesOutstandingBasic": fact(100),
            "WeightedAverageNumberOfDilutedSharesOutstanding": fact(180)}
    rows = filings.build_quarters(gaap)
    assert rows[0]["shares"] == 100
    assert filings.adjust_shares(rows, [("2024-01-01", 5.0), ("2025-06-10", 10.0)])[0]["shares"] == 1000


XBRL = """<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi" xmlns:us-gaap="http://fasb.org/us-gaap/2025">{c}
<us-gaap:Revenues contextRef="t">100</us-gaap:Revenues><us-gaap:Revenues contextRef="a">70</us-gaap:Revenues>
<us-gaap:Revenues contextRef="b">30</us-gaap:Revenues><us-gaap:Revenues contextRef="pa">35</us-gaap:Revenues>
<us-gaap:Revenues contextRef="x">12</us-gaap:Revenues></xbrl>"""


def _ctx(i, start, end, *dims):
    seg = "".join(f'<xbrldi:explicitMember dimension="us-gaap:{a}">co:{m}</xbrldi:explicitMember>' for a, m in dims)
    return (f'<context id="{i}"><entity><identifier>1</identifier><segment>{seg}</segment></entity>'
            f"<period><startDate>{start}</startDate><endDate>{end}</endDate></period></context>")


def test_segments_with_share_and_growth():
    ax, q, p = "StatementBusinessSegmentsAxis", ("2026-07-01", "2026-09-30"), ("2025-07-01", "2025-09-30")
    xml = XBRL.format(c=_ctx("t", *q) + _ctx("a", *q, (ax, "DataCenterMember"), ("ConsolidationItemsAxis", "OperatingSegmentsMember"))
                      + _ctx("b", *q, (ax, "GamingMember")) + _ctx("pa", *p, (ax, "DataCenterMember"))
                      + _ctx("x", *q, (ax, "GamingMember"), ("StatementGeographicalAxis", "US")))
    d = filings.parse_segments(xml.encode(), "2026-09-30")
    assert d["total"] == 100 and d["segment_overlap"] is False and d["region"] == []
    assert [(s["name"], s["revenue"], round(s["share_pct"])) for s in d["segment"]] == [("Data Center", 70, 70), ("Gaming", 30, 30)]
    assert round(d["segment"][0]["yoy_pct"]) == 100 and d["segment"][1]["yoy_pct"] is None


@pytest.mark.parametrize("text,last,want", [
    ("outlook for the fourth quarter of fiscal 2027 is as follows: Revenue is expected to be $65.0 billion, plus or minus 2%.", 57e9, ("quarter", 63.7e9, 66.3e9)),
    ("For the third quarter of 2026, we expect: Revenue between $250 million and $265 million.", 230e6, ("quarter", 250e6, 265e6)),
    ("second quarter outlook Revenue $18.70 billion ± $400 million", 13e9, ("quarter", 18.3e9, 19.1e9)),
    ("Reaffirms full-year 2026 guidance: revenue of $300 to $350 million", 82e6, ("year", 300e6, 350e6)),
    ("Revenue of $63.61 billion versus $54.2 billion for the prior quarter", 54e9, None),          # a result, not guidance
    ("we expect revenue between $250 million and $265 million", 230e6, None),                      # period not named
    ("Based on preliminary results for the third quarter, expects revenue of $82 to $83 million", 68e6, None),
    ("third quarter outlook: revenue between $5 billion and $6 billion", 82e6, None),              # does not fit the business
])
def test_guidance_parser_only_returns_what_is_certain(text, last, want):
    g = filings.parse_guidance(text, last)
    assert (g and (g["period"], round(g["low"]), round(g["high"]))) == (want and (want[0], round(want[1]), round(want[2])))


def test_guidance_track_compares_like_with_like(monkeypatch):
    rel = [{"form": "8-K", "items": "2.02", "filed": f, "accession": a, "doc": "x.htm", "cik": 1, "period": ""} for f, a in
           (("2026-08-05", "c"), ("2026-05-05", "b"), ("2026-02-05", "a"))]
    text = {"a": "first quarter outlook: revenue between $90 million and $100 million", "b": "second quarter outlook: core revenue between $90 million and $100 million",
            "c": "nothing here"}
    monkeypatch.setattr(filings, "submissions", lambda s: filings.sd.Fetched(rel, "x", "s"))
    monkeypatch.setattr(filings, "_press_release", lambda f: ("u", text[f["accession"]]))
    rows = [{"end": e, "revenue": v} for e, v in (("2026-06-30", 130e6), ("2026-03-31", 105e6), ("2025-12-31", 95e6))]
    g = {x["filed"]: x for x in filings.guidance("AAA", rows)}
    assert g["2026-02-05"]["result"] == "üstünde" and g["2026-02-05"]["actual"] == 105e6
    assert g["2026-05-05"]["result"] == "doğrulanamadı" and g["2026-05-05"]["actual"] is None      # company-defined revenue vs GAAP
    assert g["2026-08-05"]["result"] == "doğrulanamadı"


# ── numbers ───────────────────────────────────────────────

def _rows(n=12, rev=100.0, growth=1.05, ni=20.0):
    out, end = [], date(2026, 9, 30)
    for i in range(n):
        r = {f: None for f in dr._FIELDS} | {"end": end.isoformat(), "filed": (end + timedelta(days=30)).isoformat(), "revenue": rev / growth ** i,
                                             "net_income": ni / growth ** i, "gross_profit": rev / growth ** i / 2, "shares": 10.0, "fcf": 10.0, "cash": 50.0, "debt_long": 20.0}
        out.append(r)
        end -= timedelta(days=91)
    return out


def test_ttm_needs_four_consecutive_quarters():
    rows = _rows(5, growth=1)
    assert dr.ttm(rows, "revenue") == 400
    assert dr.ttm(rows[:3], "revenue") is None
    assert dr.ttm([rows[0], *rows[2:]], "revenue") is None                        # a gap
    rows[2]["revenue"] = None
    assert dr.ttm(rows, "revenue") is None


def test_reverse_dcf_finds_the_growth_it_was_built_with():
    cf, ev = 100.0, 0.0
    for t in range(1, 11):
        cf *= 1.12
        ev += cf / 1.1 ** t
    ev += cf * 1.03 / 0.07 / 1.1 ** 10
    assert dr.reverse_dcf(ev, 100.0)["implied_growth_pct"] == 12.0
    assert dr.reverse_dcf(ev, -5)["implied_growth_pct"] is None


def test_valuation_band_does_not_look_ahead():
    rows = _rows(12, growth=1.2)
    months = [((date(2026, 11, 30) - timedelta(days=30 * i)).isoformat(), 100.0) for i in range(24)][::-1]
    b = dr.valuation_band(rows, months, 1000.0)["ps"]
    assert b["now"] == round(1000 / dr.ttm(rows, "revenue"), 1) and b["n_months"] >= 12
    early = dr.valuation_band(rows, [(rows[0]["end"], 100.0)] * 12, 1000.0)["ps"]        # quarter over, not filed yet
    assert early["median"] == round(1000 / dr.ttm(rows, "revenue", 1), 1)


def test_scenarios_are_ordered_and_add_up():
    s = dr.scenarios(100.0, {"low": 4, "avg": 5, "high": 6}, {}, None, {"pe": {"p25": 15, "median": 22, "p75": 28}}, 80, 70)
    i = s["items"]
    assert i["bear"]["target"] < i["base"]["target"] < i["bull"]["target"]
    assert sum(x["probability_pct"] for x in i.values()) == 100 and i["bull"]["probability_pct"] > i["bear"]["probability_pct"]
    assert dr.scenarios(100.0, {"avg": -1}, {}, None, {}, 50, 50)["items"] is None


def test_weinstein_stages():
    up = [100 * 1.003 ** i for i in range(260)]
    assert dr.weinstein(up)["stage"] == 2
    assert dr.weinstein(up[::-1])["stage"] == 4
    assert dr.weinstein(up[:100])["stage"] is None


# ── number audit ──────────────────────────────────────────

def test_audit_rejects_numbers_that_are_not_in_the_packet():
    ok = dr.numbers_in({"a": 12.5, "b": "1,3 milyar", "d": "2026-11-18", "n": -7.4})
    assert dr.check("Büyüme %12,5 ve gelir 1.3 milyar; marj -7,4.", ok, 30)[0]
    t, why = dr.check("Büyüme %13 oldu.", ok, 30)
    assert t is None and "13" in why[0]
    assert dr.check("Bu hisseyi alın.", ok, 30)[0] is None
    assert dr.check("kelime " * 40, ok, 30)[1] == ["çok uzun"]
    assert dr._values("1.234,5") == {1234.5} and dr._values("1,234.5") == {1234.5} and dr._values("1.234") == {1.234, 1234.0}


def _packet():
    rows = _rows(20)
    tech = {"price": 100.0, "sma200": 98.0, "from_hi52": -50.0, "lo52": 60.0}
    q = dr.quality(rows, False)
    ins = {"sells_90d_pct_mcap": 0.0, "buys_usd": 0, "sells_usd": 0}
    sc = dr.scenarios(100.0, {"low": 4, "avg": 5, "high": 6}, {}, None, {}, 50, 50)
    return {"symbol": "AAA", "name": "Aaa Inc", "sector": "Tech", "industry": "Chips", "cik": 1,
            "snapshot": {"as_of": "2026-12-01", "price": 100.0, "chg_3m_pct": 1.0, "chg_1y_pct": None, "last_quarter": rows[0]["end"], "position": None},
            "dates_to_watch": [{"date": "2027-01-28", "what": "AAA bilanço", "kind": "earnings"}],
            "business": {"description": "x", "segments": None, "main_split": None, "status": dr.NA}, "why_now": {"events": []},
            "moat_peers": {"peers": [], "metrics": {}},
            "management": {"executives": [], "insider": ins, "guidance_track": {"releases": [], "status": dr.NA}},
            "canslim": dr.canslim(rows, tech, {}, None), "financials": dr.financials(rows, "SEC XBRL"), "quality": q,
            "valuation": {"band_10y": dr.valuation_band(rows, [], 1000.0), "reverse_dcf": dr.reverse_dcf(970.0, 40.0), "fair_value": {}, "estimates": {}},
            "scenarios": sc, "watch": {"weinstein": dr.weinstein([1.0]), "red_lines": dr.red_lines(tech, None), "board": dr.watch_board(tech, rows, q, {}, ins), "thesis": None},
            "sources": ["SEC"], "missing": ["gelir segmentleri"]}


def _model(prompt):
    if "bağımsız kırmızı takım" in prompt:
        d = {"objections": [{"claim": "c", "objection": f"itiraz {'abcde'[i]}", "severity": 3} for i in range(5)]}
    elif "itirazlarına" in prompt:
        d = {"answers": [{"verdict": "kısmen", "answer": "cevap"}] * 4 + [{"verdict": "?", "answer": "oran 987,6"}]}
    else:
        d = {k: "Sayısız yorum." for k in dr.TEXTS} | {"quality": "Marj %4321 olur."} | {
            "scenarios": {k: {"story": "hikâye", "early_sign": "işaret"} for k in ("bull", "base", "bear")},
            "risks": [{"title": "Talep", "text": "Talep zayıflar.", "evidence": "veri"}], "pre_mortem": "Kötü bitti.", "questions": ["Neden?"]}
    return json.dumps(d), "fake:model"


@pytest.fixture
def built(monkeypatch):
    monkeypatch.setattr(dr, "packet", lambda s: _packet())
    monkeypatch.setattr(dr, "held", lambda: ["AAA"])
    return dr.build("aaa", completer=_model)


def test_full_flow_with_red_team_and_audit(built):
    r = dr.latest("AAA")
    assert r["audit"]["calls"] == 3 and r["strip"]["red_team_count"] == 5 and r["strip"]["biggest_risk"] == "Talep"
    assert r["quality"]["comment"] is None and {x["field"] for x in r["audit"]["rejected"]} == {"quality", "red_team[4].answer"}
    assert r["red_team"][0]["verdict"] == "kısmen" and r["red_team"][4]["verdict"] is None
    assert r["scenarios"]["items"]["bull"]["early_sign"] == "işaret"
    assert "gelir segmentleri" in r["missing"]


def test_report_without_a_model_keeps_every_number(monkeypatch):
    monkeypatch.setattr(dr, "packet", lambda s: _packet())
    monkeypatch.setattr(dr, "held", lambda: ["AAA"])

    def down(_):
        raise llm.LLMError("yok")
    r = dr.build("AAA", completer=down)
    assert r["audit"]["status"] == "model_unavailable" and "model yorumu" in r["missing"]
    assert r["valuation"]["reverse_dcf"]["implied_growth_pct"] is not None and r["strip"]["biggest_risk"]


def test_signals_for_red_indicator_and_near_red_line(built):
    s = {x["key"]: x for x in signals.list_(kind=dr.KIND)}
    assert s["watch:drawdown"]["severity"] == 3 and s["watch:drawdown"]["threshold"] == -40
    assert s["redline:sma200"]["severity"] == 2 and s["redline:sma200"]["value"] == 2.0
    r = dr.latest("AAA")
    for w in r["watch"]["board"]:
        if w["key"] == "drawdown":
            w["status"], w["value"] = "green", -5
    r["watch"]["red_lines"][0]["distance_pct"] = -1.0
    dr.sync_signals([r])
    s = {x["key"]: x for x in signals.list_(kind=dr.KIND)}
    assert "watch:drawdown" not in s and s["redline:sma200"]["severity"] == 3 and s["redline:sma200"]["state"] == "changed"


def test_context_block_and_cli(built, capsys):
    b = dr.context_block()
    assert b["signal"] == "red" and b["metrics"][0]["symbol"] == "AAA" and b["next_check"]
    assert cli.main(["report", "aaa", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["symbol"] == "AAA"
    assert cli.main(["report", "aaa", "--html"]) == 0
    html = capsys.readouterr().out
    assert html.startswith("<!doctype html>") and "CAN SLIM" in html and "\x02" not in html


def test_due_after_earnings(built):
    assert dr.due_after_earnings() == []
    db.execute("INSERT INTO fundamentals(symbol, period_end) VALUES ('AAA', '2026-12-31')")
    assert dr.due_after_earnings() == ["AAA"]


def test_page(built):
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    c = TestClient(app)
    t = c.get("/h/AAA/derin")
    assert t.status_code == 200 and "Kırmızı takım" in t.text and "Doğrulanamayanlar" in t.text
    assert "henüz derin rapor yok" in c.get("/h/BBB/derin").text
    c.cookies.set("lang", "en")
    en = c.get("/h/AAA/derin").text
    assert "Red team" in en and "\x02" not in en
