"""UI language: Turkish (default, the source text) or English.

Text is written in Turkish in the code and templates and passed through `_tr` (Python) or `_` (Jinja):

    _tr("Portföy")                      -> "Portfolio" when the language is English
    _tr("{0} gün önce", n)              -> "{0} days ago" -> "3 days ago"

The Turkish source string is the lookup key; translations live in locales/en.json. A string with no
translation falls back to Turkish, so a missing entry never breaks a page.

Where the language comes from:
  * a web request: the `lang` cookie set by the TR | EN switch (LangMiddleware) is the *viewer* language. The request
    code itself still builds text deferred (below), so a result it computes and stores reads right for every viewer;
    the viewer language is applied where the page / JSON is rendered;
  * the CLI and the tests: Turkish;
  * everything else (scheduler jobs, background threads) runs *deferred*: `_tr` and the number formatters return
    a compact marker (the source text and its values) instead of finished text. Results are stored that way, and
    `render` turns the markers into Turkish or English when they are shown: every page output (Jinja finalize),
    the JSON API, and the edges where text leaves the app (Telegram, LLM prompts) call it. So a card computed by
    the nightly job reads in whichever language the viewer picked.
"""

from __future__ import annotations

import json
import re
import string
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from markupsafe import Markup, escape

LANGS = {"tr": "Türkçe", "en": "English"}
DEFAULT_LANG = "tr"
DEFER = "*"            # no viewer yet: emit markers, render later
COOKIE = "lang"
_LOCALES = Path(__file__).parent / "locales"

_lang: ContextVar[str] = ContextVar("ui_lang", default=DEFER)
_viewer: ContextVar[str | None] = ContextVar("ui_viewer", default=None)   # who deferred text is shown to (web request)

_OPEN, _CLOSE = "\x02", "\x03"
_MARK = re.compile("\x02(.*?)\x03", re.S)


def normalize(code: str | None) -> str:
    code = (code or "").strip().lower()[:2]
    return code if code in LANGS else DEFAULT_LANG


def get_lang() -> str:
    """The display language: 'tr' or 'en' (while deferred: the viewer's language, else 'tr')."""
    code = _lang.get()
    return (_viewer.get() or DEFAULT_LANG) if code == DEFER else code


def set_viewer(code: str | None):
    """Set the viewer language for the current context (text stays deferred until shown); returns a reset token."""
    return _viewer.set(normalize(code))


def reset_viewer(token) -> None:
    _viewer.reset(token)


def set_lang(code: str | None):
    """Set the language for the current context; returns a token for `reset_lang`."""
    return _lang.set(DEFER if code == DEFER else normalize(code))


def reset_lang(token) -> None:
    _lang.reset(token)


@contextmanager
def language(code: str | None):
    token = set_lang(code)
    try:
        yield
    finally:
        reset_lang(token)


def is_en() -> bool:
    return _lang.get() == "en"


def deferred() -> bool:
    return _lang.get() == DEFER


@lru_cache(maxsize=None)
def catalog(code: str) -> dict[str, str]:
    if code == DEFAULT_LANG:
        return {}
    path = _LOCALES / f"{code}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str) and v}


def _lookup(text: str, lang: str) -> str:
    return text if lang == DEFAULT_LANG else catalog(lang).get(text, text)


def label(value, lang: str | None = None):
    """A value that is exactly a known source label (a module-level constant marked with N_) in `lang`.
    Used for values shown as they are and for values inserted into translated text."""
    lang = lang or get_lang()
    if lang == DEFAULT_LANG or not isinstance(value, str) or isinstance(value, Markup) or not value:
        return value
    hit = catalog(lang).get(value)
    if hit is not None:
        return hit
    return _legacy(value, lang) if len(value) > 8 and " " in value and _OPEN not in value else value


# ── text stored as finished Turkish (before deferred text existed) ──────────────────

_FIELD = re.compile(r"\{(\w*)(![rsa])?(:[^{}]*)?\}")
_PAREN = re.compile(r"\(([^()]{3,60})\)")
_NUM = r"[-+−]?[\d.,]+"   # a value with a number format ({0:.2f}) is a number in the stored text
_SYM_HEAD = re.compile(r"([A-Z0-9][A-Z0-9.\-^=]{0,11}): (.+)\Z", re.S)


