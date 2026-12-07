from django.contrib import admin
from .models import Question, AnswerOption, QuestionImage


class AnswerOptionInline(admin.TabularInline):
    model = AnswerOption
    extra = 4
    fields = ("order", "text", "is_correct")


class QuestionImageInline(admin.TabularInline):
    model = QuestionImage
    extra = 1
    fields = ("order", "image", "caption", "is_main")


@admin.register(Question)
class QuestionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "short_text",
        "section",
        "question_type",
        "ai_status",
        "link_status",
        "difficulty",
        "is_active",
        "created_at",
    )
    list_filter = (
        "question_type",
        "ai_status",
        "link_status",
        "is_active",
        "difficulty",
        "section",
    )
    search_fields = ("text", "explanation", "link_note")
    filter_horizontal = ("rule_points",)
    inlines = [AnswerOptionInline, QuestionImageInline]
    actions = ["approve_ai_questions", "reject_ai_questions"]

    @admin.action(description="Схвалити вибрані питання для банку тестів")
    def approve_ai_questions(self, request, queryset):
        updated = queryset.update(ai_status=Question.AIStatus.APPROVED, is_active=True)
        self.message_user(request, f"Схвалено {updated} питань.")

    @admin.action(description="Відхилити вибрані питання")
    def reject_ai_questions(self, request, queryset):
        updated = queryset.update(ai_status=Question.AIStatus.REJECTED, is_active=False)
        self.message_user(request, f"Відхилено {updated} питань.")

    def short_text(self, obj):
        return obj.text[:60] + "..." if len(obj.text) > 60 else obj.text

    short_text.short_description = "Текст питання"


@admin.register(AnswerOption)
class AnswerOptionAdmin(admin.ModelAdmin):
    list_display = ("id", "question", "text", "is_correct", "order")
    list_filter = ("is_correct",)
    search_fields = ("text",)


@admin.register(QuestionImage)
class QuestionImageAdmin(admin.ModelAdmin):
    list_display = ("id", "question", "caption", "is_main", "order", "uploaded_at")
    list_filter = ("is_main",)
    search_fields = ("caption",)
