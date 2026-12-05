"""Borsa Radar: stock / analyst / US-macro news radar with Telegram alerts."""


def main() -> int:
    import sys
    from . import config, i18n
    from .certs import use_system_certs
    if not (len(sys.argv) > 1 and sys.argv[1] == "serve"):
        i18n.set_lang("tr")   # CLI output is Turkish; the web server decides per request (deferred in background jobs)
    use_system_certs(config.DATA_DIR)   # before any HTTP client reads its CA bundle (Windows only)
    from .cli import main as _main
    return _main()