@lru_cache(maxsize=None)
def _templates(lang: str) -> list:
    """Catalog entries with placeholders, as patterns that find their values in already-filled Turkish text."""
    out = []
    for key, val in catalog(lang).items():
        if "{" not in key or "{{" in key or "{{" in val:
            continue
        try:
            parts = list(string.Formatter().parse(key))
        except ValueError:
            continue
        lits = [lit for lit, *_ in parts if lit]
        anchor = max(lits, key=len, default="")
        if len(anchor.strip()) < 4 or not re.search(r"[^\W\d_]", anchor):
            continue   # e.g. '{0} ({1})': too generic to recognise
        rx, names, pos = "", [], 0
        for lit, field, spec, _conv in parts:
            rx += re.escape(lit)
            if field is not None:
                name = field or str(pos)
                pos += 1
                if name in names:      # the same value twice: a back-reference
                    rx += f"(?P={_grp(name)})"
                else:
                    names.append(name)
                    rx += f"(?P<{_grp(name)}>{_NUM if spec and spec[-1] in 'dfgen%' else '.*?'})"
        out.append((anchor, re.compile(rx + r"\Z", re.S), names, _target(val), sum(len(x) for x in lits)))
    out.sort(key=lambda t: -t[4])   # the most specific text first
    return out


def _grp(name: str) -> str:
    return "f_" + name


def _target(val: str) -> str:
    """'{0:.2f} of {}' -> '{f_0} of {f_1}': values are inserted as the text they were stored as."""
    pos = iter(range(100))
    return _FIELD.sub(lambda m: "{" + _grp(m.group(1) or str(next(pos))) + "}", val)


def _legacy_arg(v: str, lang: str) -> str:
    cat = catalog(lang)
    hit = cat.get(v)
    if hit is not None:
        return hit
    if ", " in v and all(x in cat for x in v.split(", ")):   # a list of labels: 'Sonuçlar, Yönetim değişikliği'
        return ", ".join(cat[x] for x in v.split(", "))
    v = _legacy(v, lang) if len(v) > 8 and " " in v else v
    return _PAREN.sub(lambda m: "(" + catalog(lang).get(m.group(1), m.group(1)) + ")", v)   # 'Name (Yönetim kurulu üyesi)'


@lru_cache(maxsize=50000)
def _legacy(value: str, lang: str) -> str:
    """Translate text that was stored already filled in Turkish, by matching it against the catalog's templates.
    Values keep the formatting they were stored with; text that matches nothing is shown as it is."""
    for anchor, rx, names, en, _ in _templates(lang):
        if anchor not in value:
            continue
        m = rx.match(value)
        if not m:
            continue
        vals = {_grp(n): _legacy_arg(m.group(_grp(n)), lang) for n in names}
        try:
            return en.format(**vals)
        except (IndexError, KeyError, ValueError):
            continue
    m = _SYM_HEAD.match(value)   # 'AAPL: <a label or a sentence>'
    if m:
        rest = _legacy_arg(m.group(2), lang)
        if rest != m.group(2):
            return f"{m.group(1)}: {rest}"
    return value


def _fill(text: str, lang: str, args, kwargs) -> str:
    s = _lookup(text, lang)
    if not (args or kwargs):
        return s
    if lang != DEFAULT_LANG:
        args = [label(a, lang) for a in args]
        kwargs = {k: label(v, lang) for k, v in kwargs.items()}
    try:
        return s.format(*args, **kwargs)
    except (IndexError, KeyError, ValueError):
        return text.format(*args, **kwargs)


def _marker(kind: str, *payload) -> str:
    return _OPEN + json.dumps([kind, *payload], ensure_ascii=False, separators=(",", ":")) + _CLOSE


def _tr(text: str, *args, **kwargs) -> str:
    """Translate Turkish source text into the current language, then fill {placeholders}."""
    lang = _lang.get()
    if lang == DEFER:
        return _marker("t", text, list(args), kwargs) if (args or kwargs) else _marker("t", text)
    return _fill(text, lang, args, kwargs)


