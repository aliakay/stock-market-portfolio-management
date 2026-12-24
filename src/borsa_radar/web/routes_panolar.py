"""Pages of themes and the AI chain, portfolio health, the decision journal, the news digest, the LEAP list and trades from a screenshot."""

from __future__ import annotations

import logging

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import i18n
from ..i18n import _tr

log = logging.getLogger(__name__)
router = APIRouter()


@router.get("/piyasa/temalar", response_class=HTMLResponse)
def themes_page(request: Request):
    from .. import ai_chain, market_report, themes
    from .app import render
    r = themes.latest()
    g = None
    if r:
        for i, t in enumerate(r["themes"], 1):
            t["no"] = i
        g = market_report.rrg_plot([{"symbol": str(t["no"]), "quad": t["quadrant"], "group": "", "tail": t["tail"][-1:]} for t in r["themes"] if t["tail"]])
    return render(request, "temalar.html", r=r, g=g, a=themes.latest(ai_chain.KIND), head=themes.headline(r) if r else None)


@router.get("/portfolio/saglik", response_class=HTMLResponse)
def health_page(request: Request):
    from .. import health
    from .app import render
    r, h = health.latest(), health.history()
    pts = " ".join(f"{round(i / max(1, len(h) - 1) * 600, 1)},{round(150 - x['score'] * 1.5, 1)}" for i, x in enumerate(h))
    return render(request, "saglik.html", r=r, hist=h, pts=pts, head=health.headline(r) if r else None)


@router.post("/portfolio/saglik/yeni")
def health_new():
    from .. import health
    health.run()
    return RedirectResponse("/portfolio/saglik", status_code=303)


@router.get("/tez/gunluk", response_class=HTMLResponse)
def journal_page(request: Request, msg: str = "", err: str = ""):
    from .. import decisions
    from .app import render
    return render(request, "gunluk.html", r=decisions.report(), actions=decisions.ACTIONS, msg=msg, err=err)


@router.post("/tez/gunluk/ekle")
def journal_add(symbol: str = Form(...), action: str = Form(...), reason: str = Form(""), day: str = Form(""), price: str = Form("")):
    from .. import decisions
    from .app import _back
    try:
        x = decisions.add(symbol, action, reason, day or None, float(price.replace(",", ".")) if price.strip() else None)
    except ValueError as exc:
        return _back("/tez/gunluk", err=str(exc))
    return _back("/tez/gunluk", _tr("{0} kararı kaydedildi.", x["symbol"]))


@router.post("/tez/gunluk/{rid}/sil")
def journal_delete(rid: int):
    from .. import decisions
    decisions.delete(rid)
    return RedirectResponse("/tez/gunluk", status_code=303)


@router.get("/akis/haber", response_class=HTMLResponse)
def news_page(request: Request):
    from .. import news_digest as nd
    from .app import render
    r = nd.compute()
    return render(request, "haber_ozet.html", r=r, cal=nd.calibration(), verdicts=nd.VERDICT_TR, head=nd.headline(r))


@router.get("/setups/leap", response_class=HTMLResponse)
def leap_page(request: Request):
    from .. import options
    from .app import render
    rows = options.leaps_stored()
    return render(request, "leap.html", rows=rows, notes=options.leap_notes(rows), limit=options.LEAP_ROWS)


# ── trades from a screenshot: upload → table to check → save ──

@router.post("/portfolio/trades/screenshot", response_class=HTMLResponse)
def shot_upload(request: Request, file: UploadFile = File(...), sub: str = Form(...)):
    from .. import llm, portfolio
    from ..importers import screenshot
    from .app import _back
    try:
        rows = screenshot.extract(file.file.read(screenshot.MAX_BYTES + 1))
    except portfolio.LedgerError as exc:
        return _back("/portfolio/trades", err=str(exc))
    except Exception as exc:  # noqa: BLE001 - model or its answer: nothing was saved
        log.warning("screenshot: %s", type(exc).__name__)
        text = _tr("Günlük model kotası dolu; yarın yeniden dene.") if isinstance(exc, llm.CapReached) else _tr("Görüntü okunamadı; hiçbir şey kaydedilmedi.")
        return _back("/portfolio/trades", err=text)
    return _preview(request, rows, sub) if rows else _back("/portfolio/trades", err=_tr("Görüntüde işlem bulunamadı."))


def _preview(request: Request, rows: list[dict], sub: str, err: str = ""):
    from .. import portfolio
    from .app import render
    return render(request, "screenshot.html", rows=rows, sub=sub, subs=portfolio.subportfolios(), err=err)


@router.post("/portfolio/trades/screenshot/save", response_class=HTMLResponse)
async def shot_save(request: Request):
    from .. import portfolio
    from ..importers import screenshot
    from .app import _back, _refresh_async
    form = await request.form()
    n = min(int(form.get("n") or 0), screenshot.MAX_ROWS)
    rows = [{k: form.get(f"{k}{i}") for k in ("side", "symbol", "qty", "price", "fees", "currency", "date")} for i in range(n) if form.get(f"use{i}")]
    sub = str(form.get("sub") or "")
    if not rows:
        return _back("/portfolio/trades", err=_tr("Seçili satır yok; hiçbir şey kaydedilmedi."))
    try:
        res = screenshot.save(rows, sub)
    except portfolio.LedgerError as exc:
        return _preview(request, [screenshot.clean(r) for r in rows], sub, i18n.render(str(exc)))
    _refresh_async()
    return _back("/portfolio/trades", _tr("{0} işlem kaydedildi, {1} tanesi zaten vardı.", res["saved"], res["skipped"]))
