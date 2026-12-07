from io import StringIO
import json
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings

from ai_tutor.providers import AIProviderUnavailableError, MockEmbeddingProvider
from traffic_rules.models import RuleChunk, RuleDocument, RulePoint, RuleSection
from traffic_rules.rag.chunker import chunk_rule_point, chunk_section_description
from traffic_rules.rag.retriever import RuleRetriever, normalize_query


class RAGPipelineUnitTests(TestCase):
    def setUp(self):
        self.doc = RuleDocument.objects.create(
            title="ПДР", document_number="1306", is_active=True, sha256="raghash"
        )
        self.sec1 = RuleSection.objects.create(
            document=self.doc, number=1, title="Загальні положення", order=1
        )
        self.sec15 = RuleSection.objects.create(
            document=self.doc, number=15, title="Зупинка і стоянка", order=15
        )
        self.sec33 = RuleSection.objects.create(
            document=self.doc,
            number=33,
            title="Дорожні знаки",
            order=33,
            description=(
                '2.1 "Дати дорогу". Водій повинен дати дорогу ТЗ на головній дорозі.\n\n'
                '2.2 "Проїзд без зупинки заборонено". Забороняється проїзд без зупинки перед стоп-лінією.'
            ),
        )
        # Великий пункт з кількома абзацами для перевірки поділу без розриву речень
        long_paragraphs = [
            f"Термін номер {i}: правило описує окреме поняття дорожнього руху в Україні № {i}. " * 4
            for i in range(1, 15)
        ]
        self.long_point = RulePoint.objects.create(
            section=self.sec1,
            number="1.10",
            text="\n\n".join(long_paragraphs),
            order=1,
        )
        self.point_15_9 = RulePoint.objects.create(
            section=self.sec15,
            number="15.9",
            text="Зупинка забороняється на пішохідних переходах і ближче 10 м від них з обох боків.",
            order=1,
        )

    def test_chunk_rule_point_splits_large_point_preserving_sentences_and_metadata(self):
        specs = chunk_rule_point(self.doc, self.long_point)
        self.assertGreater(len(specs), 1)
        for idx, spec in enumerate(specs):
            self.assertEqual(spec.provision_code, "1.10")
            self.assertEqual(spec.chunk_index, idx)
            self.assertIn("Пункт 1.10", spec.text)
            self.assertLessEqual(spec.char_count, 1600)

    def test_chunk_section_description_extracts_road_signs(self):
        specs = chunk_section_description(self.doc, self.sec33)
        self.assertGreaterEqual(len(specs), 1)
        self.assertEqual(specs[0].provision_type, RuleChunk.ProvisionType.ROAD_SIGN)
        self.assertIn("2.2", specs[0].text)

    def test_normalize_query_extracts_codes_numbers_and_synonyms(self):
        norm, codes, stems, nums = normalize_query(
            "Чи треба вмикати поворотник за 100 м згідно з п. 9.2?"
        )
        self.assertIn("9.2", codes)
        self.assertIn("100", nums)
        self.assertIn("покажчик повороту", norm.lower())
        self.assertTrue(len(stems) >= 2)

    def test_retriever_distinguishes_embedding_provider_error(self):
        call_command("index_traffic_rules", provider="mock", verbosity=0)

        class BrokenEmbProvider:
            model_name = "mock-hash-uk-v1"
            is_mock = True

            def embed_texts(self, texts, task_type="RETRIEVAL_QUERY"):
                raise AIProviderUnavailableError("Embedding API offline")

        res = RuleRetriever.retrieve(
            "зупинка біля пішохідного переходу",
            embedding_provider=BrokenEmbProvider(),
        )
        self.assertFalse(res.sufficient)
        self.assertEqual(res.reason, "embedding_error")

    def test_retriever_exact_point_and_no_results_behavior(self):
        call_command("index_traffic_rules", provider="mock", verbosity=0)
        emb = MockEmbeddingProvider()

        res_exact = RuleRetriever.retrieve("Що вимагає пункт 15.9?", embedding_provider=emb)
        self.assertTrue(res_exact.sufficient)
        self.assertEqual(res_exact.chunks[0].provision_code, "15.9")

        res_empty = RuleRetriever.retrieve("абракадабра квантова астрофізика", embedding_provider=emb)
        self.assertFalse(res_empty.sufficient)

    @override_settings(AI_PROVIDER_MODE="mock", GEMINI_API_KEY="")
    def test_evaluate_ai_command_runs_in_mock_mode_and_writes_report(self):
        call_command("index_traffic_rules", provider="mock", verbosity=0)
        mini_dataset = [
            {
                "id": "t1",
                "task_type": "retrieval",
                "query": "На якій відстані від пішохідного переходу заборонена зупинка?",
                "section_number": 15,
                "expected_codes": ["15.9"],
                "should_refuse": False,
            },
            {
                "id": "t2",
                "task_type": "consultation",
                "query": "Який рецепт українського борщу?",
                "section_number": None,
                "expected_codes": [],
                "should_refuse": True,
            },
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            ds_file = Path(tmpdir) / "ds.json"
            out_file = Path(tmpdir) / "report.json"
            ds_file.write_text(json.dumps(mini_dataset, ensure_ascii=False), encoding="utf-8")

            stdout = StringIO()
            call_command(
                "evaluate_ai",
                mode="mock",
                dataset=str(ds_file),
                output=str(out_file),
                stdout=stdout,
            )
            self.assertTrue(out_file.exists())
            report = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(report["metrics"]["is_mock"])
            self.assertEqual(report["metrics"]["retrieval"]["recall_at_1"], 1.0)
            self.assertEqual(report["metrics"]["ai_quality"]["unanswerable_refusal_rate"], 1.0)
