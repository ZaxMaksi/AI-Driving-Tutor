from __future__ import annotations

import atexit
import contextvars
from contextlib import contextmanager
import hashlib
import inspect
import json
import logging
import math
import random
import re
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from google.genai import types

from ai_tutor.client import close_gemini_clients, get_gemini_client
from ai_tutor.exceptions import (
    AIInvalidResponseError,
    AIProviderUnavailableError,
    AIRateLimitError,
    AISafetyBlockedError,
    AITimeoutError,
)

logger = logging.getLogger(__name__)


@dataclass
class AIResult:
    """Результат виклику текстової або структурованої AI-моделі."""

    text: str
    prompt_tokens: int
    completion_tokens: int
    model_name: str
    provider: str
    is_mock: bool
    finish_reason: str = "STOP"


@dataclass
class EmbeddingResult:
    """Результат генерації векторних представлень."""

    vectors: list[list[float]]
    model_name: str
    provider: str
    is_mock: bool
    dim: int


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [v / norm for v in vec]


def _is_sdk_timeout_exception(exc: Exception) -> bool:
    if isinstance(exc, (AITimeoutError, FuturesTimeoutError, TimeoutError)):
        return True
    type_name = type(exc).__name__.lower()
    if "timeout" in type_name:
        return True
    for base in type(exc).__mro__:
        if "timeout" in base.__name__.lower():
            return True
    return False


def _is_sdk_transport_exception(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, OSError)):
        return True
    for base in type(exc).__mro__:
        bname = base.__name__.lower()
        if bname in {"transporterror", "connecterror", "networkerror", "protocolerror"}:
            return True
    return False


def _is_transient_error(exc: Exception) -> bool:
    """Визначає, чи є помилка тимчасовою (вартою обмеженого retry або fallback на іншу модель)."""
    if _is_sdk_timeout_exception(exc) or _is_sdk_transport_exception(exc):
        return True
    type_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    non_retryable_markers = (
        "api_key_invalid",
        "invalid api key",
        "permission_denied",
        "invalid_argument",
        "400",
        "401",
        "403",
        "404",
    )
    if any(m in msg for m in non_retryable_markers):
        return False
    if type_name == "servererror":
        return True
    transient_markers = (
        "timeout",
        "timed out",
        "temporarily unavailable",
        "connection reset",
        "connection aborted",
        "500",
        "502",
        "503",
        "504",
        "429",
        "resource_exhausted",
        "rate limit",
        "unavailable",
        "overloaded",
        "high demand",
    )
    return any(m in msg for m in transient_markers)


def _classify_provider_error(exc: Exception) -> Exception:
    """Мапить виняток SDK на типізовану помилку сервісного шару без витоку секретів."""
    if isinstance(
        exc,
        (
            AIProviderUnavailableError,
            AITimeoutError,
            AIRateLimitError,
            AISafetyBlockedError,
            AIInvalidResponseError,
        ),
    ):
        return exc
    if _is_sdk_timeout_exception(exc):
        return AITimeoutError()
    if _is_sdk_transport_exception(exc):
        return AIProviderUnavailableError("Зовнішній сервіс ШІ тимчасово недоступний.")
    type_name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if "429" in msg or "resource_exhausted" in msg or "quota" in msg or "rate" in msg:
        return AIRateLimitError("Перевищено квоту або частоту запитів до зовнішнього AI-провайдера.")
    if "timeout" in msg or "timed out" in msg or "deadline" in msg:
        return AITimeoutError()
    if "safety" in msg or "blocked" in msg:
        return AISafetyBlockedError()
    if (
        type_name == "servererror"
        or "503" in msg
        or "502" in msg
        or "504" in msg
        or "unavailable" in msg
        or "high demand" in msg
        or "overloaded" in msg
    ):
        return AIProviderUnavailableError("Зовнішній сервіс ШІ тимчасово перевантажений або недоступний.")
    logger.warning("Unclassified provider exception (%s): %s", type(exc).__name__, str(exc)[:300])
    return AIProviderUnavailableError("Зовнішній сервіс ШІ тимчасово недоступний.")


