from pathlib import Path

from borsa_radar.config import _read_env_file


def test_env_file_strips_inline_comments(tmp_path):
    f = tmp_path / "secrets.env"
    f.write_text(
        "# full-line comment\n"
        'SEC_USER_AGENT="Jane Doe jane@example.com"\n'
        "FINNHUB_API_KEY=        # https://finnhub.io  · company news\n"
        "FMP_API_KEY=abc123   # free plan\n"
        "LOCAL_TZ=Europe/Berlin                   # your time zone\n"
        "BORSA_RADAR_URL=http://localhost:8500   # the address used in Telegram links\n"
        "QUOTED_HASH=\"a#b # c\"  # comment\n"
        "NO_SPACE_HASH=abc#def\n",
        encoding="utf-8",
    )
    env = _read_env_file(f)
    assert env["SEC_USER_AGENT"] == "Jane Doe jane@example.com"
    assert env["FINNHUB_API_KEY"] == ""
    assert env["FMP_API_KEY"] == "abc123"
    assert env["LOCAL_TZ"] == "Europe/Berlin"
    assert env["BORSA_RADAR_URL"] == "http://localhost:8500"
    assert env["QUOTED_HASH"] == "a#b # c"
    assert env["NO_SPACE_HASH"] == "abc#def"


def test_shipped_template_parses_cleanly():
    env = _read_env_file(Path(__file__).resolve().parents[1] / ".env.example")
    assert env["LOCAL_TZ"] == "Europe/Berlin"
    assert env["BORSA_RADAR_PORT"] == "8500"
    assert env["FINNHUB_API_KEY"] == ""
    assert not any("#" in v for v in env.values())
