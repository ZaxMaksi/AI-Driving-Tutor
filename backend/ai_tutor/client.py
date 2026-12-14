import logging
import threading

from django.conf import settings
from google import genai

logger = logging.getLogger(__name__)

_client_lock = threading.Lock()
_cached_clients: dict[str, genai.Client] = {}


def get_gemini_client() -> genai.Client:
    """Повертає кешований потокобезпечний клієнт Google GenAI SDK із керованим пулом з'єднань."""
    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        logger.warning("GEMINI_API_KEY не налаштовано в settings або .env файлі.")
    with _client_lock:
        client = _cached_clients.get(api_key)
        if client is None:
            client = genai.Client(api_key=api_key)
            _cached_clients[api_key] = client
        return client


def close_gemini_clients() -> None:
    """Закриває всі кешовані клієнти SDK під час завершення процесу або скидання у тестах."""
    with _client_lock:
        clients = list(_cached_clients.values())
        _cached_clients.clear()
    for client in clients:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
