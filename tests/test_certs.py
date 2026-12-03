import os
import ssl

import certifi
import pytest

from borsa_radar import certs

# Any valid PEM works as the "store" root; use the first cert of certifi's own bundle.
_FAKE_ROOT = certifi.contents().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(certs.sys, "platform", "win32")
    monkeypatch.setattr(certs, "_windows_roots", lambda: [_FAKE_ROOT])
    for v in (*certs.ENV_VARS, "BORSA_RADAR_SYSTEM_CERTS"):
        monkeypatch.setenv(v, "")   # registers the original value so the test restores it
    return monkeypatch


def test_bundle_keeps_certifi_and_adds_store_roots(windows, tmp_path):
    path = certs.use_system_certs(tmp_path)
    assert path == tmp_path / "ca-bundle.pem"
    text = path.read_text(encoding="ascii")
    assert text.startswith(certifi.contents().rstrip()[:200])
    assert certifi.contents().rstrip() in text
    assert text.endswith(_FAKE_ROOT)
    for v in certs.ENV_VARS:
        assert os.environ[v] == str(path)
    ssl.create_default_context(cafile=str(path))   # the result is a loadable bundle


def test_user_chosen_bundle_is_left_alone(windows, tmp_path):
    windows.setenv("REQUESTS_CA_BUNDLE", "C:/corp/ca.pem")
    assert certs.use_system_certs(tmp_path) is None
    assert os.environ["SSL_CERT_FILE"] == ""
    assert not (tmp_path / "ca-bundle.pem").exists()


def test_can_be_switched_off(windows, tmp_path):
    windows.setenv("BORSA_RADAR_SYSTEM_CERTS", "0")
    assert certs.use_system_certs(tmp_path) is None


def test_no_op_off_windows(windows, tmp_path):
    windows.setattr(certs.sys, "platform", "linux")
    assert certs.use_system_certs(tmp_path) is None


def test_no_store_roots_no_change(windows, tmp_path):
    windows.setattr(certs, "_windows_roots", lambda: [])
    assert certs.use_system_certs(tmp_path) is None
    assert os.environ["SSL_CERT_FILE"] == ""


@pytest.mark.skipif(not hasattr(ssl, "enum_certificates"), reason="Windows only")
def test_real_windows_store_has_server_roots():
    roots = certs._windows_roots()
    assert roots and all(r.startswith("-----BEGIN CERTIFICATE-----") for r in roots)
