"""Deep report page: /h/{SYM}/derin (reads the stored report; the button writes a new one in the background)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import i18n
from ..i18n import tr_now

log = logging.getLogger(__name__)
router = APIRouter()
_running: set[str] = set()


@router.get("/h/{symbol}/derin", response_class=HTMLResponse)
def derin_page(request: Request, symbol: str, msg: str = ""):
    from .. import deep_report
    from .app import _sym, render
    sym = _sym(symbol)
    return render(request, "derin.html", sym=sym, r=deep_report.latest(sym), running=sym in _running, msg=msg)


@router.post("/h/{symbol}/derin/yeni")
def derin_new(symbol: str):
    from .. import deep_report
    from .app import _sym
    sym = _sym(symbol)
    if sym not in _running:
        _running.add(sym)

        def work():
            try:
                deep_report.build(sym)
            except Exception:  # noqa: BLE001
                log.exception("deep report %s failed", sym)
            finally:
                _running.discard(sym)
        threading.Thread(target=work, daemon=True).start()
    return RedirectResponse(f"/h/{sym}/derin?msg=" + quote(tr_now("Rapor yazılıyor (1-3 dakika); sayfa kendini yenileyecek.")), status_code=303)


def standalone(r: dict) -> str:
    """The same report as one self-contained HTML file (CLI --html)."""
    from .app import templates
    body = templates.env.get_template("derin_body.html").render(r=r)
    css = (Path(__file__).parent / "static" / "style.css").read_text(encoding="utf-8")
    return (f'<!doctype html><html lang="{i18n.get_lang()}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{r['symbol']}</title><style>{css}</style></head><body><main style=\"max-width:1100px;margin:auto;padding:16px\">{body}</main></body></html>")
