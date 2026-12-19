from unittest.mock import patch

import requests

from loki_middleware.utils.notifications import build_error_message, notify_on_telegram


def test_message_escapes_html():
    msg = build_error_message("prod", "GET", "/x<b>", "<script>alert(1)</script>")
    assert "<script>" not in msg
    assert "&lt;script&gt;" in msg
    assert "/x&lt;b&gt;" in msg


def test_notify_never_raises_and_hides_token(caplog):
    token = "123456:SECRET-TOKEN"
    err = requests.ConnectionError(f"https://api.telegram.org/bot{token}/sendMessage")
    with patch("loki_middleware.utils.notifications.post", side_effect=err):
        assert notify_on_telegram("m", token, "42") is None
    assert "SECRET-TOKEN" not in caplog.text


def test_notify_skipped_without_credentials():
    with patch("loki_middleware.utils.notifications.post") as post:
        assert notify_on_telegram("m", "None", "None") is None
        post.assert_not_called()
