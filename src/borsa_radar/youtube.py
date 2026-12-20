"""YouTube takibi: kanal RSS'i → altyazı (yt-dlp) → Türkçe LLM özeti → radar.db.

Telegram'a hiçbir şey göndermez; sonuçlar `borsa-radar context --json` içindeki `youtube_3d` bloğunda ve
`borsa-radar youtube list` komutunda okunur. Altyazı alınamazsa (bot doğrulaması vb.) video 'pending' kalır ve
sonraki turlarda yeniden denenir; altyazısı gerçekten olmayan video 'no_captions' olarak kaydedilir.
Opsiyonel: YOUTUBE_COOKIES_FILE (env ya da secrets.env) → yt-dlp çerez dosyası.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from datetime import timedelta
from pathlib import Path

import feedparser
import httpx

from . import config, db, llm
from .util import fmt_local, iso, parse_dt, utcnow, utcnow_iso

log = logging.getLogger(__name__)

CHANNELS = [
    ("UCtpBpVlzN4fbgLKc-Zg-_aA", "@micro2macr0", "Micro2Macro"),
    ("UCrXj09uA0Nqv65st774NEKw", "@boraozkentlenasdaq", "Bora Özkent"),
    ("UCGBytjbMXiF1nbe6HD7iORQ", "@kanalfinans", "Kanal Finans"),
]
FEED = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
RECENT_DAYS = 3          # RSS'te bundan eski videolar işlenmez
MAX_ATTEMPTS = 12        # altyazı çekme denemesi (bir tur ≈ 1 saat)
MAX_TRANSCRIPT = 60_000  # LLM'e giden en çok karakter
SUB_LANGS = ["tr", "tr-orig", "en", "en-orig"]


class CaptionsUnavailable(Exception):
    """Video'nun altyazısı yok (kalıcı)."""


def ensure_channels() -> None:
    for cid, handle, name in CHANNELS:
        db.execute("INSERT OR IGNORE INTO yt_channels(channel_id, handle, name) VALUES (?, ?, ?)", (cid, handle, name))


# ── kanal RSS ──────────────────────────────────────────────

def fetch_feed(channel_id: str) -> list[dict]:
    r = httpx.get(FEED.format(channel_id), timeout=20, follow_redirects=True, headers={"User-Agent": config.BROWSER_UA})
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.text).entries:
        vid = getattr(e, "yt_videoid", None) or str(e.get("id", "")).split(":")[-1]
        if not vid:
            continue
        out.append({"video_id": vid, "title": e.get("title", "").strip(), "url": e.get("link") or f"https://www.youtube.com/watch?v={vid}",
                    "published_at": e.get("published")})
    return out


def collect_feeds() -> int:
    """RSS'i oku, son RECENT_DAYS gündeki yeni videoları ekle. Eklenen sayı döner."""
    ensure_channels()
    cutoff = utcnow() - timedelta(days=RECENT_DAYS)
    new = 0
    for ch in db.query("SELECT * FROM yt_channels WHERE active = 1"):
        try:
            items = fetch_feed(ch["channel_id"])
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("youtube feed %s failed: %s", ch["handle"], exc)
            continue
        for it in items:
            when = parse_dt(it["published_at"]) if it["published_at"] else None
            if when is None or when < cutoff:
                continue
            if db.query_one("SELECT 1 FROM yt_videos WHERE video_id = ?", (it["video_id"],)):
                continue
            db.execute("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, first_seen) VALUES (?,?,?,?,?,?)",
                       (it["video_id"], ch["channel_id"], it["title"], it["url"], iso(when), utcnow_iso()))
            new += 1
    return new


# ── altyazı ────────────────────────────────────────────────

def parse_json3(text: str) -> str:
    data = json.loads(text)
    parts = []
    for ev in data.get("events", []):
        line = "".join(s.get("utf8", "") for s in ev.get("segs") or [])
        line = line.replace("\n", " ").strip()
        if line:
            parts.append(line)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def fetch_captions(video_id: str) -> tuple[str, str]:
    """(metin, dil). Altyazı yoksa CaptionsUnavailable; ağ/bot engeli gibi geçici hatalarda başka istisna."""
    import yt_dlp
    with tempfile.TemporaryDirectory() as tmp:
        opts = {"skip_download": True, "writesubtitles": True, "writeautomaticsub": True, "subtitleslangs": SUB_LANGS,
                "subtitlesformat": "json3", "outtmpl": str(Path(tmp) / "%(id)s"), "quiet": True, "no_warnings": True,
                "noprogress": True, "socket_timeout": 30}
        cookies = config.secret("YOUTUBE_COOKIES_FILE")
        if cookies:
            opts["cookiefile"] = cookies
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        files = sorted(Path(tmp).glob(f"{video_id}.*.json3"))
        by_lang = {f.name[len(video_id) + 1:-len(".json3")]: f for f in files}
        for lang in SUB_LANGS:
            if lang in by_lang:
                text = parse_json3(by_lang[lang].read_text(encoding="utf-8"))
                if text:
                    return text, lang
        if not files and not (info.get("subtitles") or info.get("automatic_captions")):
            raise CaptionsUnavailable("altyazı yok")
        if not files:
            raise CaptionsUnavailable("tr/en altyazı yok")
        raise CaptionsUnavailable("altyazı boş")


