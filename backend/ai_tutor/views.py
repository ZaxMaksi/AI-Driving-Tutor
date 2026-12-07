from django.conf import settings
from django.utils import timezone
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import generics, permissions, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from ai_tutor.exceptions import AIValidationError
from ai_tutor.models import AIGenerationLog
from ai_tutor.providers import resolve_provider_mode
from ai_tutor.serializers import (
    AIGenerationLogSerializer,
    ConsultationRequestSerializer,
    ExplainMistakeRequestSerializer,
    GeneratedQuestionAnswerSerializer,
    GenerateQuestionRequestSerializer,
)
from ai_tutor.services import GeminiTutorService
from ai_tutor.throttles import (
    AIConsultRateThrottle,
    AIExplainRateThrottle,
    AIGenerateRateThrottle,
)
from questions.models import AnswerOption, Question
from questions.serializers import QuestionDetailSerializer
from testing.models import TestSession, UserAnswer
from traffic_rules.models import RuleChunk


def _has_active_exam_session(user) -> bool:
    return TestSession.objects.filter(
        user=user,
        mode=TestSession.Mode.EXAM,
        status=TestSession.Status.IN_PROGRESS,
    ).exists()


class AITutorStatusAPIView(APIView):
    """Інформація про поточний режим AI-провайдера, модель, індекс RAG та добові квоти."""

    permission_classes = (permissions.IsAuthenticated,)

    @extend_schema(
        summary="Статус AI-сервісу та лімітів",
        responses={status.HTTP_200_OK: OpenApiResponse(description="Поточна конфігурація AI-провайдера та добові ліміти.")},
    )
    def get(self, request, *args, **kwargs):
        mode = resolve_provider_mode()
        is_mock = mode == "mock"
        today = timezone.localdate()
        gen_used = AIGenerationLog.objects.filter(
            user=request.user,
            request_type=AIGenerationLog.RequestType.QUESTION_GENERATION,
            is_successful=True,
            created_at__date=today,
        ).count()
        emb_model = (
            "mock-hash-uk-v1"
            if is_mock
            else getattr(settings, "GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")
        )
        indexed_chunks = RuleChunk.objects.filter(embedding__isnull=False).count()

        return Response(
            {
                "provider": mode,
                "is_mock": is_mock,
                "model_name": (
                    "mock-pdr-tutor-v1"
                    if is_mock
                    else getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
                ),
                "embedding_model": emb_model,
                "indexed_chunks_count": indexed_chunks,
                "daily_generations_used": gen_used,
                "daily_generations_limit": int(getattr(settings, "AI_MAX_GENERATIONS_PER_DAY", 20)),
            },
            status=status.HTTP_200_OK,
        )


class GenerateQuestionAPIView(APIView):
    """Генерація нового навчального питання через AI на основі нормативного розділу ПДР."""

    permission_classes = (permissions.IsAuthenticated,)
    throttle_classes = (AIGenerateRateThrottle,)

    @extend_schema(
        summary="Згенерувати питання через ШІ",
        request=GenerateQuestionRequestSerializer,
        responses={status.HTTP_201_CREATED: QuestionDetailSerializer},
    )
    def post(self, request, *args, **kwargs):
        serializer = GenerateQuestionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        section_id = serializer.validated_data["section_id"]
        question, ai_result = GeminiTutorService.generate_question(
            section_id=section_id,
            user=request.user,
            return_meta=True,
        )

        data = QuestionDetailSerializer(question).data
        data["ai_status"] = question.ai_status
        data["is_mock"] = ai_result.is_mock
        data["provider"] = ai_result.provider
        data["model_name"] = ai_result.model_name
        return Response(data, status=status.HTTP_201_CREATED)


class AnswerGeneratedQuestionAPIView(APIView):
    """
    Перевірка відповіді учня у навчальному режимі генератора питань.
    Повертає результат (вірно/невірно), правильний варіант та пояснення з посиланням на ПДР,
    зберігаючи саме питання у статусі модерації pending.
    """

    permission_classes = (permissions.IsAuthenticated,)

    @extend_schema(
        summary="Перевірити відповідь на згенероване ШІ-питання",
        request=GeneratedQuestionAnswerSerializer,
        responses={status.HTTP_200_OK: OpenApiResponse(description="Результат перевірки відповіді та пояснення ПДР.")},
    )
    def post(self, request, pk, *args, **kwargs):
        if _has_active_exam_session(request.user):
            raise PermissionDenied(
                "Під час активного іспиту заборонено перевіряти відповіді та переглядати пояснення."
            )

        question = (
            Question.objects.filter(id=pk, question_type=Question.QuestionType.AI_GENERATED)
            .prefetch_related("answers", "rule_points")
            .first()
        )
        if not question:
            raise AIValidationError({"question_id": "Згенероване питання не знайдено."})

        if (
            question.ai_status != Question.AIStatus.APPROVED
            and question.created_by_id != request.user.id
            and not request.user.is_staff
        ):
            raise PermissionDenied("У вас немає доступу до цього немодерованого питання.")

        serializer = GeneratedQuestionAnswerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        selected_option_id = serializer.validated_data["selected_option_id"]

        selected_opt = AnswerOption.objects.filter(id=selected_option_id, question=question).first()
        if not selected_opt:
            raise AIValidationError(
                {"selected_option_id": "Обраний варіант відповіді не належить цьому питанню."}
            )

        correct_opt = question.answers.filter(is_correct=True).first()
        return Response(
            {
                "question_id": question.id,
                "selected_option_id": selected_opt.id,
                "is_correct": selected_opt.is_correct,
                "correct_option_id": correct_opt.id if correct_opt else None,
                "correct_option_text": correct_opt.text if correct_opt else "",
                "explanation": question.explanation,
                "rule_points_numbers": list(question.rule_points.values_list("number", flat=True)),
                "ai_status": question.ai_status,
            },
            status=status.HTTP_200_OK,
        )


