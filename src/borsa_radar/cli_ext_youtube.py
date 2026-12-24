"""CLI: `borsa-radar youtube [run | redo | list | show VIDEO_ID] [--days 3] [--json]` — YouTube takibi (Telegram'a hiçbir şey göndermez).
`borsa-radar yt ask "soru" | mentions SYM | index` — arşivde arama (yt_archive.py)."""

from __future__ import annotations

import json


def cmd_youtube(a) -> int:
    from . import db, youtube
    if a.action == "run":
        res = youtube.collect()
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if a.action == "redo":
        res = youtube.redo(a.days)
        print(json.dumps(res, ensure_ascii=False))
        return 1 if res["failed"] else 0
    if a.action == "show":
        r = db.query_one("SELECT * FROM yt_videos WHERE video_id = ?", (a.arg,)) if a.arg else None
        if not r:
            print("video bulunamadı")
            return 1
        d = dict(r)
        d["analysis"] = db.loads(d["analysis"], {})
        d["transcript"] = (d["transcript"] or "")[:600] + ("…" if len(d["transcript"] or "") > 600 else "")
        print(json.dumps(d, ensure_ascii=False, indent=1))
        return 0
    vids = youtube.recent(a.days)
    if a.json:
        print(json.dumps(vids, ensure_ascii=False, indent=1))
        return 0
    if not vids:
        print(f"son {a.days} günde video yok")
    print(youtube.text_block(a.days).strip())
    return 0


def cmd_yt(a) -> int:
    import sys

    from . import context, yt_archive as ya
    if a.action == "index":
        print(f"{ya.ensure_index()} video dizine eklendi")
        return 0
    if not a.arg:
        print("✗ soru ya da sembol gerekli", file=sys.stderr)
        return 1
    if a.action == "mentions":
        r = ya.yt_mentions(a.arg, a.days)
        if a.json:
            print(context.dumps(r))
            return 0
        print(f"{r['symbol']}: son {r['days']} günde {r['videos']} video")
        for i in r["items"]:
            print(f"  {i['published']} [{i['channel']}] {i['tone'] or '—'}: {i['note'] or ''}\n    {i['url']}")
    else:
        try:
            r = ya.ask(a.arg, a.channel, a.mode, use_llm=not a.no_llm)
        except ValueError as exc:
            print(f"✗ {exc}", file=sys.stderr)
            return 1
        if a.json:
            print(context.dumps(r))
            return 0
        print(r["answer"] or r["mode_tr"])
        for q in r["quotes"]:
            print(f"  “{q['quote']}”\n    {q['channel']}, {q['published']} ({q['level_tr']}) {q['url']}")
        if r["chunks"]:
            print("Kesitler:")
        for h in r["chunks"]:
            print(f"  [{h['ref']}] {h['channel']}, {h['published']} ({h['level_tr']}) {h['url']}\n      {h['text'][:200]}")
    if r["missing"]:
        print("Eksik: " + "; ".join(r["missing"]))
    return 0


def register(sub) -> None:
    q = sub.add_parser("yt", help="YouTube arşivinde ara: ask \"soru\" / mentions SYM / index")
    q.add_argument("action", choices=["ask", "mentions", "index"])
    q.add_argument("arg", nargs="?")
    q.add_argument("--channel", help="kanal adı ya da kısaltması")
    q.add_argument("--mode", default="gecmis", choices=["gecmis", "cikarim"], help="gecmis: yalnız alıntı; cikarim: muhtemelen ne düşünür")
    q.add_argument("--days", type=int, default=90, help="mentions: kaç gün geriye")
    q.add_argument("--no-llm", action="store_true", help="yalnız kesitler")
    q.add_argument("--json", action="store_true")
    q.set_defaults(fn=cmd_yt)
    p = sub.add_parser("youtube", help="YouTube kanal takibi: run (topla+özetle) / redo (son günleri yeniden özetle) / list / show ID")
    p.add_argument("action", nargs="?", default="list", choices=["run", "redo", "list", "show"])
    p.add_argument("arg", nargs="?")
    p.add_argument("--days", type=int, default=3)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_youtube)
