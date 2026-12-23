"""Signal layer: one table where every feature reports "something crossed a threshold".

A signal is identified by (kind, symbol, key) and has a small life cycle:
  new       first time seen, or seen again after it was resolved
  changed   still on, but its severity or the threshold it crossed moved
  ongoing   still on, nothing new
  resolved  the condition ended
`changed_at` moves on new / changed / resolved only, so a reader that remembers when it last looked
(`claude_read_at` cursor) gets each piece of news once. Nothing here pushes to Telegram.

Severity: 0 info · 1 note · 2 watch · 3 important · 4 act today.
Headlines are template sentences built by the server; no model writes them.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import config, db
from .i18n import _tr, render_deep

CURSOR = "claude_read_at"
STATES = ("new", "changed", "ongoing", "resolved")
SOURCE = "radar signals"
MAX_CONTEXT = 25


def now_iso() -> str:
    """Microsecond stamp: two signals written in the same second must still sort against the read cursor."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def color(severity: int | None) -> str:
    return "red" if (severity or 0) >= 3 else "yellow" if severity == 2 else "green"


def emit(kind: str, symbol: str | None, key: str, severity: int, headline: str, *, value: float | None = None,
         threshold: float | None = None, crossed: str | None = None, payload: dict | None = None, as_of: str | None = None) -> str:
    """Record that a condition holds now; returns its state (new / changed / ongoing)."""
    sym, now, severity = (symbol or "").upper(), now_iso(), max(0, min(4, int(severity)))
    with db.tx() as c:
        old = c.execute("SELECT * FROM signals WHERE kind = ? AND symbol = ? AND key = ?", (kind, sym, key)).fetchone()
        if old is None or old["state"] == "resolved":
            state = "new"
        elif old["severity"] != severity or old["crossed"] != crossed:
            state = "changed"
        else:
            state = "ongoing"
        fresh = state != "ongoing"
        c.execute(
            """INSERT INTO signals(kind, symbol, key, severity, state, headline, value, prev_value, threshold, crossed, payload, as_of,
                                   first_seen, last_seen, changed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(kind, symbol, key) DO UPDATE SET severity=excluded.severity, state=excluded.state, headline=excluded.headline,
                 value=excluded.value, prev_value=excluded.prev_value, threshold=excluded.threshold, crossed=excluded.crossed,
                 payload=excluded.payload, as_of=excluded.as_of, first_seen=excluded.first_seen, last_seen=excluded.last_seen,
                 changed_at=excluded.changed_at""",
            (kind, sym, key, severity, state, headline, value, old["value"] if old else None, threshold, crossed,
             json.dumps(payload, ensure_ascii=False, default=str) if payload is not None else None, as_of,
             now if state == "new" else old["first_seen"], now, now if fresh else old["changed_at"]))
    return state


def resolve(kind: str, symbol: str | None, key: str, as_of: str | None = None) -> bool:
    """The condition ended. False when there was nothing open."""
    now = now_iso()
    with db.tx() as c:
        return c.execute("UPDATE signals SET state = 'resolved', last_seen = ?, changed_at = ?, as_of = COALESCE(?, as_of) "
                         "WHERE kind = ? AND symbol = ? AND key = ? AND state != 'resolved'",
                         (now, now, as_of, kind, (symbol or "").upper(), key)).rowcount > 0


def sync(kind: str, found: list[dict], checked: set[tuple[str, str]] | None = None, as_of: str | None = None) -> dict[str, int]:
    """Emit every signal in `found` (kwargs of `emit` without kind) and resolve the open ones that no longer hold.
    checked: the (symbol, key) pairs this run could really evaluate; an open signal outside it stays as it is,
    because missing data is not the same as "the condition ended". None = everything of this kind was checked."""
    out = {s: 0 for s in STATES}
    seen = set()
    for f in found:
        f = {"as_of": as_of} | f
        out[emit(kind, **f)] += 1
        seen.add(((f.get("symbol") or "").upper(), f["key"]))
    done = None if checked is None else {((s or "").upper(), k) for s, k in checked}
    for r in db.query("SELECT symbol, key FROM signals WHERE kind = ? AND state != 'resolved'", (kind,)):
        k = (r["symbol"], r["key"])
        if k not in seen and (done is None or k in done):
            out["resolved"] += resolve(kind, *k, as_of=as_of)
    return out


def drop_symbols(kind: str, keep) -> int:
    """Resolve the open signals of stocks that are no longer followed (e.g. the position was closed)."""
    keep = {s.upper() for s in keep} | {""}
    return sum(resolve(kind, r["symbol"], r["key"]) for r in db.query("SELECT symbol, key FROM signals WHERE kind = ? AND state != 'resolved'", (kind,))
               if r["symbol"] not in keep)


def load(r) -> dict:
    d = dict(r)
    d["symbol"] = d["symbol"] or None
    d["payload"] = db.loads(d["payload"], None)
    d["signal"] = color(d["severity"])
    return render_deep(d)


def read_at() -> str | None:
    return db.get_cursor(CURSOR)