def tr_now(text: str, *args, **kwargs) -> str:
    """Finished text in the display language, also while deferred: for text that leaves at once and is not stored
    (a redirect message in a URL, an HTTP error)."""
    return render(_tr(text, *args, **kwargs))


def N_(text: str) -> str:
    """Mark a module-level label for translation without translating it now (it is built once, at import);
    the code that shows it calls _tr(label)."""
    return text


_OPS = {
    "lower": str.lower,
    "lc": lambda s: s[:1].lower() + s[1:] if s and not s[:2].isupper() else s,   # first letter, keeps acronyms
    "uc": lambda s: s[:1].upper() + s[1:],
    "nodot": lambda s: s.rstrip("."),
    "trimz": lambda s: s.rstrip("0").rstrip(",.") if any(c in s for c in ",.") else s,   # 12,5000 -> 12,5 ; 3.0000 -> 3
    "head_lower": lambda s: s.split(" (")[0].lower(),                                    # 'Title (detail)' -> 'title'
    "nozero": lambda s: re.sub(r"[.,]0+$", "", s),                                        # 150,00 -> 150 ; 2.0 -> 2
    "after_colon": lambda s: s.split(": ", 1)[-1],                                        # 'reason: detail' -> 'detail'
}


def text_op(s, op: str):
    """Apply a text edit (lower / lc / uc / nodot) after translation: a deferred marker is edited when rendered."""
    if not isinstance(s, str):
        return s
    if deferred() or has_markers(s):
        return _marker("x", s, op) if deferred() else _OPS[op](render(s))
    return _OPS[op](s)


def html_tr(text: str, *args, **kwargs) -> Markup:
    """Jinja `_`: the translated text is escaped; values that are already HTML (Markup) are kept as they are."""
    lang = get_lang()
    s = _lookup(text, lang)
    args = [a if isinstance(a, Markup) or not isinstance(a, str) else label(render(a, lang), lang) for a in args]
    kwargs = {k: (v if isinstance(v, Markup) or not isinstance(v, str) else label(render(v, lang), lang)) for k, v in kwargs.items()}
    if not (args or kwargs):
        return Markup(escape(s))
    try:
        return Markup(escape(s)).format(*args, **kwargs)
    except (IndexError, KeyError, ValueError):
        return Markup(escape(text)).format(*args, **kwargs)


# ── deferred markers ──────────────────────────────────────

# Option reasons were once stored with every '.' of the marker turned into ',': '{0:,2f}' (never a valid format) with [0,4891] for 0.4891.
_DAMAGED = re.compile(r'\{0:,(\d+f)\}([^"]*",\[-?\d+),(\d)')


def _render_one(payload: str, lang: str) -> str:
    fixed, damaged = _DAMAGED.subn(r"{0:.\1}\2.\3", payload)
    if damaged:
        with language(lang):
            return dec(_render_one(fixed, lang))
    try:
        kind, *rest = json.loads(payload)
    except ValueError:
        return ""
    with language(lang):
        if kind == "t":
            text = rest[0]
            args = [render(a, lang) if isinstance(a, str) else a for a in (rest[1] if len(rest) > 1 else [])]
            kwargs = {k: render(v, lang) if isinstance(v, str) else v for k, v in (rest[2] if len(rest) > 2 else {}).items()}
            return _fill(text, lang, args, kwargs)
        if kind == "n":
            return fmt_num(*rest)
        if kind == "p":
            return fmt_pct(*rest)
        if kind == "b":
            return fmt_big(*rest)
        if kind == "m":
            return fmt_money(*rest)
        if kind == "dy":
            return fmt_day(*rest)
        if kind == "pt":
            return pct_text(render(rest[0], lang))
        if kind == "d":
            return dec(render(rest[0], lang))
        if kind == "x":
            return _OPS.get(rest[1], lambda s: s)(render(rest[0], lang))
    return ""


def show(value):
    """Jinja finalize: every {{ value }} on a page renders deferred markers and translates known labels."""
    if not isinstance(value, str):
        return value
    return label(render(value))


