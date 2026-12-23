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
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: False)   # testlerde gerçek anahtar kullanılmasın
    monkeypatch.setattr(youtube, "GEMINI_MIN_GAP", 0)
    monkeypatch.setattr(youtube.time, "sleep", lambda s: None)


def add(vid="v1", hours=2, channel=youtube.CHANNELS[0][0]):
    when = util.iso(util.utcnow() - timedelta(hours=hours))
    db.execute("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, first_seen) VALUES (?,?,?,?,?,?)",
               (vid, channel, "Başlık", f"https://youtu.be/{vid}", when, util.utcnow_iso()))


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


def test_gemini_fallback(tmpdb, monkeypatch):
    add()
    monkeypatch.setattr(youtube, "fetch_captions", lambda vid: (_ for _ in ()).throw(RuntimeError("Sign in to confirm you're not a bot")))
    monkeypatch.setattr(config, "secret", lambda n: "SECRET-KEY" if n == "GEMINI_API_KEY" else None)
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)
    seen = {}
    out = json.dumps({"summary": "Gemini özeti.", "stocks": [{"symbol": "MU", "tone": "olumsuz", "note": "zayıf", "target": "700"}],
                      "own_trades": [{"symbol": "MU", "action": "sattı", "detail": "dün"}]})

    class R:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"candidates": [{"content": {"parts": [{"text": out}]}}]}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, body=json, headers=headers)
        return R()
    monkeypatch.setattr(youtube.httpx, "post", fake_post)
    assert youtube.process_pending()["done"] == 1
    assert "SECRET-KEY" not in seen["url"] and seen["headers"]["x-goog-api-key"] == "SECRET-KEY"
    assert seen["body"]["contents"][0]["parts"][0]["file_data"]["file_uri"] == "https://youtu.be/v1"
    v = youtube.recent()[0]
    assert v["status"] == "done" and v["caption_lang"] == "gemini" and v["portfolio_symbols"] == ["MU"] and v["own_trades"][0]["action"] == "sattı"


def test_gemini_failure_does_not_leak_key(tmpdb, monkeypatch):
    add()
    monkeypatch.setattr(youtube, "fetch_captions", lambda vid: (_ for _ in ()).throw(RuntimeError("bot")))
    monkeypatch.setattr(config, "secret", lambda n: "SECRET-KEY" if n == "GEMINI_API_KEY" else None)
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)

    def boom(*a, **k):
        raise youtube.httpx.ConnectError("connect failed SECRET-KEY")
    monkeypatch.setattr(youtube.httpx, "post", boom)
    youtube.process_pending()
    row = db.query_one("SELECT status, error FROM yt_videos")
    assert row["status"] == "pending" and "SECRET-KEY" not in (row["error"] or "")


def test_gemini_quota_keeps_pending(tmpdb, monkeypatch):
    add("a")
    add("b")
    monkeypatch.setattr(youtube, "fetch_captions", lambda vid: (_ for _ in ()).throw(RuntimeError("bot")))
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)
    calls = []

    def quota(video, held):
        calls.append(video["video_id"])
        raise RuntimeError("Gemini HTTP 429: quota")
    monkeypatch.setattr(youtube, "gemini_summarize", quota)
    youtube.process_pending()
    assert calls == ["a"]
    assert {r["status"] for r in db.query("SELECT status FROM yt_videos")} == {"pending"}
    assert {r["attempts"] for r in db.query("SELECT attempts FROM yt_videos")} == {0}


def test_gemini_retries_429_then_succeeds(tmpdb, monkeypatch):
    add()
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)
    monkeypatch.setattr(config, "secret", lambda n: "K" if n == "GEMINI_API_KEY" else None)
    out = json.dumps({"summary": "ok", "stocks": [], "own_trades": []})
    calls = []

    class R:
        def __init__(self, code): self.status_code = code; self.text = '{"retryDelay": "5s"}'
        def raise_for_status(self): pass
        def json(self): return {"candidates": [{"content": {"parts": [{"text": out}]}}]}

    def post(url, json=None, headers=None, timeout=None):
        calls.append(json["generationConfig"]["mediaResolution"])
        return R(429 if len(calls) == 1 else 200)
    monkeypatch.setattr(youtube.httpx, "post", post)
    monkeypatch.setattr(youtube, "fetch_captions", lambda v: (_ for _ in ()).throw(AssertionError("yt-dlp önce denenmemeli")))
    assert youtube.process_pending()["gemini"] == 1
    assert len(calls) == 2 and calls[0] == "MEDIA_RESOLUTION_LOW"


def test_gemini_daily_quota_not_retried(tmpdb, monkeypatch):
    add()
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)
    monkeypatch.setattr(config, "secret", lambda n: "K" if n == "GEMINI_API_KEY" else None)
    calls = []

    class R:
        status_code = 429
        text = "quota metric ... PerDay ..."
        def raise_for_status(self):
            raise youtube.httpx.HTTPStatusError("x", request=None, response=self)

    monkeypatch.setattr(youtube.httpx, "post", lambda *a, **k: calls.append(1) or R())
    youtube.process_pending()
    assert len(calls) == 2 and db.query_one("SELECT status FROM yt_videos")["status"] == "pending"   # her model bir kez, bekleme yok


