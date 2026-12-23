"""CLI: `borsa-radar youtube [run | redo | list | show VIDEO_ID] [--days 3] [--json]` — YouTube takibi (Telegram'a hiçbir şey göndermez)."""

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


def register(sub) -> None:
    p = sub.add_parser("youtube", help="YouTube kanal takibi: run (topla+özetle) / redo (son günleri yeniden özetle) / list / show ID")
    p.add_argument("action", nargs="?", default="list", choices=["run", "redo", "list", "show"])
    p.add_argument("arg", nargs="?")
    p.add_argument("--days", type=int, default=3)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_youtube)