# ── özet ───────────────────────────────────────────────────

def _holdings() -> set[str]:
    from . import portfolio
    try:
        return {p["symbol"].upper() for p in portfolio.positions()}
    except Exception:  # noqa: BLE001
        return set()


def prompt_for(video: dict, transcript: str, held: set[str]) -> str:
    cut = transcript[:MAX_TRANSCRIPT] + (" […kısaltıldı]" if len(transcript) > MAX_TRANSCRIPT else "")
    return (
        "Aşağıda bir finans YouTube videosunun altyazısı var (otomatik altyazı olabilir, hatalar içerebilir). "
        "Videoyu Türkçe özetle ve SADECE geçerli JSON döndür (başka metin yok):\n"
        '{"summary": "3-5 cümlelik Türkçe özet", '
        '"stocks": [{"symbol": "ABD borsa kodu (NVDA gibi)", "tone": "olumlu|olumsuz|nötr", '
        '"note": "bu hisse için ne dendi, tek cümle", "target": "hedef fiyat ya da önemli seviye, yoksa null"}], '
        '"own_trades": [{"symbol": "...", "action": "aldı|sattı", "detail": "ne zaman/ne kadar söylediyse"}]}\n'
        "Kurallar: yalnızca videoda gerçekten adı geçen hisseleri yaz, uydurma. Endeksleri, kripto ve emtiayı stocks'a koyma "
        "(ama özetin içinde anlat). own_trades yalnızca konuşmacı KENDİSİNİN aldığını ya da sattığını açıkça söylüyorsa; "
        "'alınabilir' gibi öneriler değil. Altyazıda geçmeyen hiçbir rakamı yazma.\n"
        f"Takipçinin portföyündeki hisseler (bunlara özel dikkat et): {', '.join(sorted(held)) or 'yok'}.\n\n"
        f"BAŞLIK: {video['title']}\nKANAL: {video.get('channel_name') or ''}\n\nALTYAZI:\n{cut}"
    )


_SYM = re.compile(r"^[A-Z]{1,5}([.-][A-Z])?$")


def clean_analysis(data: dict, held: set[str]) -> dict:
    stocks, seen = [], set()
    for s in data.get("stocks") or []:
        sym = str(s.get("symbol", "")).upper().strip().lstrip("$")
        if not _SYM.match(sym) or sym in seen:
            continue
        seen.add(sym)
        tone = str(s.get("tone", "nötr")).lower()
        tone = tone if tone in ("olumlu", "olumsuz", "nötr") else "nötr"
        stocks.append({"symbol": sym, "tone": tone, "note": str(s.get("note") or "")[:300], "target": (str(s["target"])[:80] if s.get("target") else None),
                       "in_portfolio": sym in held})
    trades = []
    for t in data.get("own_trades") or []:
        sym = str(t.get("symbol", "")).upper().strip().lstrip("$")
        act = str(t.get("action", "")).lower()
        if sym and act in ("aldı", "sattı"):
            trades.append({"symbol": sym, "action": act, "detail": str(t.get("detail") or "")[:200], "in_portfolio": sym in held})
    return {"stocks": stocks, "own_trades": trades}


def summarize(video: dict, held: set[str]) -> None:
    text, model = llm.complete(prompt_for(video, video["transcript"], held), timeout=300, budget="daily")
    data = llm.parse_json(text)
    an = clean_analysis(data, held)
    syms = sorted({s["symbol"] for s in an["stocks"]} | {t["symbol"] for t in an["own_trades"]})
    mine = [s for s in syms if s in held]
    db.execute("UPDATE yt_videos SET status='done', summary=?, analysis=?, symbols=?, holdings=?, error=NULL, analyzed_at=? WHERE video_id=?",
               (str(data.get("summary") or "").strip(), json.dumps(an, ensure_ascii=False), " ".join(syms), " ".join(mine), utcnow_iso(), video["video_id"]))


