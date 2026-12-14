from __future__ import annotations

import logging
import re
import time

from django.conf import settings
from django.db import transaction

from ai_tutor.context_builder import BuiltContext, ContextBuilder
from ai_tutor.exceptions import (
    AIError,
    AIProviderUnavailableError,
    AIQuestionValidationError,
    AITimeoutError,
    AIValidationError,
)
from ai_tutor.models import AIGenerationLog
from ai_tutor.prompts import (
    PromptBuilder,
    SYSTEM_INSTRUCTION,
)
from ai_tutor.providers import (
    AIResult,
    BaseAIProvider,
    bind_request_deadline,
    get_ai_provider,
    get_current_deadline,
)
from ai_tutor.throttles import AIBudgetGuard
from ai_tutor.validators import (
    CitationValidator,
    QuestionGenerationValidator,
    QuestionVerificationSchema,
)
from questions.models import AnswerOption, Question
from traffic_rules.models import RulePoint, RuleSection

logger = logging.getLogger(__name__)


class GeminiTutorService:
    """Сервісний шар взаємодії з AI-провайдером (Gemini або Mock) із суворим RAG-контролем."""

    @classmethod
    def _execute_ai_call(
        cls,
        *,
        request_type: str,
        user,
        provider: BaseAIProvider,
        input_context: str,
        user_query: str,
        retrieved_points: list,
        call_fn,
    ) -> AIResult:
        """
        Єдиний внутрішній механізм виклику AI-провайдера з гарантованим аудитом:
        - вимірює тривалість виклику;
        - зберігає AIGenerationLog навіть при порожній відповіді, таймауті або винятку;
        - заповнює prompt_tokens і completion_tokens;
        - не пропускає секрети у логи чи повідомлення користувачу.
        """
        model_name = getattr(provider, "model_name", getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash"))
        log = AIGenerationLog(
            user=user if getattr(user, "is_authenticated", False) else None,
            request_type=request_type,
            model_name=str(model_name)[:50],
            provider=getattr(provider, "provider_name", "gemini"),
            is_mock=bool(getattr(provider, "is_mock", False)),
            input_context=(input_context or "")[:4000],
            user_query=(user_query or "")[:1000],
            retrieved_points=retrieved_points or [],
        )

        started = time.monotonic()
        active_deadline = get_current_deadline()
        try:
            result: AIResult = call_fn()
            elapsed_ms = (
                active_deadline.elapsed_ms()
                if active_deadline is not None
                else int((time.monotonic() - started) * 1000)
            )
            log.duration_ms = elapsed_ms
            log.prompt_tokens = result.prompt_tokens
            log.completion_tokens = result.completion_tokens
            log.model_name = str(result.model_name)[:50]
            log.provider = result.provider
            log.is_mock = result.is_mock
            log.response_text = result.text
            log.is_successful = True
            log.status = AIGenerationLog.Status.SUCCESS
            log.save()
            return result

        except AIError as exc:
            elapsed_ms = (
                active_deadline.elapsed_ms()
                if active_deadline is not None
                else int((time.monotonic() - started) * 1000)
            )
            log.duration_ms = elapsed_ms
            log.is_successful = False
            log.status = getattr(exc, "log_status", AIGenerationLog.Status.PROVIDER_ERROR)
            log.error_type = type(exc).__name__
            log.error_message = str(exc.detail)[:1000]
            log.save()
            logger.warning(
                "AI call %s failed after %dms (%s): %s",
                request_type,
                elapsed_ms,
                log.error_type,
                log.error_message,
            )
            raise

        except Exception as exc:
            elapsed_ms = (
                active_deadline.elapsed_ms()
                if active_deadline is not None
                else int((time.monotonic() - started) * 1000)
            )
            log.duration_ms = elapsed_ms
            log.is_successful = False
            log.status = AIGenerationLog.Status.PROVIDER_ERROR
            log.error_type = type(exc).__name__
            log.error_message = str(exc)[:1000]
            log.save()
            logger.error("Unexpected AI call error in %s after %dms (%s)", request_type, elapsed_ms, log.error_type)
            raise AIProviderUnavailableError("Не вдалося виконати AI-запит через помилку провайдера.") from exc

    @staticmethod
    def _record_non_llm_log(
        *,
        request_type: str,
        user,
        provider: BaseAIProvider,
        status_code: str,
        is_successful: bool,
        input_context: str = "",
        user_query: str = "",
        retrieved_points: list | None = None,
        response_text: str = "",
        error_type: str = "",
        error_message: str = "",
        duration_ms: int = 0,
    ) -> None:
        AIGenerationLog.objects.create(
            user=user if getattr(user, "is_authenticated", False) else None,
            request_type=request_type,
            model_name=str(getattr(provider, "model_name", "rag"))[:50],
            provider=getattr(provider, "provider_name", "rag"),
            is_mock=bool(getattr(provider, "is_mock", False)),
            input_context=(input_context or "")[:4000],
            user_query=(user_query or "")[:1000],
            retrieved_points=retrieved_points or [],
            response_text=response_text,
            is_successful=is_successful,
            status=status_code,
            error_type=error_type,
            error_message=error_message[:1000],
            duration_ms=max(0, int(duration_ms)),
        )

    UNGROUNDED_ANSWER_REFUSAL = (
        "Відповідь не вдалося підтвердити наданим нормативним контекстом ПДР України. "
        "Будь ласка, уточніть запитання або оберіть відповідний розділ ПДР для отримання додаткового контексту."
    )

    @staticmethod
    def _validate_cited_points_in_text(
        text: str,
        allowed_codes: list[str] | BuiltContext,
    ) -> list[str]:
        """
        Повертає ВИКЛЮЧНО фактично використані моделлю нормативні коди,
        які одночасно існують у БД та були присутні в переданому нормативному контексті.
        """
        if isinstance(allowed_codes, BuiltContext):
            res = CitationValidator.validate_response_citations(text, allowed_codes)
        else:
            res = CitationValidator.validate_response_citations(text, allowed_codes=allowed_codes)
        return res.verified_citations

    @classmethod
    def generate_question(cls, section_id, user=None, provider=None, return_meta: bool = False):
        """Генерація навчального питання з багаторівневою валідацією та статусом pending."""
        section = RuleSection.objects.filter(id=section_id).first()
        if not section:
            raise AIValidationError({"section_id": "Розділ ПДР не знайдено."})

        ai_provider = provider or get_ai_provider()
        AIBudgetGuard.check_daily_budget(
            user, AIGenerationLog.RequestType.QUESTION_GENERATION, is_mock=ai_provider.is_mock
        )

        built_ctx = ContextBuilder.build_generation_context(section_id)
        if not built_ctx.sufficient or not built_ctx.context_text:
            raise AIValidationError("Недостатньо нормативного контексту для генерації.")

        # Для розділів 1-32 маємо конкретні RulePoint; для 33-34 генерація за пунктами не застосовується
        if not built_ctx.valid_point_numbers:
            raise AIValidationError(
                "Обраний розділ не містить нумерованих пунктів ПДР для прив'язки тестового питання."
            )

        structured_prompt = PromptBuilder.build_generation_prompt(
            context=built_ctx.context_text,
            valid_point_numbers=built_ctx.valid_point_numbers,
        )

        from ai_tutor.validators import GeminiQuestionWireSchema

        with bind_request_deadline() as deadline:
            with AIBudgetGuard.guard_concurrency_and_dedup(
                user=user,
                action="generate_question",
                payload_key=str(section_id),
                dedup_repeat=False,
                deadline=deadline,
            ):
                ai_result = cls._execute_ai_call(
                    request_type=AIGenerationLog.RequestType.QUESTION_GENERATION,
                    user=user,
                    provider=ai_provider,
                    input_context=built_ctx.context_text,
                    user_query=f"section_id={section_id}",
                    retrieved_points=built_ctx.retrieved_metadata,
                    call_fn=lambda: ai_provider.generate_structured(
                        system_instruction=SYSTEM_INSTRUCTION,
                        prompt=structured_prompt.rendered_prompt,
                        contents_parts=structured_prompt.parts,
                        response_schema=GeminiQuestionWireSchema,
                        temperature=0.2,
                        allow_retry=True,
                    ),
                )

                try:
                    validated = QuestionGenerationValidator.parse_and_validate(
                        raw_json_text=ai_result.text,
                        section_id=section.id,
                        allowed_point_numbers=built_ctx.valid_point_numbers,
                        context_text=built_ctx.context_text,
                    )

                    # Додаткова AI-верифікація виконується в межах ТОГО Ж загального дедлайну запиту
                    if not ai_result.is_mock:
                        cls._verify_generated_question_with_ai(
                            ai_provider=ai_provider,
                            validated=validated,
                            user=user,
                        )
                        latest_log = (
                            AIGenerationLog.objects.filter(
                                request_type=AIGenerationLog.RequestType.QUESTION_GENERATION,
                                user=user if getattr(user, "is_authenticated", False) else None,
                                is_successful=True,
                            )
                            .order_by("-id")
                            .first()
                        )
                        if latest_log is not None:
                            latest_log.duration_ms = deadline.elapsed_ms()
                            latest_log.save(update_fields=["duration_ms"])
                except AIError as exc:
                    # Фіксуємо фактичну тривалість і причину завершення (таймаут дедлайну, помилка провайдера або валідації)
                    cls._record_non_llm_log(
                        request_type=AIGenerationLog.RequestType.QUESTION_GENERATION,
                        user=user,
                        provider=ai_provider,
                        status_code=getattr(exc, "log_status", AIGenerationLog.Status.VALIDATION_FAILED),
                        is_successful=False,
                        input_context=built_ctx.context_text,
                        user_query=f"section_id={section_id}",
                        retrieved_points=built_ctx.retrieved_metadata,
                        response_text=ai_result.text,
                        error_type=type(exc).__name__,
                        error_message=str(exc.detail),
                        duration_ms=deadline.elapsed_ms(),
                    )
                    raise

        with transaction.atomic():
            question = Question.objects.create(
                text=validated.parsed.text.strip(),
                explanation=validated.parsed.explanation.strip(),
                section=section,
                question_type=Question.QuestionType.AI_GENERATED,
                ai_status=Question.AIStatus.PENDING,
                link_status=Question.LinkStatus.VERIFIED,
                link_note=f"Підтверджено під час генерації ({ai_result.provider}/{ai_result.model_name}).",
                rule_references={
                    "points": [validated.normalized_point_number],
                    "signs": [],
                    "markings": [],
                },
                created_by=user if getattr(user, "is_authenticated", False) else None,
            )
            question.rule_points.add(validated.rule_point)

            for idx, ans in enumerate(validated.parsed.answers, start=1):
                AnswerOption.objects.create(
                    question=question,
                    text=ans.text.strip(),
                    is_correct=ans.is_correct,
                    order=idx,
                )

        if return_meta:
            return question, ai_result
        return question

    @classmethod
    def _verify_generated_question_with_ai(cls, *, ai_provider: BaseAIProvider, validated, user) -> None:
        """Другий незалежний прохід перевірки питання строго за текстом знайденого пункту ПДР."""
        correct_ans = next(a.text for a in validated.parsed.answers if a.is_correct)
        options_payload = [
            {"text": a.text, "is_correct": a.is_correct}
            for a in validated.parsed.answers
        ]
        point_context = f"Пункт {validated.rule_point.number}: {validated.rule_point.text}"
        verify_prompt = PromptBuilder.build_verification_prompt(
            context=point_context,
            question_text=validated.parsed.text,
            options=options_payload,
            correct_answer=correct_ans,
            rule_point_number=validated.normalized_point_number,
            explanation=validated.parsed.explanation,
        )
        from ai_tutor.validators import GeminiVerificationWireSchema

        try:
            ver_res = ai_provider.generate_structured(
                system_instruction=SYSTEM_INSTRUCTION,
                prompt=verify_prompt.rendered_prompt,
                contents_parts=verify_prompt.parts,
                response_schema=GeminiVerificationWireSchema,
                temperature=0.0,
                allow_retry=True,
            )
            import json

            ver_data = QuestionVerificationSchema.model_validate(json.loads(ver_res.text))
            if not ver_data.is_supported:
                raise AIQuestionValidationError(
                    f"Семантична перевірка відхилила питання: {ver_data.reason}"
                )
        except AIError:
            # Не маскуємо типізовані помилки дедлайну (AITimeoutError), лімітів чи недоступності провайдера під помилку схеми
            raise
        except Exception as exc:
            logger.warning("Помилка AI-верифікації питання: %s", exc)
            raise AIQuestionValidationError(
                "Не вдалося підтвердити відповідність згенерованого питання нормативному пункту ПДР."
            ) from exc

    @classmethod
    def explain_mistake(
        cls,
        question_id,
        selected_option_id,
        user=None,
        provider=None,
        embedding_provider=None,
        return_meta: bool = False,
    ):
        """Формування персоналізованого пояснення допущеної помилки з опорою на прив'язані пункти та RAG."""
        question = (
            Question.objects.filter(id=question_id)
            .select_related("section")
            .prefetch_related("answers", "rule_points")
            .first()
        )
        if not question:
            raise AIValidationError({"question_id": "Питання не знайдено."})

        selected_option = AnswerOption.objects.filter(id=selected_option_id, question=question).first()
        if not selected_option:
            raise AIValidationError(
                {"selected_option_id": "Варіант відповіді не знайдено або він не належить цьому питанню."}
            )

        ai_provider = provider or get_ai_provider()
        AIBudgetGuard.check_daily_budget(
            user, AIGenerationLog.RequestType.EXPLANATION, is_mock=ai_provider.is_mock
        )

        with bind_request_deadline() as deadline:
            with AIBudgetGuard.guard_concurrency_and_dedup(
                user=user,
                action="explain_mistake",
                payload_key=f"{question_id}:{selected_option_id}",
                dedup_repeat=False,
                deadline=deadline,
            ):
                built_ctx: BuiltContext = ContextBuilder.build_explanation_context(
                    question, embedding_provider=embedding_provider
                )
                if built_ctx.reason == "embedding_timeout":
                    cls._record_non_llm_log(
                        request_type=AIGenerationLog.RequestType.EXPLANATION,
                        user=user,
                        provider=ai_provider,
                        status_code=AIGenerationLog.Status.TIMEOUT,
                        is_successful=False,
                        user_query=question.text,
                        error_type="AITimeoutError",
                        error_message="Перевищено загальний дедлайн AI-запиту під час пошуку контексту.",
                        duration_ms=deadline.elapsed_ms(),
                    )
                    raise AITimeoutError("Перевищено загальний час очікування відповіді від сервісу ШІ.")

                if not built_ctx.sufficient or not built_ctx.context_text:
                    msg = (
                        "У доступному корпусі ПДР не вдалося знайти достатньої нормативної підстави "
                        "для пояснення цього питання."
                    )
                    cls._record_non_llm_log(
                        request_type=AIGenerationLog.RequestType.EXPLANATION,
                        user=user,
                        provider=ai_provider,
                        status_code=AIGenerationLog.Status.INSUFFICIENT_CONTEXT,
                        is_successful=True,
                        user_query=question.text,
                        response_text=msg,
                        duration_ms=deadline.elapsed_ms(),
                    )
                    if return_meta:
                        return {
                            "explanation": msg,
                            "citations": [],
                            "sufficient_context": False,
                            "is_mock": ai_provider.is_mock,
                            "provider": ai_provider.provider_name,
                            "model_name": getattr(ai_provider, "model_name", ""),
                        }
                    return msg

                correct_option = question.answers.filter(is_correct=True).first()
                options_list = [opt.text for opt in question.answers.all()]
                structured_prompt = PromptBuilder.build_explain_mistake_prompt(
                    context=built_ctx.context_text,
                    question_text=question.text,
                    options=options_list,
                    user_selected_text=selected_option.text,
                    correct_option_text=correct_option.text if correct_option else "Не вказано",
                )

                ai_result = cls._execute_ai_call(
                    request_type=AIGenerationLog.RequestType.EXPLANATION,
                    user=user,
                    provider=ai_provider,
                    input_context=built_ctx.context_text,
                    user_query=question.text,
                    retrieved_points=built_ctx.retrieved_metadata,
                    call_fn=lambda: ai_provider.generate_text(
                        system_instruction=SYSTEM_INSTRUCTION,
                        prompt=structured_prompt.rendered_prompt,
                        contents_parts=structured_prompt.parts,
                        temperature=0.3,
                    ),
                )

        citation_check = CitationValidator.validate_response_citations(ai_result.text, built_ctx)
        if citation_check.is_grounded:
            final_explanation = ai_result.text
            citations = citation_check.verified_citations
            is_sufficient = True
        elif citation_check.is_refusal:
            final_explanation = ai_result.text
            citations = []
            is_sufficient = False
        else:
            final_explanation = cls.UNGROUNDED_ANSWER_REFUSAL
            citations = []
            is_sufficient = False

        if return_meta:
            return {
                "explanation": final_explanation,
                "citations": citations,
                "retrieved_codes": citation_check.retrieved_codes,
                "sufficient_context": is_sufficient,
                "link_status": question.link_status,
                "is_mock": ai_result.is_mock,
                "provider": ai_result.provider,
                "model_name": ai_result.model_name,
                "prompt_tokens": ai_result.prompt_tokens,
                "completion_tokens": ai_result.completion_tokens,
            }
        return final_explanation

    @classmethod
    def consult(
        cls,
        user_query,
        section_id=None,
        user=None,
        provider=None,
        embedding_provider=None,
        return_meta: bool = False,
    ):
        """Консультація студента з автоінструктором на базі повноцінного RAG-пошуку по ПДР."""
        clean_query = (user_query or "").strip()
        max_len = int(getattr(settings, "AI_MAX_QUERY_LENGTH", 1000))
        if not clean_query:
            raise AIValidationError({"query": "Запитання не може бути порожнім."})
        if len(clean_query) > max_len:
            raise AIValidationError(
                {"query": f"Запитання занадто довге (максимум {max_len} символів)."}
            )

        if section_id is not None and not RuleSection.objects.filter(id=section_id).exists():
            raise AIValidationError({"section_id": "Обраний розділ ПДР не знайдено."})

        ai_provider = provider or get_ai_provider()
        AIBudgetGuard.check_daily_budget(
            user, AIGenerationLog.RequestType.CONSULTATION, is_mock=ai_provider.is_mock
        )

        normalized_payload_query = " ".join(clean_query.lower().split())
        with bind_request_deadline() as deadline:
            with AIBudgetGuard.guard_concurrency_and_dedup(
                user=user,
                action="consult",
                payload_key=f"{section_id}:{normalized_payload_query}",
                dedup_repeat=False,
                deadline=deadline,
            ):
                built_ctx = ContextBuilder.build_consultation_context(
                    query=clean_query,
                    section_id=section_id,
                    embedding_provider=embedding_provider,
                )

                if built_ctx.reason == "embedding_timeout":
                    cls._record_non_llm_log(
                        request_type=AIGenerationLog.RequestType.CONSULTATION,
                        user=user,
                        provider=ai_provider,
                        status_code=AIGenerationLog.Status.TIMEOUT,
                        is_successful=False,
                        user_query=clean_query,
                        error_type="AITimeoutError",
                        error_message="Перевищено загальний дедлайн AI-запиту під час векторного пошуку ПДР.",
                        duration_ms=deadline.elapsed_ms(),
                    )
                    raise AITimeoutError("Перевищено загальний час очікування відповіді від сервісу ШІ.")

                if built_ctx.reason == "embedding_error":
                    cls._record_non_llm_log(
                        request_type=AIGenerationLog.RequestType.CONSULTATION,
                        user=user,
                        provider=ai_provider,
                        status_code=AIGenerationLog.Status.PROVIDER_ERROR,
                        is_successful=False,
                        user_query=clean_query,
                        error_type="EmbeddingProviderError",
                        error_message="Помилка сервісу векторного пошуку ПДР.",
                        duration_ms=deadline.elapsed_ms(),
                    )
                    raise AIProviderUnavailableError("Сервіс векторного пошуку ПДР тимчасово недоступний.")

                if not built_ctx.sufficient or not built_ctx.context_text:
                    scope_note = "у вибраному розділі ПДР" if section_id else "у доступному корпусі ПДР України"
                    refusal = (
                        f"У {scope_note} не знайдено достатньої нормативної підстави для відповіді на це запитання. "
                        "Будь ласка, уточніть формулювання або перевірте інший розділ ПДР."
                    )
                    cls._record_non_llm_log(
                        request_type=AIGenerationLog.RequestType.CONSULTATION,
                        user=user,
                        provider=ai_provider,
                        status_code=AIGenerationLog.Status.INSUFFICIENT_CONTEXT,
                        is_successful=True,
                        user_query=clean_query,
                        response_text=refusal,
                        duration_ms=deadline.elapsed_ms(),
                    )
                    if return_meta:
                        return {
                            "answer": refusal,
                            "citations": [],
                            "sufficient_context": False,
                            "retrieval_reason": built_ctx.reason,
                            "is_mock": ai_provider.is_mock,
                            "provider": ai_provider.provider_name,
                            "model_name": getattr(ai_provider, "model_name", ""),
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                        }
                    return refusal

                structured_prompt = PromptBuilder.build_consultation_prompt(
                    user_query=clean_query,
                    context=built_ctx.context_text,
                )

                ai_result = cls._execute_ai_call(
                    request_type=AIGenerationLog.RequestType.CONSULTATION,
                    user=user,
                    provider=ai_provider,
                    input_context=built_ctx.context_text,
                    user_query=clean_query,
                    retrieved_points=built_ctx.retrieved_metadata,
                    call_fn=lambda: ai_provider.generate_text(
                        system_instruction=SYSTEM_INSTRUCTION,
                        prompt=structured_prompt.rendered_prompt,
                        contents_parts=structured_prompt.parts,
                        temperature=0.3,
                    ),
                )

        citation_check = CitationValidator.validate_response_citations(ai_result.text, built_ctx)
        if citation_check.is_grounded:
            final_answer = ai_result.text
            citations = citation_check.verified_citations
            is_sufficient = True
        elif citation_check.is_refusal:
            final_answer = ai_result.text
            citations = []
            is_sufficient = False
        else:
            final_answer = cls.UNGROUNDED_ANSWER_REFUSAL
            citations = []
            is_sufficient = False

        if return_meta:
            return {
                "answer": final_answer,
                "citations": citations,
                "retrieved_codes": citation_check.retrieved_codes,
                "sufficient_context": is_sufficient,
                "retrieval_reason": built_ctx.reason if is_sufficient else "ungrounded_answer",
                "is_mock": ai_result.is_mock,
                "provider": ai_result.provider,
                "model_name": ai_result.model_name,
                "prompt_tokens": ai_result.prompt_tokens,
                "completion_tokens": ai_result.completion_tokens,
            }
        return final_answer
