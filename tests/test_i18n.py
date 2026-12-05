"""Bilingual UI: the English catalog, deferred text, number formats, the language switch and English pages."""

import ast
import json
import string
from pathlib import Path

import pytest
from jinja2 import Environment, nodes

from borsa_radar import i18n

PKG = Path(i18n.__file__).parent


def _fields(s: str) -> list:
    return sorted((f, spec) for _, f, spec, _ in string.Formatter().parse(s) if f is not None)


def _source_keys() -> dict[str, str]:
    """Every text marked for translation: _tr(...) / N_(...) in Python, _(...) in templates."""
    keys: dict[str, str] = {}
    for p in sorted(PKG.rglob("*.py")):
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("_tr", "tr_now", "N_") and n.args
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)):
                keys.setdefault(n.args[0].value, p.name)
    env = Environment()
    for p in sorted((PKG / "web" / "templates").glob("*.html")):
        for n in env.parse(p.read_text(encoding="utf-8")).find_all(nodes.Call):
            if isinstance(n.node, nodes.Name) and n.node.name == "_" and n.args and isinstance(n.args[0], nodes.Const):
                keys.setdefault(n.args[0].value, p.name)
    return keys


def test_every_text_has_an_english_translation_with_the_same_placeholders():
    cat = json.loads((PKG / "locales" / "en.json").read_text(encoding="utf-8"))
    keys = _source_keys()
    assert len(keys) > 2000
    missing = [f"{f}: {k!r}" for k, f in keys.items() if k not in cat]
    assert not missing, "untranslated:\n" + "\n".join(missing[:20])
    bad = [f"{k!r} -> {cat[k]!r}" for k in keys if "{" in k and _fields(k) != _fields(cat[k])]
    assert not bad, "placeholder mismatch:\n" + "\n".join(bad[:20])


def test_translate_and_fill():
    assert i18n._tr("{0} gün önce", 3) == "3 gün önce"
    with i18n.language("en"):
        assert i18n._tr("{0} gün önce", 3) == "3 days ago"
        assert i18n._tr("bu metin katalogda yok") == "bu metin katalogda yok"   # unknown text falls back to Turkish
        assert i18n.label("Bilinmiyor") == "Unknown"
        assert i18n.label("AAPL") == "AAPL"


def test_deferred_text_renders_in_the_viewers_language():
    with i18n.language(i18n.DEFER):
        stored = i18n._tr("{0} gün önce", 3)
    assert "\x02" in stored
    assert i18n.render(stored, "tr") == "3 gün önce"
    assert i18n.render(stored, "en") == "3 days ago"
    with i18n.language("en"):
        assert i18n.show(stored) == "3 days ago"
    assert i18n.render("düz metin", "en") == "düz metin"


def test_number_and_day_formats():
    with i18n.language("tr"):
        assert i18n.fmt_num(1234.5) == "1.234,50"
        assert i18n.fmt_day("2026-11-04") == "4 Kas"
    with i18n.language("en"):
        assert i18n.fmt_num(1234.5) == "1,234.50"
        assert i18n.fmt_day("2026-11-04") == "4 Nov"


def test_english_rule_keywords():
    from borsa_radar import thesis
    assert thesis.parse_rule("target 250")[:2] == ("price_above", "250")
    assert thesis.parse_rule("hedef 250")[:2] == ("price_above", "250")
    assert thesis.parse_rule("scorecard 40")[0] == "karne_below"
    assert thesis.parse_rule("date 2027-03-31 no new product")[:2] == ("deadline", "2027-03-31")


@pytest.fixture
def client(tmp_path, monkeypatch):
    from borsa_radar import db
    monkeypatch.setattr("borsa_radar.config.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("borsa_radar.config.DATA_DIR", tmp_path)
    monkeypatch.setattr("borsa_radar.config.REPORTS_DIR", tmp_path / "r")
    monkeypatch.setattr("borsa_radar.config.BACKUP_DIR", tmp_path / "b")
    db.init()
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    return TestClient(app)


def test_language_switch_sets_a_cookie_and_goes_back(client):
    r = client.get("/lang/en?next=/tickers", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/tickers"
    assert "lang=en" in r.headers["set-cookie"]
    assert client.get("/lang/en?next=//evil.example", follow_redirects=False).headers["location"] == "/"
    assert client.get("/lang/xx", follow_redirects=False).cookies.get("lang") == "tr"


def test_pages_follow_the_cookie(client):
    tr = client.get("/tickers").text
    assert 'lang="tr"' in tr and "Hisselerim" in tr
    client.cookies.set("lang", "en")
    en = client.get("/tickers").text
    assert 'lang="en"' in en and "My stocks" in en and "Hisselerim" not in en
    assert "\x02" not in en


def test_request_code_builds_deferred_text_for_the_viewer():
    """In a web request the cookie only picks the viewer: text the request computes (and may store) stays deferred,
    so a Turkish viewer never sees a result an English viewer happened to trigger."""
    token, viewer = i18n.set_lang(i18n.DEFER), i18n.set_viewer("en")
    try:
        built = i18n._tr("{0} gün önce", 3)
        assert "\x02" in built
        assert i18n.show(built) == "3 days ago"
        assert i18n.render(built, "tr") == "3 gün önce"
        assert i18n.tr_now("{0} gün önce", 3) == "3 days ago"
    finally:
        i18n.reset_viewer(viewer)
        i18n.reset_lang(token)


def test_text_stored_as_finished_turkish_is_shown_in_english():
    """Feed items saved before deferred text existed are recognised by their catalog template."""
    old = "AMZN: Oppenheimer notunu korudu (Outperform) · hedef 285$ → 310$ (+8.8%)"
    assert i18n.label(old, "en") == "AMZN: Oppenheimer maintained (Outperform) · target $285 → $310 (+8.8%)"
    assert i18n.label("AAPL: açık pozisyon (short interest) -17.9% → 116.3M hisse, kapatma süresi 2.53 gün", "en") \
        == "AAPL: short interest -17.9% → 116.3M shares, days to cover 2.53"
    assert i18n.label(old, "tr") == old
    assert i18n.label("Apple beats estimates on services revenue", "en") == "Apple beats estimates on services revenue"
