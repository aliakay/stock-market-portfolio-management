"""The scorecard page: option reasons are stored as deferred text and must survive storing and showing."""

import json

import pytest

from borsa_radar import db, i18n, options, scorecard

OPT = dict(pc_oi=0.5, pc_vol=0.4891, gex=1.0, gamma_sign="pozitif", put_wall=90, call_wall=110, spot=100, unusual=[], atm_iv=0.9)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr("borsa_radar.config.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("borsa_radar.config.DATA_DIR", tmp_path)
    monkeypatch.setattr("borsa_radar.config.REPORTS_DIR", tmp_path / "r")
    monkeypatch.setattr("borsa_radar.config.BACKUP_DIR", tmp_path / "b")
    db.init()
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    return TestClient(app)


def _store(reasons):
    dim = {"key": "opsiyon", "name": "Opsiyon", "weight": 10, "score": 60, "tone": "warn", "label": "Nötr", "explain": "",
           "parts": [{"label": r, "value": "", "pts": None} for r in reasons]}
    scorecard.save({"symbol": "AAA", "as_of": "2026-01-02", "price": 100, "overall": 60, "tone": "warn", "label": "Nötr", "dims": [dim],
                    "fair": {"fair": None, "methods": []}, "sources": [], "options_stamp": None, "weights_ver": 1}, "özet", "şablon")


def _pages(client):
    out = {}
    for lang in ("tr", "en"):
        client.cookies.set("lang", lang)
        r = client.get("/h/AAA/karne")
        assert r.status_code == 200 and "\x02" not in r.text
        out[lang] = r.text
    return out


@pytest.mark.parametrize("vol, tr, en", [(0.4891, "0,49", "0.49"), (0.0512, "0,05", "0.05"), (2, "2,00", "2.00")])   # 2: a whole number
def test_page_shows_option_reasons_stored_by_a_job(client, vol, tr, en):
    with i18n.language(i18n.DEFER):
        _store(options.score(OPT | {"pc_vol": vol}, 0.3)[1])
    page = _pages(client)
    assert f"Put/Call hacim {tr}" in page["tr"] and "IV/HV 3,0 (korku primi)" in page["tr"]
    assert en in page["en"] and "3.0" in page["en"]


@pytest.mark.parametrize("vol, tr, en", [(0.4891, "0,49", "0.49"), (0.0512, "0,05", "0.05"), (1.0131, "1,01", "1.01")])
def test_page_reads_cards_stored_with_the_damaged_marker(client, vol, tr, en):
    """Cards saved before the fix have every '.' of the marker as ',': '{0:,2f}' with the arguments [0,4891]."""
    _store([i18n._OPEN + json.dumps(["t", "Put/Call hacim {0:.2f}", [vol], {}], separators=(",", ":")).replace(".", ",") + i18n._CLOSE])
    page = _pages(client)
    assert f"Put/Call hacim {tr}" in page["tr"]
    assert en in page["en"]
