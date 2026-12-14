"""Google Calendar OAuth: no PKCE challenge without a stored verifier; client credentials read from env."""

import importlib
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from app.integrations.google_calendar import GoogleCalendarConnector

REDIRECT_URI = "https://tt.example.com/integrations/google_calendar/callback"


@pytest.fixture
def connector():
    settings = SimpleNamespace(
        get_integration_credentials=lambda provider: {"client_id": "cid", "client_secret": "csecret"}
    )
    with patch("app.models.Settings.get_settings", return_value=settings):
        yield GoogleCalendarConnector(integration=SimpleNamespace(config={}), credentials=None)


def test_authorization_url_has_no_pkce_challenge(connector):
    url = connector.get_authorization_url(REDIRECT_URI, state="st")
    query = parse_qs(urlparse(url).query)
    assert "code_challenge" not in query
    assert query["state"] == ["st"]


def test_config_reads_google_client_from_env(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "env-cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "env-secret")
    import app.config as config_module

    reloaded = importlib.reload(config_module)
    try:
        assert reloaded.Config.GOOGLE_CLIENT_ID == "env-cid"
        assert reloaded.Config.GOOGLE_CLIENT_SECRET == "env-secret"
    finally:
        monkeypatch.delenv("GOOGLE_CLIENT_ID")
        monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
        importlib.reload(config_module)
