"""Protection page: /portfolio/koruma (stored nightly result; the button recomputes)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()


@router.get("/portfolio/koruma", response_class=HTMLResponse)
def koruma_page(request: Request):
    from .. import protect
    from .app import render
    r = protect.latest()
    return render(request, "koruma.html", r=r, head=protect.headline(r) if r else None)


@router.post("/portfolio/koruma/yeni")
def koruma_new():
    from .. import protect
    protect.run()
    return RedirectResponse("/portfolio/koruma", status_code=303)
