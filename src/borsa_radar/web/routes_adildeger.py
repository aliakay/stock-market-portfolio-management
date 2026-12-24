"""Fair value board page: /portfolio/adil-deger (stored cards; the button recomputes the week)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()
W, H, PAD = 560, 380, 28
SHOWN_WEEKS = 6


def plot(items: list[dict]) -> dict:
    """SVG coordinates of the verified values: distance to fair value on x (right = cheap), trend score on y."""
    pts = [x for x in items if x["verified"]]
    dx = max([20.0] + [abs(x["upside"]) for x in pts]) * 1.1

    def sx(v):
        return round(PAD + (v + dx) / (2 * dx) * (W - 2 * PAD), 1)

    def sy(v):
        return round(H - PAD - v / 100 * (H - 2 * PAD), 1)
    return {"w": W, "h": H, "pad": PAD, "cx": sx(0), "cy": sy(50), "dx": round(dx), "points": [
        {"symbol": x["symbol"], "x": sx(x["upside"]), "y": sy(x["trend"]), "held": x["held"], "quadrant": x["quadrant"], "left": x["upside"] > 0.7 * dx,
         "from": (sx(max(-dx, min(dx, x["prev"]["upside"]))), sy(x["prev"]["trend"])) if x["prev"] else None} for x in pts]}


@router.get("/portfolio/adil-deger", response_class=HTMLResponse)
def adil_deger_page(request: Request):
    from .. import fairvalue_board as fb
    from .app import render
    r = fb.compute()
    hist = fb.history({x["symbol"] for x in r["items"]})
    weeks = hist["weeks"][-SHOWN_WEEKS:]
    course = [(x, [next((h for h in hist["by_symbol"].get(x["symbol"], []) if h["week"] == w), None) for w in weeks]) for x in r["items"]]
    return render(request, "adil_deger.html", r=r, g=plot(r["items"]), weeks=weeks, course=course, average=[a for a in hist["average"] if a["week"] in weeks], names=fb.QUADRANTS)


@router.post("/portfolio/adil-deger/yeni")
def adil_deger_new():
    from .. import fairvalue_board
    fairvalue_board.run()
    return RedirectResponse("/portfolio/adil-deger", status_code=303)
