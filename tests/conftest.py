import pytest

from borsa_radar import i18n


@pytest.fixture(autouse=True)
def turkish_text():
    """Tests read finished Turkish text (outside a request the app would emit deferred markers)."""
    with i18n.language("tr"):
        yield
