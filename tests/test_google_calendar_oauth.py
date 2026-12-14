"""Google Calendar OAuth: no PKCE challenge without a stored verifier; the app config has the Google client."""

from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from app.integrations.google_calendar import GoogleCalendarConnector

pytestmark = [pytest.mark.integration]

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


def test_google_client_is_part_of_the_app_config(app):
    assert {"GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"} <= set(app.config)
