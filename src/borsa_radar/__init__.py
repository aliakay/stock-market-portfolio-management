"""Borsa Radar: stock / analyst / US-macro news radar with Telegram alerts."""


def main() -> int:
    from . import config
    from .certs import use_system_certs
    use_system_certs(config.DATA_DIR)   # before any HTTP client reads its CA bundle (Windows only)
    from .cli import main as _main
    return _main()