def test_gemini_falls_back_to_second_model(tmpdb, monkeypatch):
    add()
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)
    monkeypatch.setattr(config, "secret", lambda n: "K" if n == "GEMINI_API_KEY" else None)
    out = json.dumps([{"summary": "ok", "stocks": [], "own_trades": []}])     # liste biçimi de kabul edilir
    used = []

    class R:
        def __init__(self, code): self.status_code = code; self.text = "PerDay quota" if code == 429 else ""
        def raise_for_status(self):
            if self.status_code >= 400:
                raise youtube.httpx.HTTPStatusError("x", request=None, response=self)
        def json(self): return {"candidates": [{"content": {"parts": [{"text": out}]}}]}

    def post(url, json=None, headers=None, timeout=None):
        used.append(url.split("/models/")[1].split(":")[0])
        return R(429 if len(used) == 1 else 200)
    monkeypatch.setattr(youtube.httpx, "post", post)
    assert youtube.process_pending()["gemini"] == 1
    assert used == [youtube.GEMINI_MODEL_DEFAULT, youtube.GEMINI_FALLBACK_DEFAULT]


def test_detailed_sections_and_redo(tmpdb, monkeypatch):
    add("a")
    add("b", hours=3)
    db.execute("UPDATE yt_videos SET status='done', summary='eski', analysis='{\"stocks\": [], \"own_trades\": []}'")
    assert youtube.recent()[0]["flow"] == []            # eski biçim de okunur
    new = {"summary": "yeni", "flow": ["Önce Fed'i anlattı.", ""], "macro": [{"topic": "Fed", "view": "indirim bekliyor"}, {"topic": "dolar"}],
           "sectors": [{"name": "yarı iletken", "view": "güçlü"}], "own_trades": [], "_model": "m1",
           "stocks": [{"symbol": "NVDA", "tone": "olumlu", "note": "talep", "target": "250", "levels": "destek 180"}]}

    def fake(video, held):
        if video["video_id"] == "b":
            raise RuntimeError("Gemini HTTP 429: quota")
        return new
    monkeypatch.setattr(youtube, "gemini_summarize", fake)
    assert youtube.redo(3) == {"done": 1, "failed": ["b"]}
    v = {x["video_id"]: x for x in youtube.recent()}
    assert v["b"]["summary"] == "eski" and v["b"]["status"] == "done"
    assert v["a"]["flow"] == ["Önce Fed'i anlattı."] and len(v["a"]["macro"]) == 1 and v["a"]["model"] == "m1"
    assert v["a"]["stocks"][0]["levels"] == "destek 180"
    text = youtube.text_block()
    assert "Makro / Fed" in text and "destek 180" in text


NEW_CHANNEL = "UCDXTQ8nWmx_EhZ2v-kp7QxA"      # Ben Felix
OLD_CHANNELS = ["UCtpBpVlzN4fbgLKc-Zg-_aA", "UCrXj09uA0Nqv65st774NEKw", "UCGBytjbMXiF1nbe6HD7iORQ"]


def test_channel_list(tmpdb):
    ids = [c[0] for c in youtube.CHANNELS]
    assert len(ids) == len(set(ids)) == 10
    assert youtube.PRIORITY_CHANNELS == set(OLD_CHANNELS) and youtube.PRIORITY_CHANNELS < set(ids)
    assert {r["channel_id"] for r in db.query("SELECT channel_id FROM yt_channels WHERE active = 1")} == set(ids)


def test_priority_channels_first_then_by_date(tmpdb, monkeypatch):
    add("new_oldest", hours=40, channel=NEW_CHANNEL)
    add("new_later", hours=30, channel=NEW_CHANNEL)
    for i, ch in enumerate(OLD_CHANNELS):
        add(f"prio{i}", hours=20 - i, channel=ch)
    monkeypatch.setattr(youtube, "gemini_enabled", lambda: True)
    monkeypatch.setattr(config, "secret", lambda n: None)
    calls = []

    def limited(video, held):
        calls.append(video["video_id"])
        if len(calls) > 4:
            raise RuntimeError("Gemini HTTP 429: quota")
        return {"summary": "ok"}
    monkeypatch.setattr(youtube, "gemini_summarize", limited)
    res = youtube.process_pending()
    assert calls == ["prio0", "prio1", "prio2", "new_oldest", "new_later"]
    assert res["done"] == 4 and res["retry"] == 1
    assert db.query_one("SELECT status FROM yt_videos WHERE video_id = 'new_later'")["status"] == "pending"   # sonraki tura kalır


def test_prompts_ask_for_turkish_whatever_the_language():
    video = {"title": "Retirement Planning by Age", "url": "u"}
    for prompt in (youtube.gemini_prompt(video, set()), youtube.prompt_for(video, "hello", set())):
        assert "hangi dilde olursa olsun Türkçe" in prompt
