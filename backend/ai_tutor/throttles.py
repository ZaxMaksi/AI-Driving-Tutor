from __future__ import annotations

from contextlib import contextmanager
import hashlib
import math
import threading
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone
from rest_framework.throttling import UserRateThrottle

from ai_tutor.exceptions import AIRateLimitError
from ai_tutor.models import AIGenerationLog
from ai_tutor.providers import RequestDeadline, get_current_deadline

_cache_cas_lock = threading.Lock()


def _format_cache_timeout(seconds: float) -> int | float:
    """Зберігає дробові секунди для швидких тестів (<1 с) і цілі секунди для production-кешів."""
    if seconds < 1.0:
        return max(0.05, round(float(seconds), 3))
    return max(1, int(math.ceil(seconds)))


def _release_lock_if_owner(key: str, owner_token: str) -> bool:
    """Безпечно звільняє блокування лише якщо його власником досі є поточний запит."""
    with _cache_cas_lock:
        if cache.get(key) == owner_token:
            cache.delete(key)
            return True
        return False


def _refresh_lock_if_owner(key: str, owner_token: str, timeout_seconds: float) -> bool:
    """Продовжує TTL активного блокування (heartbeat), якщо власник не змінився."""
    with _cache_cas_lock:
        if cache.get(key) == owner_token:
            cache.set(key, owner_token, timeout=_format_cache_timeout(timeout_seconds))
            return True
        return False


class AIConsultRateThrottle(UserRateThrottle):
    scope = "ai_consult"


class AIExplainRateThrottle(UserRateThrottle):
    scope = "ai_explain"


class AIGenerateRateThrottle(UserRateThrottle):
    scope = "ai_generate"


class AIBudgetGuard:
    """Контроль добових квот, бюджету токенів, паралельних запитів та повторних відправок."""

    @staticmethod
    def check_daily_budget(user, request_type: str, is_mock: bool = False) -> None:
        """Перевіряє добові ліміти генерацій та токенів на користувача."""
        if not user or not getattr(user, "is_authenticated", False):
            return

        today = timezone.localdate()

        if request_type == AIGenerationLog.RequestType.QUESTION_GENERATION:
            max_gen = int(getattr(settings, "AI_MAX_GENERATIONS_PER_DAY", 20))
            if max_gen > 0:
                gen_count = AIGenerationLog.objects.filter(
                    user=user,
                    request_type=AIGenerationLog.RequestType.QUESTION_GENERATION,
                    is_successful=True,
                    created_at__date=today,
                ).count()
                if gen_count >= max_gen:
                    raise AIRateLimitError(
                        f"Вичерпано добовий ліміт генерації питань ({max_gen} на день). Спробуйте завтра."
                    )

        if not is_mock:
            daily_budget = int(getattr(settings, "AI_DAILY_TOKEN_BUDGET", 250000))
            if daily_budget > 0:
                agg = AIGenerationLog.objects.filter(
                    user=user,
                    is_mock=False,
                    created_at__date=today,
                ).aggregate(
                    p_sum=Sum("prompt_tokens"),
                    c_sum=Sum("completion_tokens"),
                )
                used = int(agg.get("p_sum") or 0) + int(agg.get("c_sum") or 0)
                if used >= daily_budget:
                    raise AIRateLimitError(
                        "Вичерпано добовий ліміт токенів AI-сервісу для вашого облікового запису."
                    )

    @staticmethod
    def _make_fingerprint(user_id: int | None, action: str, payload_key: str) -> str:
        raw = f"{user_id or 'anon'}:{action}:{payload_key}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _resolve_lock_timing(deadline: RequestDeadline | None) -> tuple[float, float]:
        """
        Синхронізує час життя блокування ai_inflight із загальним дедлайном AI-запиту.
        Повертає (initial_lease_seconds, hard_max_lifetime_seconds):
        - короткий lease запобігає «вічним» блокуванням при аварійному завершенні процесу;
        - для тривалих запитів (коли дедлайн + grace більший за lease) heartbeat подовжує TTL,
          але ніколи не довше ніж hard_max_lifetime_seconds.
        """
        active_deadline = deadline or get_current_deadline()
        if active_deadline is not None:
            budget = max(0.05, active_deadline.remaining_seconds())
        else:
            budget = max(0.05, float(getattr(settings, "AI_TIMEOUT_SECONDS", 30.0)))

        grace = max(0.05, float(getattr(settings, "AI_INFLIGHT_GRACE_SECONDS", 5.0)))
        hard_max_lifetime = budget + grace
        configured_lease = max(0.1, float(getattr(settings, "AI_INFLIGHT_LEASE_SECONDS", 30.0)))
        initial_lease = min(configured_lease, hard_max_lifetime)
        return initial_lease, hard_max_lifetime

    @classmethod
    @contextmanager
    def guard_concurrency_and_dedup(
        cls,
        *,
        user,
        action: str,
        payload_key: str,
        dedup_repeat: bool = False,
        deadline: RequestDeadline | None = None,
    ):
        """
        Запобігає одночасному запуску ідентичних AI-операцій одним користувачем:
        - TTL синхронізовано із загальним дедлайном запиту;
        - власність блокування захищена унікальним токеном (завершений із запізненням запит не видалить чужий замок);
        - для запитів, довших за один lease-інтервал, працює керований heartbeat до верхньої межі дедлайну;
        - блокування гарантовано звільняється при успіху або будь-якому винятку.
        """
        user_id = getattr(user, "id", None)
        fp = cls._make_fingerprint(user_id, action, payload_key)
        inflight_key = f"ai_inflight:{fp}"
        dedup_key = f"ai_dedup:{fp}"
        dedup_ttl = int(getattr(settings, "AI_DEDUP_WINDOW_SECONDS", 15))

        lease_seconds, hard_max_lifetime = cls._resolve_lock_timing(deadline)
        owner_token = uuid.uuid4().hex

        with _cache_cas_lock:
            acquired = cache.add(
                inflight_key,
                owner_token,
                timeout=_format_cache_timeout(lease_seconds),
            )
        if not acquired:
            raise AIRateLimitError(
                "Попередній аналогічний запит ще обробляється. Дочекайтеся завершення."
            )

        stop_heartbeat = threading.Event()
        heartbeat_thread: threading.Thread | None = None
        started_at = time.monotonic()

        if hard_max_lifetime > lease_seconds * 1.05:
            refresh_interval = max(0.03, lease_seconds * 0.4)

            def _heartbeat_loop() -> None:
                while not stop_heartbeat.wait(timeout=refresh_interval):
                    elapsed = time.monotonic() - started_at
                    remaining_cap = hard_max_lifetime - elapsed
                    if remaining_cap <= 0:
                        break
                    next_lease = min(lease_seconds, remaining_cap)
                    if not _refresh_lock_if_owner(inflight_key, owner_token, next_lease):
                        break

            heartbeat_thread = threading.Thread(
                target=_heartbeat_loop,
                name=f"ai-inflight-hb-{fp[:8]}",
                daemon=True,
            )
            heartbeat_thread.start()

        try:
            if dedup_repeat and dedup_ttl > 0 and cache.get(dedup_key):
                raise AIRateLimitError(
                    f"Занадто часте повторення того самого запиту. Зачекайте {dedup_ttl} сек."
                )
            yield
            if dedup_repeat and dedup_ttl > 0:
                cache.set(dedup_key, 1, timeout=dedup_ttl)
        finally:
            stop_heartbeat.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=1.0)
            _release_lock_if_owner(inflight_key, owner_token)
