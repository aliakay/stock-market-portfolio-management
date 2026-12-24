"""YouTube archive: index, Turkish search, quotes checked word for word, inference label, mentions."""

import json
from datetime import timedelta

import pytest

from borsa_radar import cli, db, youtube as yt, yt_archive as ya
from borsa_radar.util import iso, utcnow


@pytest.fixture(autouse=True)
def tmpdb(tmp_path, monkeypatch):
    for k, v in (("DB_PATH", "t.db"), ("DATA_DIR", ""), ("REPORTS_DIR", "r"), ("BACKUP_DIR", "b")):
        monkeypatch.setattr(f"borsa_radar.config.{k}", tmp_path / v)
    db.init()


@pytest.fixture(autouse=True)
def channels(tmpdb):
    yt.ensure_channels()


def _video(vid, ch=0, days=1, **kw):
    v = {"video_id": vid, "channel_id": yt.CHANNELS[ch][0], "title": f"Video {vid}", "url": f"https://www.youtube.com/watch?v={vid}", "published_at": iso(utcnow() - timedelta(days=days)),
         "first_seen": iso(utcnow()), "status": "done"} | kw
    db.execute(f"INSERT INTO yt_videos({','.join(v)}) VALUES ({','.join('?' * len(v))})", list(v.values()))
    return v


def _an(**kw):
    return json.dumps({"flow": [], "macro": [], "sectors": [], "stocks": [], "own_trades": []} | kw, ensure_ascii=False)


STOCK = {"symbol": "NVDA", "tone": "olumlu", "note": "Talep güçlü, 180 dolar direnç.", "target": "200", "levels": None}


def test_caption_pieces_carry_the_second_they_start_at():
    body = {"events": [{"tStartMs": i * 20_000, "segs": [{"utf8": f"cümle {i}"}, {"utf8": "\n"}]} for i in range(7)] + [{"tStartMs": 1}]}
    cap = yt.parse_json3(json.dumps(body))
    assert cap == " ".join(f"cümle {i}" for i in range(7)) and cap.segments[2] == (40, "cümle 2")
    _video("v1")
    ya.index_video("v1", cap.segments)
    rows = db.query("SELECT start_sec, text FROM yt_chunks WHERE level = 'transcript'")
    assert [r["start_sec"] for r in rows] == [0, 60, 120]
    ya.index_video("v1")                                                   # a later summary must not drop the timed pieces
    assert len(db.query("SELECT 1 FROM yt_chunks WHERE level = 'transcript'")) == 3
    assert ya.search("cümle")[0]["url"].endswith("&t=0s") or ya.search("cümle")[0]["start_sec"] in (0, 60, 120)
    assert db.query_one("SELECT COUNT(*) n FROM yt_fts")["n"] == db.query_one("SELECT COUNT(*) n FROM yt_chunks")["n"]


def test_search_folds_turkish_and_suffixes():
    _video("v1", summary="FAİZLERİN düşmesi bekleniyor")
    _video("v2", ch=1, summary="Altın yükselir")
    ya.ensure_index()
    assert [h["text"] for h in ya.search("faiz ne olur?")] == ["FAİZLERİN düşmesi bekleniyor"]
    assert ya.search("altında")[0]["channel"] == yt.CHANNELS[1][2]
    assert ya.search("faiz", channel=yt.CHANNELS[1][2]) == []
    with pytest.raises(ValueError):
        ya.search("faiz", channel="yok böyle")
    assert ya.search('" OR * NEAR(') == [] and ya.search("ne dedi") == []


def test_ticker_and_company_name_stand_for_each_other():
    db.execute("INSERT INTO tickers(symbol, short_name, added_at) VALUES ('NVDA', 'Nvidia', 't')")
    _video("v1", summary="NVDA çok pahalı")
    _video("v2", summary="Nvidia talebi güçlü")
    ya.ensure_index()
    assert len(ya.search("Nvidia")) == len(ya.search("NVDA")) == 2


def test_nothing_found_needs_no_model():
    _video("v1", summary="faiz")
    r = ya.ask("zeytinyağı", completer=lambda p: 1 / 0)
    assert r["covered"] is False and "değinilmemiş" in r["answer"] and r["model"] is None and any("altyazı yok" in m for m in r["missing"])


