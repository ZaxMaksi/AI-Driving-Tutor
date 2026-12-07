from __future__ import annotations

import hashlib
from contextlib import contextmanager

from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone
from rest_framework.throttling import UserRateThrottle

from ai_tutor.exceptions import AIRateLimitError
from ai_tutor.models import AIGenerationLog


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

        # У mock-режимі квота на зовнішні токени Gemini не витрачається,
        # але ліміт кількості генерацій на добу все одно можна контролювати.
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

    @classmethod
    @contextmanager
    def guard_concurrency_and_dedup(
        cls,
        *,
        user,
        action: str,
        payload_key: str,
        dedup_repeat: bool = False,
    ):
        """
        Запобігає одночасному запуску ідентичних AI-операцій (подвійний клік)
        та (за потреби) повторному створенню дублікатів у межах короткого вікна.
        """
        user_id = getattr(user, "id", None)
        fp = cls._make_fingerprint(user_id, action, payload_key)
        inflight_key = f"ai_inflight:{fp}"
        dedup_key = f"ai_dedup:{fp}"
        dedup_ttl = int(getattr(settings, "AI_DEDUP_WINDOW_SECONDS", 15))

        if not cache.add(inflight_key, 1, timeout=60):
            raise AIRateLimitError(
                "Попередній аналогічний запит ще обробляється. Дочекайтеся завершення."
            )

        try:
            if dedup_repeat and dedup_ttl > 0 and cache.get(dedup_key):
                raise AIRateLimitError(
                    f"Занадто часте повторення того самого запиту. Зачекайте {dedup_ttl} сек."
                )
            yield
            if dedup_repeat and dedup_ttl > 0:
                cache.set(dedup_key, 1, timeout=dedup_ttl)
        finally:
            cache.delete(inflight_key)
