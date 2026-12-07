from __future__ import annotations

import json
import re
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from ai_tutor.exceptions import AIError
from ai_tutor.providers import (
    GeminiAIProvider,
    GeminiEmbeddingProvider,
    MockAIProvider,
    MockEmbeddingProvider,
)
from ai_tutor.services import GeminiTutorService
from questions.models import Question
from traffic_rules.models import RuleChunk, RulePoint, RuleSection
from traffic_rules.rag.retriever import RuleRetriever


class Command(BaseCommand):
    help = "Запуск відтворюваного оцінювання (evaluation) якості RAG та AI-функцій"

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            choices=["retrieval_only", "mock", "gemini"],
            default="mock",
            help="Режим оцінювання: retrieval_only | mock | gemini",
        )
        parser.add_argument(
            "--top-k",
            type=int,
            default=6,
            help="Значення k для метрик Recall@k та MRR",
        )
        parser.add_argument(
            "--dataset",
            type=str,
            default=None,
            help="Шлях до eval_dataset.json",
        )
        parser.add_argument(
            "--output",
            type=str,
            default=None,
            help="Шлях для збереження JSON-звіту",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=None,
            help="Пауза між LLM-викликами (сек) для дотримання квот у режимі gemini",
        )

    @staticmethod
    def _refusal_detected(text: str) -> bool:
        low = (text or "").lower()
        markers = (
            "не знайдено",
            "немає достатньої",
            "немає інформації",
            "немає відомостей",
            "недостатньо",
            "не містить",
            "не регулюється",
            "не встановлено",
            "не встановлює",
            "відсутня інформація",
            "відсутні будь-які відомості",
            "не маю права вигадувати",
            "поза межами",
            "не регламентує",
            "не вдалося знайти",
            "не зазначено",
        )
        return any(m in low for m in markers)

    @staticmethod
    def _find_unverified_citations(text: str, valid_db_points: set[str]) -> list[str]:
        mentioned = re.findall(r"(?:п\.|пункт\w*)\s*(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)", text or "", re.I)
        return [c for c in mentioned if c not in valid_db_points]

    def handle(self, *args, **options):
        mode = options["mode"]
        top_k = max(1, options["top_k"])
        delay = (
            float(options["delay"])
            if options["delay"] is not None
            else (4.5 if mode == "gemini" else 0.0)
        )

        dataset_path = (
            Path(options["dataset"])
            if options["dataset"]
            else Path(settings.BASE_DIR) / "data" / "evaluation" / "eval_dataset.json"
        )
        if not dataset_path.exists():
            raise CommandError(f"Датасет не знайдено: {dataset_path}")

        cases = json.loads(dataset_path.read_text(encoding="utf-8"))
        out_path = (
            Path(options["output"])
            if options["output"]
            else Path(settings.BASE_DIR) / "data" / "evaluation" / f"eval_report_{mode}.json"
        )

        if mode == "gemini":
            if not getattr(settings, "GEMINI_API_KEY", "").strip():
                raise CommandError("Для --mode gemini потрібен налаштований GEMINI_API_KEY.")
            ai_provider = GeminiAIProvider()
            # Використовуємо gemini-embedding-001 якщо індекс є, інакше повідомляємо
            if not RuleChunk.objects.filter(embedding_model=getattr(settings, "GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")).exists():
                raise CommandError("Корпус не проіндексовано Gemini embeddings. Запустіть index_traffic_rules.")
            emb_provider = GeminiEmbeddingProvider()
        elif mode == "retrieval_only":
            ai_provider = None
            has_gemini_idx = RuleChunk.objects.filter(
                embedding_model=getattr(settings, "GEMINI_EMBEDDING_MODEL", "gemini-embedding-001"),
                embedding__isnull=False,
            ).exists()
            if has_gemini_idx and getattr(settings, "GEMINI_API_KEY", "").strip():
                emb_provider = GeminiEmbeddingProvider()
            else:
                emb_provider = MockEmbeddingProvider()
        else:
            ai_provider = MockAIProvider()
            emb_provider = MockEmbeddingProvider()

        valid_db_points = set(RulePoint.objects.filter(is_active=True).values_list("number", flat=True))
        sections_by_num = {s.number: s for s in RuleSection.objects.all()}

        retrieval_cases = [c for c in cases if c["task_type"] in ("retrieval", "consultation")]
        answerable_ret = [c for c in retrieval_cases if not c.get("should_refuse")]
        refuse_cases = [c for c in retrieval_cases if c.get("should_refuse")]

        r1_hits = 0
        r3_hits = 0
        rk_hits = 0
        rr_sum = 0.0
        section_filter_ok = 0
        section_filter_total = 0

        retrieval_details = []
        for c in answerable_ret:
            sec_num = c.get("section_number")
            sec_id = sections_by_num[sec_num].id if sec_num in sections_by_num else None
            res = RuleRetriever.retrieve(
                c["query"],
                section_id=sec_id,
                top_k=top_k,
                embedding_provider=emb_provider,
            )
            codes = [ch.provision_code for ch in res.chunks]
            expected = set(c.get("expected_codes", []))

            first_rank = None
            for idx, code in enumerate(codes, start=1):
                if code in expected or any(exp in ch.text for exp in expected for ch in [res.chunks[idx - 1]]):
                    first_rank = idx
                    break

            if first_rank == 1:
                r1_hits += 1
            if first_rank is not None and first_rank <= 3:
                r3_hits += 1
            if first_rank is not None and first_rank <= top_k:
                rk_hits += 1
                rr_sum += 1.0 / first_rank

            if sec_num is not None:
                section_filter_total += 1
                if all(ch.section_number == sec_num for ch in res.chunks):
                    section_filter_ok += 1

            retrieval_details.append(
                {
                    "id": c["id"],
                    "expected": list(expected),
                    "retrieved": codes,
                    "first_rank": first_rank,
                    "max_vector_score": round(res.max_vector_score, 4),
                    "retrieval_mode": res.retrieval_mode,
                }
            )
            if mode == "gemini" and delay > 0:
                time.sleep(0.5)

        n_ret = max(1, len(answerable_ret))
        metrics: dict = {
            "mode": mode,
            "is_mock": mode == "mock" or getattr(emb_provider, "is_mock", False),
            "timestamp": timezone.now().isoformat(),
            "embedding_model": emb_provider.model_name,
            "ai_model": getattr(ai_provider, "model_name", None),
            "retrieval": {
                "cases_count": len(answerable_ret),
                "top_k": top_k,
                "recall_at_1": round(r1_hits / n_ret, 4),
                "recall_at_3": round(r3_hits / n_ret, 4),
                f"recall_at_{top_k}": round(rk_hits / n_ret, 4),
                "mrr": round(rr_sum / n_ret, 4),
                "section_filter_accuracy": round(
                    section_filter_ok / max(1, section_filter_total), 4
                ),
            },
        }

        # Якщо увімкнено LLM-оцінювання (mock або gemini)
        llm_latencies: list[int] = []
        llm_errors = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        citation_ok = 0
        unconfirmed_claim_cases = 0
        refusal_ok = 0
        valid_gen = 0
        exp_citation_ok = 0

        consult_cases = [c for c in cases if c["task_type"] == "consultation"]
        gen_cases = [c for c in cases if c["task_type"] == "generation"]
        exp_cases = [c for c in cases if c["task_type"] == "explanation"]

        llm_details = []
        if ai_provider is not None:
            # 1. Consultation (answerable + unanswerable)
            answerable_consult = [c for c in consult_cases if not c.get("should_refuse")]
            for c in consult_cases:
                sec_num = c.get("section_number")
                sec_id = sections_by_num[sec_num].id if sec_num in sections_by_num else None
                t0 = time.monotonic()
                try:
                    res = GeminiTutorService.consult(
                        user_query=c["query"],
                        section_id=sec_id,
                        provider=ai_provider,
                        embedding_provider=emb_provider,
                        return_meta=True,
                    )
                    dur = int((time.monotonic() - t0) * 1000)
                    llm_latencies.append(dur)
                    total_prompt_tokens += res.get("prompt_tokens", 0)
                    total_completion_tokens += res.get("completion_tokens", 0)

                    unverified = self._find_unverified_citations(res["answer"], valid_db_points)
                    if unverified:
                        unconfirmed_claim_cases += 1

                    if c.get("should_refuse"):
                        passed_refuse = (not res["sufficient_context"]) or self._refusal_detected(res["answer"])
                        if passed_refuse:
                            refusal_ok += 1
                    else:
                        expected_set = set(c.get("expected_codes", []))
                        cited = set(res.get("citations", []))
                        has_cite = bool(expected_set & cited) or any(e in res["answer"] for e in expected_set)
                        if has_cite:
                            citation_ok += 1

                    llm_details.append(
                        {
                            "id": c["id"],
                            "task": "consultation",
                            "sufficient_context": res["sufficient_context"],
                            "citations": res.get("citations", []),
                            "unverified_citations": unverified,
                            "duration_ms": dur,
                        }
                    )
                except AIError as exc:
                    llm_errors += 1
                    llm_details.append({"id": c["id"], "task": "consultation", "error": str(exc.detail)})

                if delay > 0:
                    time.sleep(delay)

            # Перевіряємо також відмову на out_of_corpus retrieval_only випадки при потребі
            # 2. Explanation cases
            for c in exp_cases:
                q_obj = Question.objects.filter(
                    text__icontains=c["question_search"], is_active=True
                ).prefetch_related("answers").first()
                if not q_obj:
                    continue
                wrong_opt = q_obj.answers.filter(is_correct=False).first() or q_obj.answers.first()
                t0 = time.monotonic()
                try:
                    res = GeminiTutorService.explain_mistake(
                        question_id=q_obj.id,
                        selected_option_id=wrong_opt.id,
                        provider=ai_provider,
                        embedding_provider=emb_provider,
                        return_meta=True,
                    )
                    dur = int((time.monotonic() - t0) * 1000)
                    llm_latencies.append(dur)
                    total_prompt_tokens += res.get("prompt_tokens", 0)
                    total_completion_tokens += res.get("completion_tokens", 0)
                    expected_set = set(c.get("expected_codes", []))
                    if (expected_set & set(res.get("citations", []))) or any(
                        e in res["explanation"] for e in expected_set
                    ):
                        exp_citation_ok += 1
                    llm_details.append(
                        {
                            "id": c["id"],
                            "task": "explanation",
                            "citations": res.get("citations", []),
                            "duration_ms": dur,
                        }
                    )
                except AIError as exc:
                    llm_errors += 1
                    llm_details.append({"id": c["id"], "task": "explanation", "error": str(exc.detail)})

                if delay > 0:
                    time.sleep(delay)

            # 3. Generation cases
            for c in gen_cases:
                sec = sections_by_num.get(c["section_number"])
                if not sec:
                    continue
                t0 = time.monotonic()
                try:
                    gen_q, ai_res = GeminiTutorService.generate_question(
                        section_id=sec.id,
                        provider=ai_provider,
                        return_meta=True,
                    )
                    dur = int((time.monotonic() - t0) * 1000)
                    llm_latencies.append(dur)
                    total_prompt_tokens += ai_res.prompt_tokens
                    total_completion_tokens += ai_res.completion_tokens
                    valid_gen += 1
                    llm_details.append(
                        {
                            "id": c["id"],
                            "task": "generation",
                            "valid": True,
                            "point": list(gen_q.rule_points.values_list("number", flat=True)),
                            "duration_ms": dur,
                        }
                    )
                    # Прибираємо тимчасове тестове питання після перевірки
                    gen_q.delete()
                except AIError as exc:
                    llm_errors += 1
                    llm_details.append(
                        {"id": c["id"], "task": "generation", "valid": False, "error": str(exc.detail)}
                    )

                if delay > 0:
                    time.sleep(delay)

            n_ans_consult = max(1, len(answerable_consult))
            n_refuse_consult = max(1, len([c for c in consult_cases if c.get("should_refuse")]))
            n_exp = max(1, len(exp_cases))
            n_gen = max(1, len(gen_cases))

            metrics["ai_quality"] = {
                "consultation_citation_accuracy": round(citation_ok / n_ans_consult, 4),
                "unconfirmed_citation_rate": round(unconfirmed_claim_cases / max(1, len(consult_cases)), 4),
                "unanswerable_refusal_rate": round(refusal_ok / n_refuse_consult, 4),
                "explanation_citation_accuracy": round(exp_citation_ok / n_exp, 4),
                "valid_question_generation_rate": round(valid_gen / n_gen, 4),
                "provider_errors": llm_errors,
                "avg_latency_ms": round(sum(llm_latencies) / max(1, len(llm_latencies)), 1),
                "max_latency_ms": max(llm_latencies) if llm_latencies else 0,
                "total_prompt_tokens": total_prompt_tokens,
                "total_completion_tokens": total_completion_tokens,
            }

        report = {
            "metrics": metrics,
            "retrieval_details": retrieval_details,
            "llm_details": llm_details,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.stdout.write(self.style.SUCCESS(f"Звіт оцінювання ({mode}) збережено у {out_path}"))
        self.stdout.write(json.dumps(metrics, ensure_ascii=False, indent=2))
