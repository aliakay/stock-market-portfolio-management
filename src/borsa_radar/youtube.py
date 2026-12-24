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
import time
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
    ("UCdw_hrRESHAuthNP9Pg8EIQ", "@DikkatBoğaÇıkabilir", "Dikkat Boğa Çıkabilir"),
    ("UCU1l_gWfDhmvG2TgLMuK2ag", "@IntegralForexTV", "Integral ForexTV"),
    ("UCW4Y4bPuafXwVEs0oly5vdw", "@MeseleEkonomi", "Mesele Ekonomi"),
    ("UCFBpVaKCC0ajGps1vf0AgBg", "@humphrey", "Humphrey Yang"),
    ("UCOErWFfNOQzXsgE7f5S_ULw", "@rationalreminder", "The Rational Reminder Podcast"),
    ("UCDXTQ8nWmx_EhZ2v-kp7QxA", "@BenFelixCSI", "Ben Felix"),
    ("UC9vUu4vlIlMC0dHQCTvQPbg", "@MoneyGuyShow", "The Money Guy Show"),
]
# Gemini'nin ücretsiz kotası (günde ≈8 saat video) yetmezse önce bunlar özetlenir; diğerleri kalan kotayla.
PRIORITY_CHANNELS = {
    "UCtpBpVlzN4fbgLKc-Zg-_aA",   # Micro2Macro
    "UCrXj09uA0Nqv65st774NEKw",   # Bora Özkent
    "UCGBytjbMXiF1nbe6HD7iORQ",   # Kanal Finans
}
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
    for attempt in range(3):             # YouTube RSS zaman zaman 503 verir
        r = httpx.get(FEED.format(channel_id), timeout=20, follow_redirects=True, headers={"User-Agent": config.BROWSER_UA})
        if r.status_code < 500 or attempt == 2:
            break
        time.sleep(2 * (attempt + 1))
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.text).entries:
        vid = getattr(e, "yt_videoid", None) or str(e.get("id", "")).split(":")[-1]
        if not vid:
            continue
        out.append({"video_id": vid, "title": e.get("title", "").strip(), "url": e.get("link") or f"https://www.youtube.com/watch?v={vid}",
                    "published_at": e.get("published"), "description": (e.get("summary") or "").strip()[:2000] or None})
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
            db.execute("INSERT INTO yt_videos(video_id, channel_id, title, url, published_at, first_seen, description) VALUES (?,?,?,?,?,?,?)",
                       (it["video_id"], ch["channel_id"], it["title"], it["url"], iso(when), utcnow_iso(), it.get("description")))
            new += 1
    return new


# ── altyazı ────────────────────────────────────────────────

class Captions(str):
    """Altyazı metni; `segments` = [(başlangıç saniyesi, metin)] (arama kesitlerinin zaman damgası için)."""
    segments: list[tuple[int, str]] = []


def parse_json3(text: str) -> Captions:
    data = json.loads(text)
    segs = []
    for ev in data.get("events", []):
        line = "".join(s.get("utf8", "") for s in ev.get("segs") or [])
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            segs.append((int((ev.get("tStartMs") or 0) / 1000), line))
    out = Captions(" ".join(t for _, t in segs))
    out.segments = segs
    return out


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


SCHEMA_RULES = (
    "Video hangi dilde olursa olsun Türkçe, AYRINTILI bir analiz yaz ve SADECE geçerli tek bir JSON nesnesi döndür (başka metin yok):\n"
    '{"summary": "videonun ana tezi ve sonucu, 3-5 cümle", '
    '"flow": ["videoda söylenenlerin baştan sona ayrıntılı akışı; her madde bir konu, 2-5 cümle: ne dedi, hangi gerekçe ve rakamla"], '
    '"macro": [{"topic": "Fed|faiz|enflasyon|dolar|tahvil|büyüme|politika|diğer", "view": "konuşmacının görüşü, gerekçesi ve beklentisi"}], '
    '"sectors": [{"name": "şirket, sektör, endeks, kripto ya da emtia", "view": "görüş, gerekçe, seviyeler"}], '
    '"stocks": [{"symbol": "ABD borsa kodu (NVDA gibi)", "tone": "olumlu|olumsuz|nötr", '
    '"note": "ne dendi ve gerekçesi, gerektiği kadar cümle", "target": "hedef fiyat, söylenmediyse null", '
    '"levels": "destek/direnç/giriş/stop seviyeleri, söylenmediyse null"}], '
    '"own_trades": [{"symbol": "...", "action": "aldı|sattı", "detail": "ne zaman, ne kadar, hangi fiyattan, neden (söylediyse)"}]}\n'
    "Kurallar: kısa tutma; videodaki her konuyu flow'a sırasıyla yaz, uzun videoda daha çok madde kullan. "
    "Konuşulmayan bölüm için boş liste [] döndür, doldurmak için uydurma. Yalnızca videoda gerçekten adı geçen hisseleri yaz; "
    "endeks, kripto ve emtiayı stocks'a değil sectors'a koy. own_trades yalnızca konuşmacı KENDİSİNİN aldığını ya da sattığını "
    "açıkça söylüyorsa; 'alınabilir' gibi öneriler değil. Videoda söylenmeyen hiçbir rakamı yazma. "
    "Reklam ve sponsor bölümlerini görüş gibi aktarma.\n"
)


