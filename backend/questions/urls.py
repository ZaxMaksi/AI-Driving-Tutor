from django.urls import path
from .views import (
    ModerateQuestionAPIView,
    PendingModerationListView,
    QuestionDetailView,
    QuestionListView,
    QuestionResultView,
)

app_name = "questions"

urlpatterns = [
    path("", QuestionListView.as_view(), name="question-list"),
    path("moderation/pending/", PendingModerationListView.as_view(), name="moderation-pending"),
    path("moderation/<int:pk>/review/", ModerateQuestionAPIView.as_view(), name="moderation-review"),
    path("<int:pk>/", QuestionDetailView.as_view(), name="question-detail"),
    path(
        "<int:pk>/result/",
        QuestionResultView.as_view(),
        name="question-result",
    ),
]
