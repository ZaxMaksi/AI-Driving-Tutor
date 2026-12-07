from django.db.models import Q
from django_filters import rest_framework as django_filters
from drf_spectacular.utils import extend_schema, OpenApiParameter
from rest_framework import filters, generics, permissions, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from testing.models import TestSession, UserAnswer

from .models import Question
from .serializers import (
    ModerationActionSerializer,
    QuestionDetailSerializer,
    QuestionListSerializer,
    QuestionModerationSerializer,
    QuestionResultSerializer,
)


class QuestionFilter(django_filters.FilterSet):
    section_number = django_filters.NumberFilter(field_name="section__number")
    difficulty = django_filters.NumberFilter(field_name="difficulty")
    question_type = django_filters.ChoiceFilter(
        choices=Question.QuestionType.choices
    )
    has_image = django_filters.BooleanFilter(
        field_name="images", method="filter_has_image"
    )

    class Meta:
        model = Question
        fields = ("section_number", "difficulty", "question_type", "has_image")

    def filter_has_image(self, queryset, name, value):
        if value is True:
            return queryset.filter(images__isnull=False).distinct()
        if value is False:
            return queryset.filter(images__isnull=True)
        return queryset


class QuestionListView(generics.ListAPIView):
    """Список доступних питань з фільтрацією за розділом ПДР, складністю та типом."""

    permission_classes = (permissions.AllowAny,)
    serializer_class = QuestionListSerializer
    filter_backends = (
        django_filters.DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    )
    filterset_class = QuestionFilter
    search_fields = ("text", "explanation")
    ordering_fields = ("id", "difficulty", "created_at")
    ordering = ("id",)

    def get_queryset(self):
        # Для користувачів доступні лише активні та схвалені питання
        return (
            Question.objects.filter(
                is_active=True,
                ai_status=Question.AIStatus.APPROVED,
            )
            .select_related("section")
            .prefetch_related("images")
        )

    @extend_schema(
        summary="Отримати список питань",
        description="Повертає банк активних та схвалених питань з підтримкою фільтрації за розділом ПДР та типом.",
        parameters=[
            OpenApiParameter(
                name="section_number",
                description="Фільтр за номером розділу ПДР (1-34)",
                required=False,
                type=int,
            ),
            OpenApiParameter(
                name="difficulty",
                description="Рівень складності (1-3)",
                required=False,
                type=int,
            ),
            OpenApiParameter(
                name="question_type",
                description="Тип питання ('official' або 'ai_generated')",
                required=False,
                type=str,
            ),
        ],
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class QuestionDetailView(generics.RetrieveAPIView):
    """Отримання деталей питання для тестування (без підказки правильної відповіді)."""

    permission_classes = (permissions.AllowAny,)
    serializer_class = QuestionDetailSerializer

    def get_queryset(self):
        qs = (
            Question.objects.filter(is_active=True)
            .select_related("section")
            .prefetch_related("answers", "images", "rule_points")
        )
        user = getattr(self.request, "user", None)
        if user and user.is_authenticated and user.is_staff:
            return qs
        return qs.filter(ai_status=Question.AIStatus.APPROVED)

    @extend_schema(
        summary="Отримати питання для тесту",
        description="Повертає формулювання питання, варіанти відповідей (без розкриття правильного) та зображення.",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class QuestionResultView(generics.RetrieveAPIView):
    """Отримання повного розбору питання (закрито під час активного іспиту та до відповіді)."""

    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = QuestionResultSerializer

    def get_queryset(self):
        return (
            Question.objects.filter(is_active=True)
            .select_related("section")
            .prefetch_related("answers", "images", "rule_points")
        )

    def get_object(self):
        obj = super().get_object()
        user = self.request.user

        # Заборона під час активної екзаменаційної сесії
        has_active_exam = TestSession.objects.filter(
            user=user,
            mode=TestSession.Mode.EXAM,
            status=TestSession.Status.IN_PROGRESS,
        ).exists()
        if has_active_exam:
            raise PermissionDenied(
                "Під час активного іспиту перегляд правильних відповідей і пояснень заборонено."
            )

        if user.is_staff or obj.created_by_id == user.id:
            return obj

        if obj.ai_status != Question.AIStatus.APPROVED:
            raise PermissionDenied("Питання очікує модерації.")

        has_answered = UserAnswer.objects.filter(
            session__user=user,
            question=obj,
        ).exists()
        if not has_answered:
            raise PermissionDenied(
                "Розбір питання доступний лише після відповіді на нього в навчальному режимі або завершення тесту."
            )
        return obj

    @extend_schema(
        summary="Отримати розбір питання",
        description="Повертає питання із зазначенням правильної відповіді та офіційним юридичним поясненням.",
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class PendingModerationListView(generics.ListAPIView):
    """Черга модерації ШІ-питань та питань із позначкою ручної перевірки (лише для адміністраторів)."""

    permission_classes = (permissions.IsAdminUser,)
    serializer_class = QuestionModerationSerializer

    def get_queryset(self):
        return (
            Question.objects.filter(
                Q(question_type=Question.QuestionType.AI_GENERATED, ai_status=Question.AIStatus.PENDING)
                | Q(link_status=Question.LinkStatus.NEEDS_REVIEW)
            )
            .select_related("section")
            .prefetch_related("answers", "images", "rule_points")
            .order_by("-created_at")
        )


class ModerateQuestionAPIView(APIView):
    """Схвалення або відхилення ШІ-згенерованого питання адміністратором."""

    permission_classes = (permissions.IsAdminUser,)

    @extend_schema(
        summary="Модерувати ШІ-питання",
        request=ModerationActionSerializer,
        responses={status.HTTP_200_OK: QuestionModerationSerializer},
    )
    def post(self, request, pk, *args, **kwargs):
        question = generics.get_object_or_404(Question, pk=pk)
        serializer = ModerationActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        action = serializer.validated_data["action"]
        note = serializer.validated_data.get("note", "").strip()

        if action == "approve":
            question.ai_status = Question.AIStatus.APPROVED
            question.is_active = True
        else:
            question.ai_status = Question.AIStatus.REJECTED
            question.is_active = False

        if note:
            question.link_note = note
        question.save()

        return Response(QuestionModerationSerializer(question).data, status=status.HTTP_200_OK)