class BoundedAIExecutor:
    """
    Керований пул потоків для зовнішніх AI-викликів із жорстким обмеженням паралелізму.
    На відміну від створення ThreadPoolExecutor на кожну спробу:
    - використовує єдиний пул із контрольованим життєвим циклом;
    - обмежує реальну кількість одночасно зайнятих потоків семафором (слот звільняється ЛИШЕ
      після фактичного завершення робочого потоку, а не після Future.cancel());
    - миттєво відхиляє надлишкові запити при вичерпанні слотів без накопичення завислих потоків.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._slots: threading.BoundedSemaphore | None = None
        self._configured_workers: int = 0
        self._in_flight: int = 0

    def _desired_max_workers(self) -> int:
        return max(1, int(getattr(settings, "AI_EXECUTOR_MAX_WORKERS", 16)))

    def _ensure_pool(self) -> tuple[ThreadPoolExecutor, threading.BoundedSemaphore, int]:
        desired = self._desired_max_workers()
        old_executor: ThreadPoolExecutor | None = None
        with self._lock:
            if self._executor is None or (self._configured_workers != desired and self._in_flight == 0):
                old_executor = self._executor
                self._executor = ThreadPoolExecutor(
                    max_workers=desired,
                    thread_name_prefix="ai-tutor-worker",
                )
                self._slots = threading.BoundedSemaphore(desired)
                self._configured_workers = desired
            assert self._executor is not None and self._slots is not None
            pool, slots, workers = self._executor, self._slots, self._configured_workers

        if old_executor is not None:
            old_executor.shutdown(wait=False, cancel_futures=True)
        return pool, slots, workers

    @property
    def active_workers(self) -> int:
        with self._lock:
            return self._in_flight

    @property
    def max_workers(self) -> int:
        with self._lock:
            return self._configured_workers or self._desired_max_workers()

    def run(
        self,
        fn,
        *,
        timeout_seconds: float,
        slot_acquire_timeout: float | None = None,
    ):
        effective_timeout = max(0.005, float(timeout_seconds))
        pool, slots, _ = self._ensure_pool()

        configured_acquire = float(
            slot_acquire_timeout
            if slot_acquire_timeout is not None
            else getattr(settings, "AI_EXECUTOR_SLOT_ACQUIRE_TIMEOUT_SECONDS", 0.5)
        )
        acquire_budget = min(effective_timeout, max(0.005, configured_acquire))

        acquire_started = time.monotonic()
        if not slots.acquire(timeout=acquire_budget):
            if acquire_budget >= effective_timeout:
                raise AITimeoutError("Перевищено час очікування виконання AI-запиту.")
            raise AIProviderUnavailableError(
                "Сервіс ШІ тимчасово перевантажений паралельними запитами. Спробуйте пізніше."
            )

        with self._lock:
            self._in_flight += 1

        def _worker():
            try:
                return fn()
            finally:
                with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
                slots.release()

        try:
            future = pool.submit(_worker)
        except Exception:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
            slots.release()
            raise

        remaining_timeout = max(0.001, effective_timeout - (time.monotonic() - acquire_started))
        try:
            return future.result(timeout=remaining_timeout)
        except FuturesTimeoutError as exc:
            # Якщо завдання ще не встигло стартувати і реально скасувалося в черзі — звільняємо слот тут;
            # якщо ж потік уже виконується (cancel() == False), слот утримується до фактичного виходу з _worker.
            if future.cancel():
                with self._lock:
                    self._in_flight = max(0, self._in_flight - 1)
                slots.release()
            raise AITimeoutError() from exc

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            executor = self._executor
            self._executor = None
            self._slots = None
            self._configured_workers = 0
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)


_ai_executor = BoundedAIExecutor()
atexit.register(_ai_executor.shutdown, False)
atexit.register(close_gemini_clients)


def get_ai_executor() -> BoundedAIExecutor:
    return _ai_executor


@dataclass
class RequestDeadline:
    """
    Єдиний бюджет часу на весь користувацький AI-запит (основна модель, retry,
    резервні моделі, embeddings та додаткова верифікація).
    """

    total_budget_seconds: float
    started_at: float = field(default_factory=time.monotonic)
    min_attempt_seconds: float = 0.15
    per_attempt_cap_seconds: float | None = None

    @classmethod
    def start(
        cls,
        timeout_seconds: float | None = None,
        *,
        min_attempt_seconds: float | None = None,
        per_attempt_cap_seconds: float | None = None,
    ) -> "RequestDeadline":
        raw_budget = float(
            timeout_seconds
            if timeout_seconds is not None
            else getattr(settings, "AI_TIMEOUT_SECONDS", 30.0)
        )
        budget = max(0.02, raw_budget)
        configured_min = float(
            min_attempt_seconds
            if min_attempt_seconds is not None
            else getattr(settings, "AI_MIN_ATTEMPT_BUDGET_SECONDS", 0.2)
        )
        effective_min = max(0.015, min(configured_min, budget * 0.25))
        cap = (
            per_attempt_cap_seconds
            if per_attempt_cap_seconds is not None
            else getattr(settings, "AI_PER_ATTEMPT_TIMEOUT_SECONDS", None)
        )
        effective_cap = float(cap) if cap and float(cap) > 0 else None
        return cls(
            total_budget_seconds=budget,
            started_at=time.monotonic(),
            min_attempt_seconds=effective_min,
            per_attempt_cap_seconds=effective_cap,
        )

    @property
    def deadline_at(self) -> float:
        return self.started_at + self.total_budget_seconds

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def elapsed_ms(self) -> int:
        return int(self.elapsed_seconds() * 1000)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_at - time.monotonic())

    def has_time_for_attempt(self) -> bool:
        return self.remaining_seconds() >= self.min_attempt_seconds

    def allocate_attempt_timeout(self, upper_bound: float | None = None) -> float:
        rem = self.remaining_seconds()
        if rem < self.min_attempt_seconds:
            raise AITimeoutError(
                f"Перевищено загальний час очікування відповіді ШІ ({self.total_budget_seconds:.1f} с)."
            )
        allocated = rem
        if self.per_attempt_cap_seconds is not None:
            allocated = min(allocated, self.per_attempt_cap_seconds)
        if upper_bound is not None and upper_bound > 0:
            allocated = min(allocated, float(upper_bound))
        return max(0.005, allocated)


_current_deadline_var: contextvars.ContextVar[RequestDeadline | None] = contextvars.ContextVar(
    "ai_request_deadline", default=None
)


def get_current_deadline() -> RequestDeadline | None:
    return _current_deadline_var.get()


@contextmanager
def bind_request_deadline(timeout_seconds: float | None = None):
    """
    Прив'язує спільний RequestDeadline до поточного користувацького AI-запиту.
    Вкладені виклики (embeddings, генерація, додаткова AI-верифікація, fallback)
    автоматично розділяють один і той самий залишок бюджету часу.
    """
    existing = _current_deadline_var.get()
    if existing is not None:
        yield existing
        return

    deadline = RequestDeadline.start(timeout_seconds=timeout_seconds)
    token = _current_deadline_var.set(deadline)
    try:
        yield deadline
    finally:
        _current_deadline_var.reset(token)


def _invoke_attempt_callable(fn, attempt_timeout: float):
    try:
        sig = inspect.signature(fn)
        accepts_arg = any(
            p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
            for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_arg = False
    if accepts_arg:
        return fn(attempt_timeout)
    return fn()


def _execute_with_timeout_and_retries(
    fn,
    timeout_seconds: float,
    max_retries: int,
    allow_retry: bool = True,
    deadline: RequestDeadline | None = None,
):
    """
    Виконує зовнішній виклик через керований пул у межах спільного RequestDeadline.
    Перед кожною спробою та перед backoff-паузою перевіряє залишок часу.
    """
    active_deadline = deadline or get_current_deadline() or RequestDeadline.start(timeout_seconds)
    attempts = (max_retries + 1) if allow_retry else 1
    last_exc: Exception | None = None

    for attempt in range(attempts):
        attempt_timeout = active_deadline.allocate_attempt_timeout(upper_bound=timeout_seconds)
        try:
            return _ai_executor.run(
                lambda t=attempt_timeout: _invoke_attempt_callable(fn, t),
                timeout_seconds=attempt_timeout,
            )
        except AITimeoutError as exc:
            last_exc = exc
            if not active_deadline.has_time_for_attempt():
                raise AITimeoutError(
                    f"Перевищено загальний час очікування відповіді ШІ ({active_deadline.total_budget_seconds:.1f} с)."
                ) from exc
            is_retryable = allow_retry and attempt < attempts - 1
            if not is_retryable:
                raise
        except Exception as exc:
            last_exc = exc
            if not allow_retry or attempt >= attempts - 1 or not _is_transient_error(exc):
                if not active_deadline.has_time_for_attempt() and _is_sdk_timeout_exception(exc):
                    raise AITimeoutError(
                        f"Перевищено загальний час очікування відповіді ШІ ({active_deadline.total_budget_seconds:.1f} с)."
                    ) from exc
                raise _classify_provider_error(exc) from exc

        delay = min(4.0, (0.5 * (2**attempt)) + random.uniform(0.05, 0.35))
        if active_deadline.remaining_seconds() - delay < active_deadline.min_attempt_seconds:
            if isinstance(last_exc, AITimeoutError) or not active_deadline.has_time_for_attempt():
                raise AITimeoutError(
                    f"Перевищено загальний час очікування відповіді ШІ ({active_deadline.total_budget_seconds:.1f} с)."
                )
            raise _classify_provider_error(last_exc)
        time.sleep(delay)

    assert last_exc is not None
    raise _classify_provider_error(last_exc)


class BaseAIProvider(ABC):
    """Абстракція AI-провайдера для генерації відповідей та структурованих тестів."""

    provider_name: str = "base"
    is_mock: bool = False

    @abstractmethod
    def generate_text(
        self,
        *,
        system_instruction: str,
        prompt: str,
        temperature: float = 0.3,
        max_output_tokens: int = 1200,
        contents_parts: list[str] | None = None,
    ) -> AIResult:
        pass

    @abstractmethod
    def generate_structured(
        self,
        *,
        system_instruction: str,
        prompt: str,
        response_schema: Any,
        temperature: float = 0.2,
        allow_retry: bool = True,
        contents_parts: list[str] | None = None,
    ) -> AIResult:
        pass


class BaseEmbeddingProvider(ABC):
    """Абстракція провайдера векторних представлень (embeddings)."""

    provider_name: str = "base"
    is_mock: bool = False
    model_name: str = "base-embedding"
    dim: int = 768

    @abstractmethod
    def embed_texts(self, texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> EmbeddingResult:
        pass


class GeminiAIProvider(BaseAIProvider):
    """Реальний провайдер Google Gemini через google-genai SDK з fallback між моделями."""

    provider_name = "gemini"
    is_mock = False

    def __init__(self, model_name: str | None = None, fallback_models: list[str] | None = None):
        self.model_name = model_name or getattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")
        configured_fallbacks = (
            fallback_models
            if fallback_models is not None
            else getattr(settings, "GEMINI_FALLBACK_MODELS", ["gemini-3.5-flash", "gemini-3.6-flash"])
        )
        self.fallback_models = [m for m in configured_fallbacks if m and m != self.model_name]
        self.timeout_seconds = float(getattr(settings, "AI_TIMEOUT_SECONDS", 30.0))
        self.max_retries = int(getattr(settings, "AI_MAX_RETRIES", 2))

    def _extract_result(self, response: Any, model_name: str | None = None) -> AIResult:
        if response is None:
            raise AIInvalidResponseError("Модель повернула порожній об'єкт відповіді.", log_status="empty_response")

        finish_reason = "STOP"
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            raw_reason = getattr(candidates[0], "finish_reason", None)
            if raw_reason is not None:
                finish_reason = str(raw_reason).split(".")[-1].upper()
                if finish_reason in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}:
                    raise AISafetyBlockedError(
                        f"Відповідь моделі заблоковано фільтром безпеки ({finish_reason})."
                    )

        prompt_feedback = getattr(response, "prompt_feedback", None)
        if prompt_feedback and getattr(prompt_feedback, "block_reason", None):
            raise AISafetyBlockedError("Запит заблоковано фільтром безпеки моделі.")

        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        completion_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)

        text = getattr(response, "text", None)
        if text is None or not str(text).strip():
            log_stat = "empty_response"
            raise AIInvalidResponseError(
                "Модель повернула порожню текстову відповідь.",
                log_status=log_stat,
            )

        return AIResult(
            text=str(text).strip(),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_name=model_name or self.model_name,
            provider=self.provider_name,
            is_mock=False,
            finish_reason=finish_reason,
        )

    def _call_with_fallback(self, build_call_fn, *, allow_retry: bool) -> AIResult:
        """
        Виконує виклик основної моделі, а при її перевантаженні (503/429/timeout)
        перемикається на резервні моделі СТРОГО в межах єдиного загального дедлайну запиту.
        """
        candidate_models = [self.model_name, *self.fallback_models]
        last_exc: Exception | None = None

        with bind_request_deadline(self.timeout_seconds) as deadline:
            for idx, candidate in enumerate(candidate_models):
                if not deadline.has_time_for_attempt():
                    raise AITimeoutError(
                        f"Перевищено загальний час очікування відповіді ШІ ({deadline.total_budget_seconds:.1f} с)."
                    )
                is_primary = idx == 0
                retries = (
                    (min(self.max_retries, 1) if self.fallback_models else self.max_retries)
                    if is_primary
                    else 0
                )
                try:
                    response = _execute_with_timeout_and_retries(
                        lambda attempt_timeout, m=candidate: build_call_fn(m, attempt_timeout),
                        timeout_seconds=self.timeout_seconds,
                        max_retries=retries,
                        allow_retry=allow_retry and is_primary,
                        deadline=deadline,
                    )
                    return self._extract_result(response, model_name=candidate)
                except (AIProviderUnavailableError, AITimeoutError, AIRateLimitError) as exc:
                    last_exc = exc
                    if idx < len(candidate_models) - 1:
                        if not deadline.has_time_for_attempt():
                            raise AITimeoutError(
                                f"Перевищено загальний час очікування відповіді ШІ ({deadline.total_budget_seconds:.1f} с)."
                            ) from exc
                        logger.warning(
                            "Gemini model '%s' failed (%s); falling back to '%s' (remaining=%.2fs).",
                            candidate,
                            type(exc).__name__,
                            candidate_models[idx + 1],
                            deadline.remaining_seconds(),
                        )
                        continue
                    raise

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _build_sdk_contents(prompt: str, contents_parts: list[str] | None) -> Any:
        if contents_parts and len(contents_parts) > 1:
            return [
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=part) for part in contents_parts],
                )
            ]
        return prompt

    def generate_text(
        self,
        *,
        system_instruction: str,
        prompt: str,
        temperature: float = 0.3,
        max_output_tokens: int = 1200,
        contents_parts: list[str] | None = None,
    ) -> AIResult:
        sdk_contents = self._build_sdk_contents(prompt, contents_parts)

        def _build_call(model_name: str, attempt_timeout: float):
            client = get_gemini_client()
            timeout_ms = max(1, int(math.ceil(attempt_timeout * 1000)))
            return client.models.generate_content(
                model=model_name,
                contents=sdk_contents,
                config={
                    "system_instruction": system_instruction,
                    "temperature": temperature,
                    "max_output_tokens": max_output_tokens,
                    "http_options": types.HttpOptions(
                        timeout=timeout_ms,
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                },
            )

        return self._call_with_fallback(_build_call, allow_retry=True)

    def generate_structured(
        self,
        *,
        system_instruction: str,
        prompt: str,
        response_schema: Any,
        temperature: float = 0.2,
        allow_retry: bool = False,
        contents_parts: list[str] | None = None,
    ) -> AIResult:
        sdk_contents = self._build_sdk_contents(prompt, contents_parts)

        def _build_call(model_name: str, attempt_timeout: float):
            client = get_gemini_client()
            timeout_ms = max(1, int(math.ceil(attempt_timeout * 1000)))
            return client.models.generate_content(
                model=model_name,
                contents=sdk_contents,
                config={
                    "system_instruction": system_instruction,
                    "response_mime_type": "application/json",
                    "response_schema": response_schema,
                    "temperature": temperature,
                    "http_options": types.HttpOptions(
                        timeout=timeout_ms,
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                },
            )

        return self._call_with_fallback(_build_call, allow_retry=allow_retry)


class GeminiEmbeddingProvider(BaseEmbeddingProvider):
    """Провайдер embeddings через Google Gemini (`gemini-embedding-001`)."""

    provider_name = "gemini"
    is_mock = False

    def __init__(self, model_name: str | None = None, dim: int | None = None):
        self.model_name = model_name or getattr(settings, "GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")
        self.dim = int(dim or getattr(settings, "GEMINI_EMBEDDING_DIM", 768))
        self.timeout_seconds = float(getattr(settings, "AI_EMBEDDING_TIMEOUT_SECONDS", 15.0))
        self.max_retries = int(getattr(settings, "AI_MAX_RETRIES", 2))

    def embed_texts(self, texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> EmbeddingResult:
        if not texts:
            return EmbeddingResult([], self.model_name, self.provider_name, False, self.dim)

        def _call(attempt_timeout: float):
            client = get_gemini_client()
            timeout_ms = max(1, int(math.ceil(attempt_timeout * 1000)))
            return client.models.embed_content(
                model=self.model_name,
                contents=texts,
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=self.dim,
                    http_options=types.HttpOptions(
                        timeout=timeout_ms,
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                ),
            )

        with bind_request_deadline(self.timeout_seconds) as deadline:
            response = _execute_with_timeout_and_retries(
                _call,
                timeout_seconds=self.timeout_seconds,
                max_retries=self.max_retries,
                allow_retry=True,
                deadline=deadline,
            )
        embeddings = getattr(response, "embeddings", None) or []
        if len(embeddings) != len(texts):
            raise AIInvalidResponseError("Кількість отриманих embeddings не відповідає запиту.")

        vectors = [_l2_normalize(list(emb.values)) for emb in embeddings]
        return EmbeddingResult(
            vectors=vectors,
            model_name=self.model_name,
            provider=self.provider_name,
            is_mock=False,
            dim=self.dim,
        )


class MockEmbeddingProvider(BaseEmbeddingProvider):
    """
    Детермінований офлайн embedding-провайдер для тестів та локальної розробки без API-ключа.
    Проєктує українські слова, основи та символьні n-грами у 768-вимірний нормалізований вектор.
    """

    provider_name = "mock"
    is_mock = True

    def __init__(self, dim: int | None = None):
        self.dim = int(dim or getattr(settings, "GEMINI_EMBEDDING_DIM", 768))
        self.model_name = "mock-hash-uk-v1"

    @staticmethod
    def _features(text: str) -> list[tuple[str, float]]:
        norm = text.lower().replace("’", "'").replace("`", "'")
        tokens = re.findall(r"[а-яіїєґa-z0-9]+(?:\.[0-9]+)*", norm)
        feats: list[tuple[str, float]] = []
        for tok in tokens:
            if re.match(r"^\d+(?:\.\d+)+$", tok):
                feats.append((f"code:{tok}", 4.0))
            elif len(tok) >= 3:
                feats.append((f"w:{tok}", 2.0))
                if len(tok) >= 5:
                    feats.append((f"stem:{tok[:5]}", 1.8))
                for i in range(len(tok) - 2):
                    feats.append((f"g3:{tok[i:i+3]}", 0.6))
        return feats

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        for feat, weight in self._features(text):
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            h = int.from_bytes(digest, "little")
            idx = h % self.dim
            sign = 1.0 if ((h >> 32) & 1) == 0 else -1.0
            vec[idx] += sign * weight
        return _l2_normalize(vec)

    def embed_texts(self, texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> EmbeddingResult:
        vectors = [self._embed_one(t) for t in texts]
        return EmbeddingResult(
            vectors=vectors,
            model_name=self.model_name,
            provider=self.provider_name,
            is_mock=True,
            dim=self.dim,
        )


class MockAIProvider(BaseAIProvider):
    """
    Детермінований офлайн AI-провайдер для локального запуску та тестів без GEMINI_API_KEY.
    Явно позначає mock-режим та спирається виключно на передані фрагменти нормативного контексту.
    """

    provider_name = "mock"
    is_mock = True
    model_name = "mock-pdr-tutor-v1"

    @staticmethod
    def _extract_context_block(prompt: str) -> str:
        m = re.search(
            r"<NORMATIVE_CONTEXT_DATA>(.*?)</NORMATIVE_CONTEXT_DATA>",
            prompt,
            re.S,
        )
        return m.group(1).strip() if m else ""

    @staticmethod
    def _extract_codes(context: str) -> list[str]:
        return list(dict.fromkeys(re.findall(r"Пункт\s+(\d+(?:\.\d+)*)", context)))

    @classmethod
    def _extract_primary_citation_phrase(cls, context: str, prompt: str) -> str:
        from ai_tutor.context_builder import expand_provision_code_token, extract_chunk_provision_codes

        first_block = re.split(r"\n\n(?:--- Фрагмент #2|\[RAG-фрагмент)", context, maxsplit=1)[0]
        pt_codes = cls._extract_codes(first_block)
        if pt_codes:
            return f"п. {pt_codes[0]}"

        sec_m = re.search(r"Розділ\s+(\d+)", first_block)
        sec_num = int(sec_m.group(1)) if sec_m else None
        linked_m = re.search(r"\[Прив'язана норма:\s*([^\]]+)\]", first_block)
        raw_code_m = re.search(r"Код:\s*([^\s|\]]+)", first_block)
        prov_code = (linked_m.group(1) if linked_m else (raw_code_m.group(1) if raw_code_m else "")).strip()

        prov_type = "road_sign" if sec_num == 33 else "road_marking" if sec_num == 34 else "section_rule"
        _, signs, marks = extract_chunk_provision_codes(prov_type, prov_code, first_block, sec_num)
        if linked_m:
            expanded_linked = expand_provision_code_token(linked_m.group(1))
            if sec_num == 33:
                signs = list(dict.fromkeys([*expanded_linked, *signs]))
            elif sec_num == 34:
                marks = list(dict.fromkeys([*expanded_linked, *marks]))

        # Віддаємо перевагу коду з першого фрагмента, який прямо згадано у питанні
        non_ctx_prompt = re.sub(
            r"<NORMATIVE_CONTEXT_DATA>.*?</NORMATIVE_CONTEXT_DATA>", "", prompt, flags=re.S
        )
        if signs:
            chosen = next((c for c in signs if c in non_ctx_prompt), signs[0])
            return f"дорожнім знаком {chosen}"
        if marks:
            chosen = next((c for c in marks if c in non_ctx_prompt), marks[0])
            return f"дорожньою розміткою {chosen}"

        all_pts = cls._extract_codes(context)
        if all_pts:
            return f"п. {all_pts[0]}"
        return ""

    def generate_text(
        self,
        *,
        system_instruction: str,
        prompt: str,
        temperature: float = 0.3,
        max_output_tokens: int = 1200,
        contents_parts: list[str] | None = None,
    ) -> AIResult:
        context = self._extract_context_block(prompt)
        primary_cite = self._extract_primary_citation_phrase(context, prompt)
        lines = [ln.strip() for ln in context.splitlines() if ln.strip() and not ln.startswith("[Розділ")]
        snippet = " ".join(lines[:3])[:450]

        if not context or not primary_cite:
            answer = (
                "[Mock-режим] У доступному нормативному контексті ПДР немає достатньої нормативної підстави "
                "для відповіді."
            )
        elif "ПОМИЛК" in prompt.upper() or "<MISTAKE_ANALYSIS>" in prompt:
            answer = (
                f"[Mock-режим] Пояснення сформовано згідно з {primary_cite} ПДР України.\n\n"
                f"Нормативне обґрунтування: {snippet}\n\n"
                "Зверніть увагу на точні вимоги зазначеного положення Правил дорожнього руху України."
            )
        else:
            answer = (
                f"[Mock-режим] Згідно з {primary_cite} ПДР України:\n\n"
                f"{snippet}\n\n"
                "Примітка: це детермінована демонстраційна відповідь локального mock-провайдера без виклику Gemini API."
            )

        return AIResult(
            text=answer,
            prompt_tokens=max(1, len(prompt) // 4),
            completion_tokens=max(1, len(answer) // 4),
            model_name=self.model_name,
            provider=self.provider_name,
            is_mock=True,
        )

    def generate_structured(
        self,
        *,
        system_instruction: str,
        prompt: str,
        response_schema: Any,
        temperature: float = 0.2,
        allow_retry: bool = True,
        contents_parts: list[str] | None = None,
    ) -> AIResult:
        context = self._extract_context_block(prompt)
        codes = self._extract_codes(context)
        # Якщо це запит семантичної верифікації
        if "VERIFICATION_TASK" in prompt or "is_supported" in str(getattr(response_schema, "model_fields", {})):
            payload = {
                "is_supported": bool(codes or context),
                "reason": "[Mock-режим] Підтверджено детермінованою перевіркою контексту.",
            }
            raw = json.dumps(payload, ensure_ascii=False)
            return AIResult(
                text=raw,
                prompt_tokens=max(1, len(prompt) // 4),
                completion_tokens=max(1, len(raw) // 4),
                model_name=self.model_name,
                provider=self.provider_name,
                is_mock=True,
            )

        point_num = codes[0] if codes else ""
        # Беремо змістовний рядок саме обраного пункту ПДР без заголовка розділу та редакційних приміток
        point_prefix = f"Пункт {point_num}:" if point_num else ""
        matched_line = ""
        if point_prefix:
            for ln in context.splitlines():
                stripped = ln.strip()
                if stripped.startswith(point_prefix):
                    matched_line = stripped[len(point_prefix) :].strip()
                    break
        if not matched_line:
            rule_lines = [
                ln.strip()
                for ln in context.splitlines()
                if ln.strip()
                and not ln.startswith("[Розділ")
                and not ln.startswith("Розділ ")
                and not ln.startswith("{")
            ]
            matched_line = rule_lines[0] if rule_lines else ""
        fact = matched_line[:220] if matched_line else "Водій зобов'язаний дотримуватися вимог ПДР України."

        payload = {
            "text": f"[Mock-режим] Яке правило встановлює пункт {point_num} ПДР України щодо наведеної дорожньої норми?",
            "explanation": f"[Mock-режим] Згідно з пунктом {point_num} ПДР України: {fact}",
            "rule_point_number": point_num,
            "answers": [
                {"text": f"Діяти відповідно до вимоги ПДР: {fact}", "is_correct": True},
                {"text": "Ігнорувати вимоги цього пункту за відсутності інших учасників руху.", "is_correct": False},
                {"text": "Керуватися виключно власним розсудом незалежно від дорожньої обстановки.", "is_correct": False},
                {"text": "Подавати безперервний звуковий сигнал замість дотримання правила.", "is_correct": False},
            ],
        }
        raw = json.dumps(payload, ensure_ascii=False)
        return AIResult(
            text=raw,
            prompt_tokens=max(1, len(prompt) // 4),
            completion_tokens=max(1, len(raw) // 4),
            model_name=self.model_name,
            provider=self.provider_name,
            is_mock=True,
        )


def resolve_provider_mode() -> str:
    """Повертає фактичний режим AI-провайдера ('gemini' або 'mock')."""
    configured = getattr(settings, "AI_PROVIDER_MODE", "auto").strip().lower()
    has_key = bool(getattr(settings, "GEMINI_API_KEY", "").strip())

    if configured == "mock":
        return "mock"
    if configured == "gemini":
        if not has_key:
            raise AIProviderUnavailableError(
                "AI_PROVIDER_MODE=gemini вимагає налаштованого GEMINI_API_KEY."
            )
        return "gemini"
    return "gemini" if has_key else "mock"


def get_ai_provider() -> BaseAIProvider:
    """Фабрика AI-провайдера відповідно до конфігурації середовища."""
    if resolve_provider_mode() == "mock":
        return MockAIProvider()
    return GeminiAIProvider()


def get_embedding_provider(force_mode: str | None = None) -> BaseEmbeddingProvider:
    """Фабрика embedding-провайдера відповідно до конфігурації середовища."""
    if force_mode == "mock":
        return MockEmbeddingProvider()
    if force_mode == "gemini":
        if not getattr(settings, "GEMINI_API_KEY", "").strip():
            raise AIProviderUnavailableError("GEMINI_API_KEY не налаштовано для gemini embedding.")
        return GeminiEmbeddingProvider()
    if resolve_provider_mode() == "mock":
        return MockEmbeddingProvider()
    return GeminiEmbeddingProvider()
