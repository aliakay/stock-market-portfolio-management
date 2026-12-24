"""Portfolio health 0-100 and its history. `borsa-radar health --json`, page /portfolio/saglik.

100 minus the weighted risk of five parts, all from numbers other modules already store or compute:
  concentration 25%  largest position and top three (risk.py)
  theme 20%          largest sector (risk.py) or theme (themes.py), whichever is heavier
  beta 20%           distance from the band 0.8 - 1.3 against the S&P 500 (risk.py)
  damage 20%         weight of positions the exit plan labels "hasar" (exits.py)
  thesis 15%         weight of positions without a written thesis (thesis.py)
A part without data is left out, the weights are scaled up and the part is named in `missing`. It rates structure, not future returns.
"""

from __future__ import annotations

import json

from . import db, exits, karar, portfolio, signals, themes, thesis
from .i18n import N_, _tr
from .protect import combine, lin
from .util import tr_n, utcnow_iso

KIND = "health"
SOURCE = N_("radar risk, tema, çıkış planı ve tez defteri")
BETA_BAND = (0.8, 1.3)
DROP, LOOKBACK = 10, 5        # points below the best of the last five stored days
BANDS = ((75, N_("sağlam")), (50, N_("orta")), (0, N_("zayıf")))


def beta_risk(b: float | None) -> float | None:
    """0 inside the band; one full beta point outside it = 100."""
    return None if b is None else max(0.0, min(100.0, max(BETA_BAND[0] - b, b - BETA_BAND[1], 0) * 100))


def score(top1: float | None, top3: float | None, theme: float | None, beta: float | None, damaged: float | None, no_thesis: float | None) -> dict:
    conc = None if top1 is None or top3 is None else (lin(top1, 10, 40) + lin(top3, 30, 80)) / 2
    part = lambda name, v, s, w: {"name": name, "value": None if v is None else round(v, 2), "score": None if s is None else round(s, 1), "weight": w}  # noqa: E731
    parts = {"concentration": part(_tr("Yoğunlaşma (en büyük pozisyon %)"), top1, conc, 0.25), "theme": part(_tr("En büyük sektör ya da tema (%)"), theme, lin(theme, 20, 70), 0.2),
             "beta": part(_tr("Beta (bant 0,8-1,3)"), beta, beta_risk(beta), 0.2), "damage": part(_tr("Hasar etiketli pozisyon payı (%)"), damaged, lin(damaged, 0, 60), 0.2),
             "thesis": part(_tr("Tezi yazılmamış pozisyon payı (%)"), no_thesis, lin(no_thesis, 0, 100), 0.15)}
    risk, missing = combine(parts, 3)
    return {"score": None if risk is None else round(100 - risk), "parts": parts, "missing": missing}


def compute() -> dict | None:
    led = portfolio.build()
    pos = [p for p in portfolio.positions(led=led) if p["value"] > 1] if led.days else []
    if not pos:
        return None
    r = karar._risk_offline(led) or {}
    weight = {p["symbol"]: p["weight"] or 0 for p in pos}
    invested = sum(weight.values())
    # weights below are shares of the invested part: cash neither damages a position nor needs a thesis
    share = lambda syms: sum(weight.get(s, 0) for s in syms) / invested * 100 if invested else None  # noqa: E731
    labels = {s: x for s in weight if (x := exits.latest(s))}
    damaged = [s for s, x in labels.items() if x["label"] == "hasar"]
    groups = [(v, k) for k, v in r.get("sectors") or [] if k != "Bilinmiyor"]
    t = themes.latest()
    if t and t["portfolio"]["themes"]:
        groups.append((t["portfolio"]["themes"][0]["weight_pct"], t["portfolio"]["themes"][0]["name"]))
    heavy = max(groups, default=(None, None), key=lambda g: g[0])
    lonely = [s for s in thesis.overview()["missing"] if s in weight]
    s = score(r.get("top1"), r.get("top3"), heavy[0], r.get("beta"), share(damaged) if labels else None, share(lonely))
    missing = s["missing"] + ([_tr("çıkış planı olmayan pozisyonlar: {0}", ", ".join(sorted(set(weight) - set(labels))))] if labels and set(weight) - set(labels) else [])
    if r.get("beta_proxied"):
        missing.append(_tr("beta hesabına girmeyen pozisyonlar: {0}", ", ".join(r["beta_proxied"])))
    return {"as_of": led.days[-1], "created_at": utcnow_iso(), "source": _tr(SOURCE), "score": s["score"], "band": band(s["score"]), "parts": s["parts"], "largest_group": heavy[1], "damaged": sorted(damaged),
            "without_thesis": sorted(lonely), "missing": missing, "note": _tr("Yapıyı ölçer, getiriyi tahmin etmez; öneri değildir.")}