# ── tur ────────────────────────────────────────────────────

def process_pending() -> dict:
    held = _holdings()
    res = {"transcribed": 0, "done": 0, "no_captions": 0, "retry": 0, "failed": 0}
    rows = db.query("""SELECT v.*, c.name AS channel_name FROM yt_videos v JOIN yt_channels c USING(channel_id)
                       WHERE v.status IN ('pending','transcribed') ORDER BY v.published_at""")
    for r in rows:
        v = dict(r)
        if v["status"] == "pending":
            try:
                text, lang = fetch_captions(v["video_id"])
                db.execute("UPDATE yt_videos SET status='transcribed', transcript=?, caption_lang=?, error=NULL WHERE video_id=?", (text, lang, v["video_id"]))
                v.update(status="transcribed", transcript=text, caption_lang=lang)
                res["transcribed"] += 1
            except CaptionsUnavailable as exc:
                db.execute("UPDATE yt_videos SET status='no_captions', error=? WHERE video_id=?", (str(exc), v["video_id"]))
                res["no_captions"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - bot doğrulaması, ağ hatası...
                n = v["attempts"] + 1
                old = (parse_dt(v["published_at"]) or utcnow()) < utcnow() - timedelta(days=RECENT_DAYS)
                final = n >= MAX_ATTEMPTS or old
                db.execute("UPDATE yt_videos SET attempts=?, error=?, status=? WHERE video_id=?",
                           (n, str(exc)[:300], "error" if final else "pending", v["video_id"]))
                res["failed" if final else "retry"] += 1
                log.warning("youtube captions %s: %s", v["video_id"], str(exc)[:200])
                continue
        try:
            summarize(v, held)
            res["done"] += 1
        except llm.CapReached:
            log.info("youtube: LLM bütçesi dolu, özet sonraya kaldı")
            break
        except llm.LLMError as exc:
            db.execute("UPDATE yt_videos SET error=? WHERE video_id=?", (str(exc)[:300], v["video_id"]))
            log.warning("youtube summary %s: %s", v["video_id"], exc)
    return res


def collect() -> dict:
    new = collect_feeds()
    res = process_pending()
    res["new"] = new
    return res


# ── okuma ──────────────────────────────────────────────────

def recent(days: int = 3) -> list[dict]:
    since = iso(utcnow() - timedelta(days=days))
    out = []
    for r in db.query("""SELECT v.*, c.name AS channel_name, c.handle FROM yt_videos v JOIN yt_channels c USING(channel_id)
                         WHERE COALESCE(v.published_at, v.first_seen) >= ? ORDER BY v.published_at DESC""", (since,)):
        an = db.loads(r["analysis"], {}) or {}
        status_tr = {"done": "özetlendi", "no_captions": "altyazı yok", "pending": "altyazı bekleniyor (yeniden denenecek)",
                     "transcribed": "özet bekliyor", "error": "altyazı alınamadı"}.get(r["status"], r["status"])
        out.append({"video_id": r["video_id"], "channel": r["channel_name"], "title": r["title"], "url": r["url"],
                    "published": fmt_local(r["published_at"]) if r["published_at"] else None, "status": r["status"], "status_tr": status_tr,
                    "caption_lang": r["caption_lang"], "summary": r["summary"], "stocks": an.get("stocks", []),
                    "own_trades": an.get("own_trades", []), "portfolio_symbols": (r["holdings"] or "").split(), "error": r["error"]})
    return out


def text_block(days: int = 3) -> str:
    vids = recent(days)
    if not vids:
        return ""
    lines = [f"\nYOUTUBE (son {days} gün, {len(vids)} video):"]
    for v in vids:
        head = f"- [{v['channel']}] {v['title']} ({v['published']}) {v['url']}"
        if v["status"] != "done":
            lines.append(f"{head} — {v['status_tr']}")
            continue
        lines.append(f"{head}\n  {v['summary']}")
        for s in v["stocks"]:
            lines.append(f"  · {'★' if s['in_portfolio'] else ''}{s['symbol']}: {s['tone']}; {s['note']}" + (f" (hedef/seviye: {s['target']})" if s["target"] else ""))
        for t in v["own_trades"]:
            lines.append(f"  · KENDİ İŞLEMİ: {t['symbol']} {t['action']} — {t['detail']}")
    return "\n".join(lines)