def render(value, lang: str | None = None):
    """Turn deferred markers in a string into text in `lang` (default: the current display language)."""
    if not isinstance(value, str) or _OPEN not in value:
        return value
    lang = lang or get_lang()
    out = _MARK.sub(lambda m: _render_one(m.group(1), lang), value)
    return Markup(out) if isinstance(value, Markup) else out


def render_deep(obj, lang: str | None = None):
    """`render` through dicts / lists / tuples (JSON API responses, LLM payloads)."""
    if isinstance(obj, str):
        return label(render(obj, lang), lang)
    if isinstance(obj, dict):
        return {k: render_deep(v, lang) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(render_deep(v, lang) for v in obj) if isinstance(obj, list) else tuple(render_deep(v, lang) for v in obj)
    return obj


def has_markers(value) -> bool:
    return isinstance(value, str) and _OPEN in value


# ── numbers ───────────────────────────────────────────────

def _isnum(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def fmt_num(v, digits: int = 2, sign: bool = False) -> str:
    """1.234,56 in Turkish, 1,234.56 in English."""
    if not _isnum(v):
        return "—"
    if deferred():
        return _marker("n", v, digits, sign)
    s = f"{v:+,.{digits}f}" if sign else f"{v:,.{digits}f}"
    return s if is_en() else s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_pct(v, digits: int = 1, sign: bool = True) -> str:
    """%+1,5 in Turkish, +1.5% in English."""
    if not _isnum(v):
        return "—"
    if deferred():
        return _marker("p", v, digits, sign)
    s = f"{v:+.{digits}f}" if sign else f"{v:.{digits}f}"
    return s + "%" if is_en() else "%" + s.replace(".", ",")


def fmt_big(v) -> str:
    """Large amounts: 1,23B$ in Turkish, $1.23B in English."""
    if not _isnum(v):
        return "—"
    if deferred():
        return _marker("b", v)
    a = abs(v)
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return f"${fmt_num(v / div, 2)}{suf}" if is_en() else f"{fmt_num(v / div, 2)}{suf}$"
    return f"${v:,.0f}" if is_en() else f"{v:,.0f}$"


def pct_text(v) -> str:
    """A percent sign around an already formatted value: %12 in Turkish, 12% in English."""
    s = "" if v is None else str(v)
    if deferred():
        return _marker("pt", s)
    return f"{s}%" if is_en() else f"%{s}"


def dec(text: str) -> str:
    """Decimal points in already formatted text: '1.5' -> '1,5' in Turkish, unchanged in English."""
    text = text or ""
    if deferred():
        return _marker("d", text)
    text = render(text)
    return text if is_en() else re.sub(r"(?<=\d)\.(?=\d)", ",", text)


def fmt_money(v, digits: int = 2) -> str:
    """'1.234,50 $' in Turkish, '$1,234.50' in English."""
    if not _isnum(v):
        return "—"
    if deferred():
        return _marker("m", v, digits)
    return f"${fmt_num(v, digits)}" if is_en() else f"{fmt_num(v, digits)} $"


MONTHS = {
    "tr": ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"],
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
}
MONTHS_LONG = {
    "tr": ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"],
}
_TR_LOC = ["'ta", "'ta", "'ta", "'da", "'ta", "'da", "'da", "'ta", "'de", "'de", "'da", "'ta"]   # Ocak'ta, Nisan'da …
_TR_ABL = ["'tan", "'tan", "'tan", "'dan", "'tan", "'dan", "'dan", "'tan", "'den", "'den", "'dan", "'tan"]


def month_abbr(month: int) -> str:
    return MONTHS[get_lang()][month - 1]


def fmt_day(day: str, form: str = "short") -> str:
    """An ISO day as '4 Kas' (short), '4 Kasım'da' (loc) or '4 Kasım'dan' (abl); English: '4 Nov' / '4 November'."""
    if not day:
        return ""
    if deferred():
        return _marker("dy", day, form)
    m, d = int(day[5:7]) - 1, int(day[8:10])
    lang = get_lang()
    if form == "short":
        return f"{d} {MONTHS[lang][m]}"
    if lang == "en":
        return f"{d} {MONTHS_LONG['en'][m]}"
    return f"{d} {MONTHS_LONG['tr'][m]}{(_TR_LOC if form == 'loc' else _TR_ABL)[m]}"
