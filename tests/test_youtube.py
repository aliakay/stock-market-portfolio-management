import json
from datetime import timedelta

import pytest

from borsa_radar import config, db, llm, util, youtube


@pytest.fixture
def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    db.init()
    youtube.ensure_channels()
    monkeypatch.setattr(youtube, "_holdings", lambda: {"NVDA", "MU"})


def add(vid="v1", hours=2):
    when = util.iso(util.utcnow() - timedelta(hours=hours))
    db.execute("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, first_seen) VALUES (?,?,?,?,?,?)",
               (vid, youtube.CHANNELS[0][0], "Başlık", f"https://youtu.be/{vid}", when, util.utcnow_iso()))


def test_parse_json3():
    data = {"events": [{"segs": [{"utf8": "merhaba "}, {"utf8": "dünya"}]}, {"segs": [{"utf8": "\n"}]}, {"segs": [{"utf8": "NVDA"}]}]}
    assert youtube.parse_json3(json.dumps(data)) == "merhaba dünya NVDA"


def test_clean_analysis_flags_holdings():
    an = youtube.clean_analysis({"stocks": [{"symbol": "$nvda", "tone": "olumlu", "note": "iyi", "target": "200"},
                                            {"symbol": "bitcoin kötü", "tone": "x"}, {"symbol": "NVDA"}],
                                 "own_trades": [{"symbol": "MU", "action": "aldı", "detail": "dün"}, {"symbol": "MU", "action": "alınır"}]},
                                {"NVDA", "MU"})
    assert [s["symbol"] for s in an["stocks"]] == ["NVDA"]
    assert an["stocks"][0]["in_portfolio"] and an["stocks"][0]["target"] == "200"
    assert len(an["own_trades"]) == 1 and an["own_trades"][0]["in_portfolio"]


def test_success_flow(tmpdb, monkeypatch):
    add()
    monkeypatch.setattr(youtube, "fetch_captions", lambda vid: ("NVDA güzel görünüyor", "tr"))
    out = json.dumps({"summary": "Özet.", "stocks": [{"symbol": "NVDA", "tone": "olumlu", "note": "güçlü", "target": None}], "own_trades": []})
    monkeypatch.setattr(llm, "complete", lambda *a, **k: (out, "claude-x"))
    assert youtube.process_pending()["done"] == 1
    v = youtube.recent()[0]
    assert v["status"] == "done" and v["portfolio_symbols"] == ["NVDA"]
    assert "NVDA" in youtube.text_block()


def test_no_captions_and_retry(tmpdb, monkeypatch):
    add("a")
    add("b")

    def fake(vid):
        if vid == "a":
            raise youtube.CaptionsUnavailable("altyazı yok")
        raise RuntimeError("Sign in to confirm you're not a bot")
    monkeypatch.setattr(youtube, "fetch_captions", fake)
    res = youtube.process_pending()
    assert res["no_captions"] == 1 and res["retry"] == 1
    st = {v["video_id"]: v["status"] for v in youtube.recent()}
    assert st == {"a": "no_captions", "b": "pending"}
    assert "altyazı yok" in youtube.text_block()


def test_context_has_block(tmpdb):
    add()
    from borsa_radar import context
    assert context.youtube_block()[0]["video_id"] == "v1"