def _held_line(held: set[str]) -> str:
    return f"Takipçinin portföyündeki hisseler (bunlara özel dikkat et): {', '.join(sorted(held)) or 'yok'}.\n"


def prompt_for(video: dict, transcript: str, held: set[str]) -> str:
    cut = transcript[:MAX_TRANSCRIPT] + (" […kısaltıldı]" if len(transcript) > MAX_TRANSCRIPT else "")
    return (
        "Aşağıda bir finans YouTube videosunun altyazısı var (otomatik altyazı olabilir, hatalar içerebilir). "
        + SCHEMA_RULES + _held_line(held)
        + f"\nBAŞLIK: {video['title']}\nKANAL: {video.get('channel_name') or ''}\n\nALTYAZI:\n{cut}"
    )


_SYM = re.compile(r"^[A-Z]{1,5}([.-][A-Z])?$")


def _txt(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _pairs(items, key: str) -> list[dict]:
    """[{key, view}] listesini temizler; görüşü boş olanları atar."""
    return [{key: _txt(x.get(key), 200), "view": _txt(x.get("view"), 3000)}
            for x in items or [] if isinstance(x, dict) and _txt(x.get("view"), 1)]


def clean_analysis(data: dict, held: set[str]) -> dict:
    stocks, seen = [], set()
    for s in data.get("stocks") or []:
        sym = str(s.get("symbol", "")).upper().strip().lstrip("$")
        if not _SYM.match(sym) or sym in seen:
            continue
        seen.add(sym)
        tone = str(s.get("tone", "nötr")).lower()
        tone = tone if tone in ("olumlu", "olumsuz", "nötr") else "nötr"
        stocks.append({"symbol": sym, "tone": tone, "note": _txt(s.get("note"), 2000), "target": _txt(s.get("target"), 300) or None,
                       "levels": _txt(s.get("levels"), 500) or None, "in_portfolio": sym in held})
    trades = []
    for t in data.get("own_trades") or []:
        sym = str(t.get("symbol", "")).upper().strip().lstrip("$")
        act = str(t.get("action", "")).lower()
        if sym and act in ("aldı", "sattı"):
            trades.append({"symbol": sym, "action": act, "detail": _txt(t.get("detail"), 1000), "in_portfolio": sym in held})
    flow = data.get("flow") or []
    flow = [flow] if isinstance(flow, str) else flow
    return {"flow": [_txt(x, 3000) for x in flow if isinstance(x, str) and x.strip()], "macro": _pairs(data.get("macro"), "topic"),
            "sectors": _pairs(data.get("sectors"), "name"), "stocks": stocks, "own_trades": trades, "model": data.get("_model")}


def summarize(video: dict, held: set[str]) -> None:
    text, model = llm.complete(prompt_for(video, video["transcript"], held), timeout=300, budget="daily")
    data = _as_dict(llm.parse_json(text))
    data["_model"] = model
    store_analysis(video, data, held)


def store_analysis(video: dict, data: dict, held: set[str]) -> None:
    an = clean_analysis(data, held)
    syms = sorted({s["symbol"] for s in an["stocks"]} | {t["symbol"] for t in an["own_trades"]})
    mine = [s for s in syms if s in held]
    db.execute("UPDATE yt_videos SET status='done', summary=?, analysis=?, symbols=?, holdings=?, error=NULL, analyzed_at=? WHERE video_id=?",
               (str(data.get("summary") or "").strip(), json.dumps(an, ensure_ascii=False), " ".join(syms), " ".join(mine), utcnow_iso(), video["video_id"]))
    _index(video["video_id"])


def _index(video_id: str, segments=None) -> None:
    """Arama dizinini güncelle; dizin hatası özet akışını durdurmaz."""
    from . import yt_archive
    try:
        yt_archive.index_video(video_id, segments)
    except Exception:  # noqa: BLE001
        log.exception("youtube index %s", video_id)


# ── Gemini yedeği: altyazı alınamazsa YouTube URL'sini Gemini'ye ver ──

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"


def gemini_enabled() -> bool:
    return bool(config.secret("GEMINI_API_KEY"))


def gemini_prompt(video: dict, held: set[str]) -> str:
    return ("Bu bir finans YouTube videosu. Videonun TAMAMINDA konuşulanları dinle. " + SCHEMA_RULES + _held_line(held)
            + f"BAŞLIK: {video['title']}")


GEMINI_MIN_GAP = 8.0       # ücretsiz kademe ≈10 istek/dk: istekler arası en az bu kadar saniye
GEMINI_MAX_WAIT = 70.0     # 429'da sunucunun söylediği bekleme bundan uzunsa (günlük kota) bekleme, sonraki tura bırak
_last_gemini = 0.0


def _retry_delay(resp) -> float | None:
    """429/503 gövdesindeki retryDelay (saniye). Günlük kota ise None."""
    body = resp.text or ""
    if "PerDay" in body or "per_day" in body.lower():
        return None
    m = re.search(r'"retryDelay":\s*"([\d.]+)s"', body)
    return float(m.group(1)) + 1 if m else 20.0


def _as_dict(data) -> dict:
    """Bazı modeller JSON'u tek elemanlı liste içinde döndürür."""
    if isinstance(data, list):
        data = next((x for x in data if isinstance(x, dict)), {})
    if not isinstance(data, dict):
        raise RuntimeError("Gemini yanıtı beklenen JSON biçiminde değil")
    return data


GEMINI_MODEL_DEFAULT = "gemini-4-hydrogen"       # 23.12.2026 testi: en zengin özet (7 hisse), ~40 sn
GEMINI_FALLBACK_DEFAULT = "gemini-3.6-flash"     # 429/503 olursa (çalışıyor, ~75 sn)


def gemini_models() -> list[str]:
    first = config.secret("GEMINI_MODEL") or GEMINI_MODEL_DEFAULT
    second = config.secret("GEMINI_FALLBACK_MODEL") or GEMINI_FALLBACK_DEFAULT
    return [first] if second == first else [first, second]


def _gemini_call(key: str, model: str, body: dict, vid: str) -> str:
    """Tek model için istek: 429/503'te kısa bekleyip 2 kez dener, günlük kota ise hemen pes eder."""
    global _last_gemini
    last = None
    for attempt in range(2):
        gap = GEMINI_MIN_GAP - (time.monotonic() - _last_gemini)
        if gap > 0:
            time.sleep(gap)
        _last_gemini = time.monotonic()
        try:
            r = httpx.post(GEMINI_URL.format(model), json=body, headers={"x-goog-api-key": key}, timeout=300)
            if r.status_code in (429, 503) and attempt == 0:
                wait = _retry_delay(r)
                if wait is not None and wait <= GEMINI_MAX_WAIT:
                    log.info("youtube gemini %s (%s): HTTP %s, %.0f sn bekleniyor", vid, model, r.status_code, wait)
                    time.sleep(wait)
                    continue
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts)
        except httpx.HTTPStatusError as exc:
            last = RuntimeError(f"Gemini HTTP {exc.response.status_code} ({model}): {exc.response.text[:200]}".replace(key, "***"))
            break
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            last = RuntimeError(f"Gemini yanıtı alınamadı ({model}, {type(exc).__name__})")
            break
    raise last or RuntimeError("Gemini yanıtı alınamadı")