class ExplainMistakeAPIView(APIView):
    """Отримання персоналізованого пояснення допущеної помилки з урахуванням режиму сесії."""

    permission_classes = (permissions.IsAuthenticated,)
    throttle_classes = (AIExplainRateThrottle,)

    @extend_schema(
        summary="Пояснити помилку учня",
        request=ExplainMistakeRequestSerializer,
        responses={
            status.HTTP_200_OK: OpenApiResponse(description="Текстове розгорнуте пояснення помилки.")
        },
    )
    def post(self, request, *args, **kwargs):
        serializer = ExplainMistakeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        question_id = serializer.validated_data["question_id"]
        selected_option_id = serializer.validated_data["selected_option_id"]
        session_id = serializer.validated_data.get("session_id")

        # Не довіряємо клієнтським прапорцям is_exam/mode — перевіряємо серверний стан!
        if _has_active_exam_session(request.user):
            raise PermissionDenied(
                "Під час активного іспиту отримання пояснень або підказок заборонено."
            )

        question = Question.objects.filter(id=question_id).first()
        if not question:
            raise AIValidationError({"question_id": "Питання не знайдено."})

        if (
            question.ai_status != Question.AIStatus.APPROVED
            and question.created_by_id != request.user.id
            and not request.user.is_staff
        ):
            raise PermissionDenied("У вас немає доступу до пояснення цього питання.")

        if session_id is not None:
            session = TestSession.objects.filter(id=session_id, user=request.user).first()
            if not session:
                raise PermissionDenied("Тестову сесію не знайдено або вона належить іншому користувачу.")

            in_session = (
                session.session_questions.filter(question_id=question_id).exists()
                or session.user_answers.filter(question_id=question_id).exists()
            )
            if not in_session:
                raise PermissionDenied("Це питання не входить до вказаної тестової сесії.")

            if session.mode == TestSession.Mode.EXAM and session.status != TestSession.Status.COMPLETED:
                raise PermissionDenied("Пояснення в режимі іспиту доступне лише після його завершення.")

            if (
                session.status == TestSession.Status.IN_PROGRESS
                and not session.user_answers.filter(question_id=question_id).exists()
            ):
                raise PermissionDenied("Спочатку дайте відповідь на питання в поточній сесії.")
        elif not request.user.is_staff and question.created_by_id != request.user.id:
            # Навіть без session_id вимагаємо, щоб користувач уже відповідав на це питання
            has_answered = UserAnswer.objects.filter(
                session__user=request.user,
                question_id=question_id,
            ).exists()
            if not has_answered:
                raise PermissionDenied(
                    "Пояснення помилки доступне лише після надання відповіді на питання в навчальному режимі або після завершення тесту."
                )

        result = GeminiTutorService.explain_mistake(
            question_id=question_id,
            selected_option_id=selected_option_id,
            user=request.user,
            return_meta=True,
        )

        return Response(result, status=status.HTTP_200_OK)


class ConsultationAPIView(APIView):
    """Задати вільне питання віртуальному інструктору з ПДР України (RAG)."""

    permission_classes = (permissions.IsAuthenticated,)
    throttle_classes = (AIConsultRateThrottle,)

    @extend_schema(
        summary="Консультація з автоінструктором",
        request=ConsultationRequestSerializer,
        responses={
            status.HTTP_200_OK: OpenApiResponse(description="Юридично точна відповідь інструктора.")
        },
    )
    def post(self, request, *args, **kwargs):
        serializer = ConsultationRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        query = serializer.validated_data["query"]
        section_id = serializer.validated_data.get("section_id")

        result = GeminiTutorService.consult(
            user_query=query,
            section_id=section_id,
            user=request.user,
            return_meta=True,
        )

        return Response(result, status=status.HTTP_200_OK)


class AILogsListView(generics.ListAPIView):
    """Журнал попередніх звернень поточного користувача до ШІ."""

    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = AIGenerationLogSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return AIGenerationLog.objects.none()
        return AIGenerationLog.objects.filter(user=self.request.user).order_by(
            "-created_at"
        )
