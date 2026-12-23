"""Separate portfolios (real or virtual): /portfolio/p/<code>. The main portfolio keeps /portfolio."""

from __future__ import annotations

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import i18n, portfolio, portfolios, prices
from ..i18n import _tr

router = APIRouter()
SIGNS = {"USD": "$", "EUR": "€", "GBP": "£"}


def _money(currency: str):
    """Formatter for amounts in the portfolio's currency (same shape as the main page: −$1,234.50)."""
    sign = SIGNS.get(currency)

    def fmt(v, plus: bool = False) -> str:
        if v is None:
            return "—"
        v = round(v, 2) or 0.0
        head = "−" if v < 0 else "+" if plus and v > 0 else ""
        return f"{head}{sign}{abs(v):,.2f}" if sign else f"{head}{abs(v):,.2f} {currency}"
    return fmt


def _links(sources) -> list[dict]:
    """Sources as {text, url}; only http(s) addresses become links."""
    out = []
    for s in sources or []:
        url, text = (s.get("url"), s.get("title")) if isinstance(s, dict) else (s, None)
        url = str(url or "")
        ok = url.lower().startswith(("https://", "http://"))
        out.append({"text": str(text or url), "url": url if ok else None})
    return out


@router.post("/portfolio/p/add")
def portfolio_add(code: str = Form(...), name: str = Form(...), kind: str = Form("virtual"), cash: str = Form("0"),
                  currency: str = Form("USD")):
    from .app import _back
    try:
        try:
            amount = float(cash.strip().replace(",", ".") or 0)
        except ValueError:
            raise portfolios.EntryError(_tr("başlangıç nakdi 0 ya da daha büyük olmalı")) from None
        p = portfolios.add(code, name, kind, currency, amount)
    except portfolio.LedgerError as exc:
        return _back("/portfolio", err=str(exc))
    return _back(f"/portfolio/p/{p['code']}", _tr("{0} eklendi.", p["code"]))


@router.get("/portfolio/p/{code}", response_class=HTMLResponse)
def separate_portfolio(request: Request, code: str, msg: str = "", err: str = ""):
    from .app import render
    try:
        if portfolios.get(code)["is_main"]:
            return RedirectResponse("/portfolio", status_code=303)
        r = portfolios.report(code)
    except portfolio.LedgerError as exc:
        raise HTTPException(404, i18n.render(str(exc))) from None
    for t in r["trades"]:
        t["links"] = _links(t.get("sources"))
    return render(request, "portfoy_ayri.html", r=r, m=_money(r["currency"]), pfs=portfolios.list_(), kinds=portfolios.KINDS,
                  confidence=portfolios.CONFIDENCE, verdicts=portfolios.VERDICTS, updated=prices.last_update(), msg=msg, err=err)


@router.post("/portfolio/p/{code}/refresh")
def separate_refresh(code: str):
    from .app import _back, _refresh_async
    try:
        p = portfolios.get(code)
    except portfolio.LedgerError as exc:
        raise HTTPException(404, i18n.render(str(exc))) from None
    _refresh_async()
    return _back(f"/portfolio/p/{p['code']}", _tr("Fiyatlar arka planda güncelleniyor; birkaç saniye sonra sayfayı yenile."))
