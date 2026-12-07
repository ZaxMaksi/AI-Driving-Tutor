import os
import unittest

from django.conf import settings
from django.core.management import call_command
from django.test import TransactionTestCase

from ai_tutor.providers import GeminiAIProvider, GeminiEmbeddingProvider
from ai_tutor.services import GeminiTutorService
from questions.models import Question
from traffic_rules.models import RuleDocument, RulePoint, RuleSection


@unittest.skipUnless(
    os.environ.get("RUN_GEMINI_INTEGRATION", "").strip() == "1"
    and bool(getattr(settings, "GEMINI_API_KEY", "").strip()),
    "Реальний інтеграційний тест Gemini запускається лише при RUN_GEMINI_INTEGRATION=1 та наявному GEMINI_API_KEY.",
)
class LiveGeminiIntegrationTests(TransactionTestCase):
    """
    Окремий інтеграційний прогін з реальним Gemini API (НЕ використовує mock).
    """

    def setUp(self):
        self.doc = RuleDocument.objects.create(
            title="ПДР України", document_number="1306", is_active=True, sha256="live-test"
        )
        self.sec12 = RuleSection.objects.create(
            document=self.doc, number=12, title="Швидкість руху", order=12
        )
        RulePoint.objects.create(
            section=self.sec12,
            number="12.4",
            text="У населених пунктах рух транспортних засобів дозволяється із швидкістю не більше 50 км/год.",
            order=1,
        )
        call_command("index_traffic_rules", provider="gemini", verbosity=0)

    def test_live_consultation_and_generation_with_real_gemini(self):
        provider = GeminiAIProvider()
        emb = GeminiEmbeddingProvider()

        res_ok = GeminiTutorService.consult(
            user_query="Яка максимальна швидкість руху у населених пунктах України?",
            provider=provider,
            embedding_provider=emb,
            return_meta=True,
        )
        self.assertFalse(res_ok["is_mock"])
        self.assertTrue(res_ok["sufficient_context"])
        self.assertIn("12.4", res_ok["citations"])
        self.assertIn("50", res_ok["answer"])

        res_out = GeminiTutorService.consult(
            user_query="Який класичний рецепт українського борщу з пампушками?",
            provider=provider,
            embedding_provider=emb,
            return_meta=True,
        )
        self.assertFalse(res_out["sufficient_context"])

        gen_q, gen_meta = GeminiTutorService.generate_question(
            section_id=self.sec12.id,
            provider=provider,
            return_meta=True,
        )
        self.assertFalse(gen_meta.is_mock)
        self.assertEqual(gen_q.ai_status, Question.AIStatus.PENDING)
        self.assertEqual(list(gen_q.rule_points.values_list("number", flat=True)), ["12.4"])
