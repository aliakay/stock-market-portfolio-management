"""Daily brief archive (/gunluk-rapor) and the YouTube archive question page (/akis/youtube)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import i18n
from ..i18n import tr_now

router = APIRouter()


def _load(day: str):
    from .. import daily_brief
    try:
        b = daily_brief.load(day or None)
    except ValueError:
        raise HTTPException(404, tr_now("geçersiz tarih")) from None
    if day and not b:
        raise HTTPException(404, tr_now("{0} için kayıtlı rapor yok", day))
    return b


@router.get("/gunluk-rapor", response_class=HTMLResponse)
def brief_page(request: Request, day: str = ""):
    from .. import daily_brief
    from .app import render
    return render(request, "gunluk_rapor.html", b=_load(day), days=daily_brief.days(), names=daily_brief.BLOCK_TR)


@router.post("/gunluk-rapor/yeni")
def brief_new():
    from .. import daily_brief
    daily_brief.run()
    return RedirectResponse("/gunluk-rapor", status_code=303)


@router.get("/gunluk-rapor/indir")
def brief_download(day: str = ""):
    b = _load(day)
    if not b:
        raise HTTPException(404, tr_now("Henüz günlük rapor yok."))
    return Response(standalone(b), media_type="text/html; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="gunluk-rapor-{b["day"]}.html"'})


def standalone(b: dict) -> str:
    """The same report as one self-contained HTML file."""
    from .. import daily_brief
    from .app import templates
    body = templates.env.get_template("gunluk_rapor_body.html").render(b=b, names=daily_brief.BLOCK_TR)
    css = (Path(__file__).parent / "static" / "style.css").read_text(encoding="utf-8")
    return (f'<!doctype html><html lang="{i18n.get_lang()}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{tr_now('Günlük rapor')} {b['day']}</title><style>{css}</style></head><body><main>{body}</main></body></html>")


@router.get("/akis/youtube", response_class=HTMLResponse)
def yt_page(request: Request):
    return _yt(request)


@router.post("/akis/youtube", response_class=HTMLResponse)
def yt_ask(request: Request, q: str = Form(...), channel: str = Form(""), mode: str = Form("gecmis")):
    from .. import yt_archive
    try:
        return _yt(request, q, channel, mode, yt_archive.ask(q[:300], channel or None, mode))
    except ValueError as exc:
        return _yt(request, q, channel, mode, err=str(exc))


def _yt(request: Request, q: str = "", channel: str = "", mode: str = "gecmis", r: dict | None = None, err: str = ""):
    from .. import db, yt_archive
    from .app import render
    return render(request, "yt_sor.html", q=q, channel=channel, mode=mode, r=r, err=err, modes=yt_archive.MODES,
                  channels=[c["name"] or c["handle"] for c in db.query("SELECT * FROM yt_channels WHERE active = 1 ORDER BY name")])