def band(v: float | None) -> str | None:
    return None if v is None else next(_tr(name) for lo, name in BANDS if v >= lo)


def history(limit: int = 180) -> list[dict]:
    """Oldest first."""
    return [dict(r) for r in db.query("SELECT day, score FROM health_history WHERE score IS NOT NULL ORDER BY day DESC LIMIT ?", (limit,))][::-1]


def reference(r: dict) -> dict | None:
    """The best of the last stored days whose score rests on the same parts: a part that dropped out is not a change of health."""
    same = lambda b: {k for k, p in b["parts"].items() if p["score"] is not None}  # noqa: E731
    rows = [json.loads(x["body"]) for x in db.query("SELECT body FROM health_history WHERE day < ? AND score IS NOT NULL ORDER BY day DESC LIMIT ?", (r["as_of"], LOOKBACK))]
    rows = [b for b in rows if same(b) == same(r)]
    return max(rows, key=lambda b: b["score"], default=None)


def found(r: dict) -> tuple[list[dict], set]:
    ref = reference(r) if r["score"] is not None else None
    if not ref:
        return [], set()
    drop = ref["score"] - r["score"]
    if drop < DROP:
        return [], {("", "drop")}
    worst = max((k for k in r["parts"] if r["parts"][k]["score"] is not None), key=lambda k: (r["parts"][k]["score"] - ref["parts"][k]["score"]) * r["parts"][k]["weight"])
    return [{"symbol": None, "key": "drop", "severity": 2, "value": r["score"], "threshold": -DROP, "crossed": f"health_drop>={DROP}", "payload": {"from": ref["score"], "since": ref["as_of"], "part": worst},
             "headline": _tr("Portföy sağlık skoru {0} puan düştü: {1} → {2} ({3} gününden beri; en çok {4}).", drop, ref["score"], r["score"], ref["as_of"], r["parts"][worst]["name"])}], {("", "drop")}


def run() -> dict | None:
    r = compute()
    if not r:
        signals.sync(KIND, [])
        return None
    f, checked = found(r)
    db.execute("INSERT INTO health_history(day, score, created_at, body) VALUES (?,?,?,?) ON CONFLICT(day) DO UPDATE SET score = excluded.score, created_at = excluded.created_at, body = excluded.body",
               (r["as_of"], r["score"], r["created_at"], json.dumps(r, ensure_ascii=False, default=str)))
    signals.sync(KIND, f, checked, as_of=r["as_of"])
    return r


def latest() -> dict | None:
    r = db.query_one("SELECT body FROM health_history ORDER BY day DESC LIMIT 1")
    return json.loads(r["body"]) if r else None


def headline(r: dict) -> str:
    if r["score"] is None:
        return _tr("Portföy sağlık skoru hesaplanamadı.")
    worst = max((p for p in r["parts"].values() if p["score"] is not None), key=lambda p: p["score"] * p["weight"])
    return _tr("Portföy sağlığı {0}/100 ({1}); puanı en çok düşüren: {2}, {3}.", r["score"], r["band"], worst["name"], tr_n(worst["value"], 1))


def context_block() -> dict:
    r, nxt = latest(), signals.next_run((1, 2, 3, 4, 5), 4, 25)
    if not r:
        return signals.empty_block(_tr(SOURCE), "health --json", nxt)
    return signals.block(kinds=KIND, as_of=r["as_of"], source=r["source"], severity=0, headline=headline(r),
                         metrics={"score": r["score"], "parts": {k: {f: p[f] for f in ("value", "score", "weight")} for k, p in r["parts"].items()}, "largest_group": r["largest_group"], "damaged": r["damaged"],
                                  "without_thesis": r["without_thesis"], "history": history(20)}, next_check=nxt, missing=r["missing"], note=r["note"])
