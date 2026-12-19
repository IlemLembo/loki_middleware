import html
import logging
import os
import threading

from requests import Response, post

from .handlers import console_handler

console_logger = logging.getLogger("loki_middleware.notifications")
console_logger.setLevel(logging.INFO)
if console_handler not in console_logger.handlers:
    console_logger.addHandler(console_handler)

MAX_TELEGRAM_MESSAGE = 4000  # Telegram hard limit is 4096 chars


def notify_on_telegram(message: str, bot_token: str, chat_id: str) -> Response | None:
    """Send an HTML message to Telegram.

    Never raises: a notification failure must not break the request being served.
    The bot token is never written to the logs (requests puts the URL, hence the
    token, in its exception messages).
    """
    if not bot_token or bot_token == "None" or not chat_id or chat_id == "None":
        console_logger.warning("Telegram notification skipped: token/chat id missing")
        return None
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message[:MAX_TELEGRAM_MESSAGE],
        "parse_mode": "HTML",
    }
    try:
        return post(url, data=payload, timeout=5)
    except Exception as e:  # noqa: BLE001
        console_logger.error(
            "Erreur lors de l'envoi de la notification Telegram: %s",
            str(e).replace(bot_token, "<redacted>"),
        )
        return None


def build_error_message(environment: str, method: str, path: str, error: str) -> str:
    """Build the Telegram HTML alert, escaping every untrusted value."""
    env, route, err = (
        html.escape(str(environment)),
        html.escape(f"{method} {path}"),
        html.escape(str(error)[:2000]),
    )
    return (
        f'<b>ENVIRONNEMENT :</b> <pre language="text">{env}</pre>'
        f'<b>MODULE:</b> <pre language="text">{route}</pre>'
        f'<b>FONCTIONNALITE :</b> <pre language="text">{route}</pre>'
        f'<b>DETAILS :</b> Internal server error : <pre language="error">{err}</pre>'
    )


def notify_error_async(method: str, path: str, error: object) -> None:
    """Fire-and-forget Telegram alert if ENABLE_TELEGRAM_NOTIFICATION=true."""
    if os.getenv("ENABLE_TELEGRAM_NOTIFICATION", "false").lower() != "true":
        return
    message = build_error_message(
        os.getenv("LOKI_ENVIRONMENT", "unknown"), method, path, str(error)
    )
    threading.Thread(
        target=notify_on_telegram,
        kwargs={
            "message": message,
            "bot_token": os.getenv("TELEGRAM_BOT_TOKEN", ""),
            "chat_id": os.getenv("TELEGRAM_CHAT_ID", ""),
        },
        daemon=True,
    ).start()
