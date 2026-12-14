"""A failed token refresh deletes token.json only when Google refused the token.

On 2026-12-07 the nightly transcript job's start removed ~/.config/yanger/token.json, and
every later run failed "Not authenticated": any refresh exception, a network error
included, was read as a revoked token. All files here are in tmp_path; no network.
"""
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError, TransportError

from yanger.auth import YouTubeAuth


def auth_whose_refresh_raises(monkeypatch, tmp_path, error):
    token = tmp_path / "token.json"
    token.write_text("{}")
    creds = MagicMock(valid=False, expired=True, refresh_token="r")
    creds.refresh.side_effect = error
    monkeypatch.setattr("yanger.auth.Credentials.from_authorized_user_file",
                        lambda *a, **k: creds)
    # No client secrets, so a fallen-through OAuth flow stops before opening a browser.
    return YouTubeAuth(client_secrets_file=str(tmp_path / "missing.json"),
                       token_file=str(token)), token


@pytest.mark.parametrize("error", [
    TransportError("Max retries exceeded: Failed to establish a new connection"),
    ConnectionError("network is unreachable"),
    RefreshError("Internal error", retryable=True),
])
def test_transient_refresh_failure_keeps_token(monkeypatch, tmp_path, error):
    auth, token = auth_whose_refresh_raises(monkeypatch, tmp_path, error)
    with pytest.raises(type(error)):
        auth.authenticate()
    assert token.exists()


def test_refused_refresh_token_is_removed(monkeypatch, tmp_path):
    auth, token = auth_whose_refresh_raises(
        monkeypatch, tmp_path,
        RefreshError("invalid_grant: Token has been expired or revoked."))
    with pytest.raises(FileNotFoundError, match="Client secrets file not found"):
        auth.authenticate()
    assert not token.exists()