def gemini_summarize(video: dict, held: set[str]) -> dict:
    """Videonun herkese açık URL'sini Gemini'ye verir, ayrıştırılmış JSON döner. Anahtar yalnızca istek başlığında gider.
    Birincil model 429/503 verirse yedek modeli dener; ikisi de olmazsa son hatayı fırlatır (429 ise sonraki tura kalır)."""
    key = config.secret("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY yok")
    # düşük çözünürlük: video başına token ≈ 100/sn → dakikalık token kotasına sığar
    body = {"contents": [{"parts": [{"file_data": {"file_uri": video["url"]}}, {"text": gemini_prompt(video, held)}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2, "mediaResolution": "MEDIA_RESOLUTION_LOW"}}
    err = None
    for model in gemini_models():
        try:
            text = _gemini_call(key, model, body, video["video_id"])
            data = _as_dict(llm.parse_json(text))
            data["_model"] = model
            return data
        except Exception as exc:  # noqa: BLE001 - sonraki modele geç
            err = exc
            log.warning("youtube gemini %s (%s): %s", video["video_id"], model, str(exc)[:160])
    raise err


# ── tur ────────────────────────────────────────────────────

def process_pending() -> dict:
    held = _holdings()
    quota_hit = False   # Gemini 429: bu turda tekrar deneme, videoyu sonraki tura bırak
    res = {"transcribed": 0, "done": 0, "no_captions": 0, "retry": 0, "failed": 0}
    rows = db.query("""SELECT v.*, c.name AS channel_name FROM yt_videos v JOIN yt_channels c USING(channel_id)
                       WHERE v.status IN ('pending','transcribed') ORDER BY v.published_at""")
    rows = sorted(rows, key=lambda r: r["channel_id"] not in PRIORITY_CHANNELS)   # kararlı sıralama: grup içinde tarih sırası korunur
    for r in rows:
        v = dict(r)
        if v["status"] == "pending":
            # Çerez dosyası yokken yt-dlp bu VM'de her zaman bot doğrulamasına takılır: önce Gemini, olmazsa yt-dlp.
            gemini_first = gemini_enabled() and not config.secret("YOUTUBE_COOKIES_FILE")
            gerr = None
            if gemini_first:
                if quota_hit:
                    res["retry"] += 1
                    continue
                try:
                    store_analysis(v, gemini_summarize(v, held), held)
                    db.execute("UPDATE yt_videos SET caption_lang='gemini', error=NULL WHERE video_id=?", (v["video_id"],))
                    res["done"] += 1
                    res["gemini"] = res.get("gemini", 0) + 1
                    continue
                except Exception as gexc:  # noqa: BLE001
                    log.warning("youtube gemini %s: %s", v["video_id"], str(gexc)[:200])
                    if "HTTP 429" in str(gexc):
                        quota_hit = True
                        res["retry"] += 1
                        continue
                    gerr = gexc
            try:
                text, lang = fetch_captions(v["video_id"])
                db.execute("UPDATE yt_videos SET status='transcribed', transcript=?, caption_lang=?, error=NULL WHERE video_id=?", (str(text), lang, v["video_id"]))
                _index(v["video_id"], getattr(text, "segments", None))
                v.update(status="transcribed", transcript=text, caption_lang=lang)
                res["transcribed"] += 1
            except Exception as exc:  # noqa: BLE001 - bot doğrulaması, ağ hatası, altyazı yok...
                if gemini_enabled() and not gemini_first:
                    if quota_hit:
                        res["retry"] += 1
                        continue
                    try:
                        store_analysis(v, gemini_summarize(v, held), held)
                        db.execute("UPDATE yt_videos SET caption_lang='gemini', error=NULL WHERE video_id=?", (v["video_id"],))
                        res["done"] += 1
                        res["gemini"] = res.get("gemini", 0) + 1
                        continue
                    except Exception as gexc:  # noqa: BLE001
                        log.warning("youtube gemini %s: %s", v["video_id"], str(gexc)[:200])
                        if "HTTP 429" in str(gexc):
                            quota_hit = True
                            res["retry"] += 1
                            continue
                        gerr = gexc
                if gerr is not None:
                    exc = RuntimeError(f"{str(exc)[:120]} | gemini: {str(gerr)[:150]}")
                if isinstance(exc, CaptionsUnavailable):
                    db.execute("UPDATE yt_videos SET status='no_captions', error=? WHERE video_id=?", (str(exc), v["video_id"]))
                    res["no_captions"] += 1
                    continue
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


def redo(days: int = RECENT_DAYS) -> dict:
    """Son `days` günün özetlenmiş videolarını güncel istemle yeniden özetler. Hata olursa eski özet yerinde kalır."""
    held = _holdings()
    res = {"done": 0, "failed": []}
    for r in db.query("""SELECT v.*, c.name AS channel_name FROM yt_videos v JOIN yt_channels c USING(channel_id)
                         WHERE v.status = 'done' AND v.published_at >= ? ORDER BY v.published_at""", (iso(utcnow() - timedelta(days=days)),)):
        v = dict(r)
        try:
            if v["transcript"]:
                summarize(v, held)
            else:
                store_analysis(v, gemini_summarize(v, held), held)
            res["done"] += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("youtube redo %s: %s", v["video_id"], str(exc)[:200])
            res["failed"].append(v["video_id"])
    return res


def collect() -> dict:
    new = collect_feeds()
    res = process_pending()
    from . import yt_archive
    yt_archive.ensure_index()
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
                    "caption_lang": r["caption_lang"], "summary": r["summary"], "flow": an.get("flow", []),
                    "macro": an.get("macro", []), "sectors": an.get("sectors", []), "model": an.get("model"), "stocks": an.get("stocks", []),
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
        lines += [f"  Akış {i}. {x}" for i, x in enumerate(v["flow"], 1)]
        lines += [f"  Makro / {m['topic']}: {m['view']}" for m in v["macro"]]
        lines += [f"  Şirket-sektör / {m['name']}: {m['view']}" for m in v["sectors"]]
        for s in v["stocks"]:
            lines.append(f"  · {'★' if s['in_portfolio'] else ''}{s['symbol']}: {s['tone']}; {s['note']}" + (f" (hedef: {s['target']})" if s["target"] else "")
                         + (f" (seviyeler: {s['levels']})" if s.get("levels") else ""))
        for t in v["own_trades"]:
            lines.append(f"  · KENDİ İŞLEMİ: {t['symbol']} {t['action']} — {t['detail']}")
    return "\n".join(lines)
