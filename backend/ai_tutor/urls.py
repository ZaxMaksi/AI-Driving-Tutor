from django.urls import path
from .views import (
    AILogsListView,
    AITutorStatusAPIView,
    AnswerGeneratedQuestionAPIView,
    ConsultationAPIView,
    ExplainMistakeAPIView,
    GenerateQuestionAPIView,
)

app_name = "ai_tutor"

urlpatterns = [
    path("status/", AITutorStatusAPIView.as_view(), name="status"),
    path("generate-question/", GenerateQuestionAPIView.as_view(), name="generate-question"),
    path(
        "generated-questions/<int:pk>/answer/",
        AnswerGeneratedQuestionAPIView.as_view(),
        name="answer-generated-question",
    ),
    path("explain-mistake/", ExplainMistakeAPIView.as_view(), name="explain-mistake"),
    path("consult/", ConsultationAPIView.as_view(), name="consult"),
    path("logs/", AILogsListView.as_view(), name="logs"),
]
