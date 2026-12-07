from django.contrib import admin
from .models import AIGenerationLog


@admin.register(AIGenerationLog)
class AIGenerationLogAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "request_type",
        "status",
        "provider",
        "is_mock",
        "model_name",
        "is_successful",
        "prompt_tokens",
        "completion_tokens",
        "duration_ms",
        "created_at",
    )
    list_filter = ("request_type", "status", "provider", "is_mock", "is_successful", "model_name", "created_at")
    search_fields = ("user__email", "user_query", "input_context", "response_text", "error_message")
    readonly_fields = ("created_at",)