def test_quotes_must_be_in_the_source():
    _video("v1", summary="Fed eylülde faiz indirir, tahviller toparlanır.")
    reply = {"covered": True, "quotes": [{"ref": 1, "quote": "Fed eylülde faiz indirir"}, {"ref": 1, "quote": "Fed faizi 75 baz puan indirir"}, {"ref": 9, "quote": "Fed eylülde faiz indirir"}, "x"]}
    r = ya.ask("faiz", completer=lambda p: (json.dumps(reply), "m"))
    assert [q["quote"] for q in r["quotes"]] == ["Fed eylülde faiz indirir"] and any("3 alıntı" in m for m in r["missing"]) and r["inference"] is False
    r = ya.ask("faiz", completer=lambda p: ('{"covered": false, "quotes": []}', "m"))
    assert r["covered"] is False and "değinilmemiş" in r["answer"]


@pytest.mark.parametrize("answer,ok", [("Muhtemelen indirim bekler [1].", True), ("Muhtemelen indirim bekler.", False), ("Muhtemelen indirim bekler [4].", False), ("Muhtemelen 75 baz puan bekler [1].", False)])
def test_inference_is_labelled_and_audited(answer, ok):
    _video("v1", summary="Fed eylülde faiz indirir")
    r = ya.ask("faiz", mode="cikarim", completer=lambda p: (json.dumps({"covered": True, "answer": answer}), "m"))
    assert r["inference"] and (r["answer"].startswith("Çıkarım (konuşmacının sözü değil)") if ok else r["answer"] is None and any("reddedildi" in m for m in r["missing"]))


def test_model_failure_leaves_the_pieces():
    _video("v1", summary="faiz")
    r = ya.ask("faiz", completer=lambda p: 1 / 0)
    assert r["chunks"] and r["answer"] is None and any("alınamadı" in m for m in r["missing"])


def test_mentions_cover_90_days_and_whole_symbols():
    _video("v1", symbols="AMD NVDA", analysis=_an(stocks=[STOCK], own_trades=[{"symbol": "NVDA", "action": "aldı", "detail": "bugün"}]))
    _video("old", days=120, symbols="NVDA", analysis=_an(stocks=[STOCK]))
    _video("v2", symbols="NVDAX")
    r = ya.yt_mentions("nvda")
    assert r["videos"] == 1 and r["tones"]["olumlu"] == 1 and r["items"][0]["own_trades"] == [{"action": "aldı", "detail": "bugün"}] and r["missing"]
    assert ya.yt_mentions("MSFT") | {"as_of": 0, "source": 0} == {"symbol": "MSFT", "days": 90, "as_of": 0, "source": 0, "videos": 0, "tones": {"olumlu": 0, "nötr": 0, "olumsuz": 0}, "items": [], "missing": []}


def test_pipeline_indexes_new_videos(monkeypatch):
    _video("v1", status="pending")
    monkeypatch.setattr(yt, "gemini_enabled", lambda: False)
    cap = yt.Captions("bakır fiyatı artar")
    cap.segments = [(5, "bakır fiyatı artar")]
    monkeypatch.setattr(yt, "fetch_captions", lambda v: (cap, "tr"))
    monkeypatch.setattr(yt.llm, "complete", lambda *a, **k: ('{"summary": "Bakır yükselir"}', "m"))
    assert yt.process_pending()["done"] == 1
    assert {(h["level"], h["start_sec"]) for h in ya.search("bakır")} == {("transcript", 5), ("summary", None)}


def test_cli_page_and_block(capsys):
    from fastapi.testclient import TestClient
    from borsa_radar.web.app import app
    assert ya.context_block()["signal"] is None
    _video("v1", summary="faiz <b>indirimi</b>", symbols="NVDA", analysis=_an(stocks=[STOCK]))
    assert cli.main(["yt", "ask", "faiz", "--no-llm", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["chunks"][0]["ref"] == 1
    assert cli.main(["yt", "mentions", "NVDA"]) == 0 and "olumlu" in capsys.readouterr().out
    assert cli.main(["yt", "ask", "faiz", "--channel", "yok"]) == 1 and cli.main(["yt", "ask"]) == 1
    assert ya.context_block()["metrics"]["videos"] == 1
    c = TestClient(app)
    c.cookies.set("lang", "en")
    assert "Ask the YouTube archive" in c.get("/akis/youtube").text
    t = c.post("/akis/youtube", data={"q": "zeytinyağı"}).text
    assert "does not mention" in t and "\x02" not in t
