from django.conf import settings
from rest_framework import serializers
from ai_tutor.models import AIGenerationLog


class GenerateQuestionRequestSerializer(serializers.Serializer):
    section_id = serializers.IntegerField(
        required=True,
        help_text="ID розділу ПДР, за яким необхідно згенерувати питання.",
    )


class ExplainMistakeRequestSerializer(serializers.Serializer):
    question_id = serializers.IntegerField(
        required=True,
        help_text="ID питання, в якому допущено помилку.",
    )
    selected_option_id = serializers.IntegerField(
        required=True,
        help_text="ID обраного варіанта відповіді.",
    )
    session_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Необов'язковий ID тестової сесії для серверної перевірки режиму.",
    )


class ConsultationRequestSerializer(serializers.Serializer):
    query = serializers.CharField(
        required=True,
        max_length=getattr(settings, "AI_MAX_QUERY_LENGTH", 1000),
        help_text="Питання учня до віртуального автоінструктора.",
    )
    section_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Необов'язковий ID розділу ПДР для фокусування контексту.",
    )


class GeneratedQuestionAnswerSerializer(serializers.Serializer):
    selected_option_id = serializers.IntegerField(
        required=True,
        help_text="ID обраного учнем варіанта відповіді у тренувальному режимі генератора.",
    )


class AIGenerationLogSerializer(serializers.ModelSerializer):
    """Серіалізатор історії запитів до ШІ."""

    request_type_display = serializers.CharField(
        source="get_request_type_display", read_only=True
    )
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )

    class Meta:
        model = AIGenerationLog
        fields = (
            "id",
            "request_type",
            "request_type_display",
            "status",
            "status_display",
            "provider",
            "is_mock",
            "model_name",
            "prompt_tokens",
            "completion_tokens",
            "duration_ms",
            "user_query",
            "response_text",
            "is_successful",
            "created_at",
        )