def _since(since: str | None) -> str | None:
    """'last' = the read cursor; otherwise an ISO day or timestamp (UTC)."""
    if since == "last":
        return read_at()
    if not since:
        return None
    d = datetime.fromisoformat(since.replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="microseconds")


def list_(since: str | None = None, min_severity: int = 0, kind: str | None = None, symbol: str | None = None) -> list[dict]:
    """Without `since`: everything open now. With `since`: what became new / changed / resolved after it."""
    where, params = ["severity >= ?"], [min_severity]
    if since is None:
        where.append("state != 'resolved'")
    else:
        start = _since(since)
        if start:
            where.append("changed_at > ?")
            params.append(start)
        else:                      # never read before: everything open is news, old resolutions are not
            where.append("state != 'resolved'")
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if symbol:
        where.append("symbol = ?")
        params.append(symbol.upper())
    return [load(r) for r in db.query(f"SELECT * FROM signals WHERE {' AND '.join(where)} "
                                      "ORDER BY (state = 'resolved'), severity DESC, changed_at DESC, id", params)]


def mark_read(at: str | None = None) -> str:
    at = at or now_iso()
    db.set_cursor(CURSOR, at)
    return at


def report(since: str | None = None, min_severity: int = 0, mark: bool = False) -> dict:
    """What `borsa-radar signals --json` prints. The cursor moves to the moment before the read, so nothing slips between."""
    at, prev = now_iso(), read_at()
    rows = list_(since, 0)
    keep = [r for r in rows if r["severity"] >= min_severity]
    if mark:
        mark_read(at)
    return {"as_of": at, "source": SOURCE, "since": since, "read_at_before": prev, "marked_read": mark, "min_severity": min_severity,
            "count": len(keep), "hidden_below_min_severity": len(rows) - len(keep),
            "counts": {s: sum(r["state"] == s for r in keep) for s in STATES}, "signals": keep}


# ── the common shape of a context block ───────────────────

def changes(kinds: str | tuple[str, ...]) -> list[dict]:
    """Signals of these kinds that moved since Claude last read, short form."""
    kinds = (kinds,) if isinstance(kinds, str) else kinds
    return [{k: r[k] for k in ("state", "severity", "symbol", "key", "headline", "value", "prev_value")}
            for kd in kinds for r in list_("last", kind=kd)]


def block(*, kinds: str | tuple[str, ...] = (), as_of: str | None, source, severity: int, headline: str, metrics,
          next_check: str | None, missing: list | None = None, **extra) -> dict:
    """Every new context block has these fields, so a reader needs to learn one shape only."""
    kinds = (kinds,) if isinstance(kinds, str) else kinds
    crossed = [{k: r[k] for k in ("symbol", "key", "crossed", "value", "threshold", "severity")}
               for kd in kinds for r in list_(kind=kd) if r["crossed"]]
    severity = max([severity] + [c["severity"] for c in crossed])
    return {"as_of": as_of, "source": source, "signal": color(severity), "severity": severity, "headline": headline, "metrics": metrics,
            "changes_since_last": changes(kinds), "thresholds_crossed": crossed, "next_check": next_check, "missing": missing or []} | extra


def next_run(weekdays: tuple[int, ...], hour: int, minute: int, now: datetime | None = None) -> str:
    """Local time of the next scheduled run (0 = Monday)."""
    now = now or datetime.now(config.LOCAL_TZ)
    for i in range(9):
        d = (now + timedelta(days=i)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if d > now and d.weekday() in weekdays:
            return d.isoformat(timespec="minutes")
    return ""


def empty_block(source: str, command: str, next_check: str | None = None) -> dict:
    """The feature has not been computed yet: say so, do not guess."""
    return block(as_of=None, source=source, severity=0, headline=_tr("Henüz hesaplanmadı: borsa-radar {0}", command), metrics={},
                 next_check=next_check, missing=[_tr("ilk hesap")]) | {"signal": None}


def context_block() -> dict:
    rows = list_("last")
    live = [r for r in rows if r["state"] != "resolved"]
    top = max((r["severity"] for r in live), default=0)
    n3 = sum(r["severity"] >= 3 for r in live)
    head = (_tr("Okunmamış {0} sinyal var, {1} tanesi önemli.", len(rows), n3) if rows else _tr("Okunmamış sinyal yok."))
    keys = ("kind", "symbol", "key", "severity", "signal", "state", "headline", "value", "prev_value", "threshold", "crossed", "as_of")
    return {"as_of": now_iso(), "source": SOURCE, "signal": color(top), "severity": top, "headline": head,
            "metrics": {"unread": len(rows), "important": n3, "resolved": len(rows) - len(live), "open_total": len(list_())},
            "changes_since_last": [{k: r[k] for k in keys} for r in rows[:MAX_CONTEXT]],
            "thresholds_crossed": sorted({r["crossed"] for r in live if r["crossed"]}),
            "next_check": None, "missing": [], "read_at": read_at(), "truncated": max(0, len(rows) - MAX_CONTEXT),
            "how_to_mark_read": "borsa-radar signals --since last --json --mark-read"}
