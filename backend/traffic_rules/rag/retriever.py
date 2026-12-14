from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import F, Q
from pgvector.django import CosineDistance

from ai_tutor.exceptions import AIError, AITimeoutError
from ai_tutor.providers import get_embedding_provider
from traffic_rules.models import RuleChunk, RuleDocument

logger = logging.getLogger(__name__)

_STOP_WORDS = {
    "що", "як", "чи", "про", "при", "для", "від", "або", "та", "на", "по",
    "до", "за", "із", "зі", "у", "в", "з", "і", "й", "не", "це", "які",
    "яка", "який", "яке", "яких", "яким", "де", "коли", "хто", "можна",
    "треба", "повинен", "повинні", "має", "мають", "бути", "під", "час",
    "також", "якщо", "лише", "тільки", "відповідно", "згідно", "пдр",
    "правила", "правил", "україни", "дорожнього", "руху", "скажіть", "поясніть",
}

_SYNONYM_PREFIXES = (
    ("поворотник", "покажчик повороту"),
    ("мига", "миготливий"),
    ("блима", "миготливий"),
    ("морга", "миготливий"),
    ("кругов", "круговий рух"),
    ("кільц", "круговий рух"),
    ("зебр", "пішохідний перехід"),
    ("автобан", "автомагістраль"),
    ("автокрісл", "дитячі утримуючі системи"),
    ("дитин", "дітей"),
    ("п'ян", "алкогольного сп'яніння"),
    ("алкогол", "алкогольного сп'яніння"),
    ("телефон", "засобами зв'язку"),
    ("мобільн", "засобами зв'язку"),
    ("гальм", "гальмова система"),
    ("дтп", "дорожньо-транспортної пригоди"),
    ("аварійк", "аварійна світлова сигналізація"),
    ("стоп", "проїзд без зупинки заборонено"),
    ("світлофор", "сигнали світлофора"),
    ("даі", "поліцейським регулювальник"),
    ("поліці", "поліцейським"),
    ("колі", "трамвайна колія"),
    ("швидк", "швидкість руху"),
    ("протектор", "висота малюнка протектора шини"),
    ("лікарн", "лікувального закладу"),
    ("трактор", "тракторів самохідних машин"),
)


@dataclass
class RetrievedChunk:
    chunk_id: int
    section_number: int
    section_title: str
    provision_type: str
    provision_code: str
    chunk_index: int
    title: str
    text: str
    vector_score: float
    lexical_score: float
    exact_code_match: bool
    final_score: float

    def to_metadata(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "section_number": self.section_number,
            "provision_type": self.provision_type,
            "provision_code": self.provision_code,
            "chunk_index": self.chunk_index,
            "vector_score": round(self.vector_score, 4),
            "lexical_score": round(self.lexical_score, 4),
            "exact_code_match": self.exact_code_match,
            "final_score": round(self.final_score, 4),
        }


@dataclass
class RetrievalResult:
    normalized_query: str
    chunks: list[RetrievedChunk] = field(default_factory=list)
    sufficient: bool = False
    reason: str = "no_results"
    retrieval_mode: str = "hybrid"
    embedding_model: str = ""
    is_mock_embedding: bool = False
    max_score: float = 0.0
    max_vector_score: float = 0.0
    error_message: str = ""

    @property
    def cited_codes(self) -> list[str]:
        return list(dict.fromkeys(c.provision_code for c in self.chunks))

    @property
    def metadata_list(self) -> list[dict]:
        return [c.to_metadata() for c in self.chunks]


def normalize_query(raw_query: str) -> tuple[str, list[str], list[str], list[str]]:
    """
    Нормалізує запит користувача без спотворення змісту,
    повертаючи (normalized_text, explicit_codes, search_stems, numeric_tokens).
    """
    cleaned = re.sub(r"\s+", " ", (raw_query or "").strip())
    cleaned = cleaned.replace("’", "'").replace("`", "'")

    explicit_codes = list(
        dict.fromkeys(re.findall(r"\b(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\b", cleaned))
    )

    # Легке синонімічне розширення лише для пошукового запиту (з урахуванням відмінків)
    words_lower = re.findall(r"[а-яіїєґa-z0-9'’\-]+", cleaned.lower())
    expansions: list[str] = []
    matched_prefixes: set[str] = set()
    for w in words_lower:
        for pref, exp in _SYNONYM_PREFIXES:
            if w.startswith(pref) and pref not in matched_prefixes:
                expansions.append(exp)
                matched_prefixes.add(pref)

    expanded_query = f"{cleaned} {' '.join(expansions)}".strip() if expansions else cleaned

    all_tokens = re.findall(r"[а-яіїєґa-z0-9']+", expanded_query.lower())
    stems: list[str] = []
    numeric_tokens: list[str] = []

    for tok in all_tokens:
        if tok.isdigit() and len(tok) >= 1:
            numeric_tokens.append(tok)
            continue
        if tok in _STOP_WORDS or len(tok) < 3:
            continue
        stem = tok[:5] if len(tok) >= 6 else tok[:4] if len(tok) >= 5 else tok
        if stem not in stems:
            stems.append(stem)

    # Додаємо десяткові числа типу 1,6 / 1.6 / 3,5 як лексичні маркери
    for num in re.findall(r"\b\d+[.,]\d+\b", cleaned):
        if num not in numeric_tokens:
            numeric_tokens.append(num)
            numeric_tokens.append(num.replace(".", ","))
            numeric_tokens.append(num.replace(",", "."))

    return expanded_query, explicit_codes, stems, list(dict.fromkeys(numeric_tokens))


def _compute_lexical_score(
    chunk_text: str,
    chunk_title: str,
    stems: list[str],
    numeric_tokens: list[str],
) -> tuple[float, int]:
    hay = f"{chunk_title}\n{chunk_text}".lower()
    if not stems and not numeric_tokens:
        return 0.0, 0

    stem_hits = sum(1 for s in stems if s in hay)
    num_hits = sum(1 for n in numeric_tokens if re.search(rf"(?<!\d){re.escape(n)}(?!\d)", hay))

    denom = max(1.0, len(stems) * 1.0 + len(numeric_tokens) * 1.2)
    raw = (stem_hits * 1.0 + num_hits * 1.2) / denom
    return min(1.0, raw), stem_hits + num_hits


def _matches_explicit_code(chunk: RuleChunk, explicit_codes: list[str]) -> bool:
    if not explicit_codes:
        return False
    if chunk.provision_code in explicit_codes:
        return True
    for code in explicit_codes:
        if re.search(rf"(?:Пункт|Коди:|^)\s*{re.escape(code)}\b", chunk.text, flags=re.M):
            return True
    return False


class RuleRetriever:
    """Гібридний RAG-пошуковик по фрагментах ПДР (pgvector cosine + лексичний/кодний пошук)."""

    @classmethod
    def retrieve(
        cls,
        query: str,
        *,
        section_id: int | None = None,
        top_k: int | None = None,
        min_similarity: float | None = None,
        max_context_chars: int | None = None,
        embedding_provider=None,
    ) -> RetrievalResult:
        top_k = int(top_k or getattr(settings, "RAG_TOP_K", 6))
        max_context_chars = int(max_context_chars or getattr(settings, "RAG_MAX_CONTEXT_CHARS", 6000))
        configured_min_sim = float(
            min_similarity if min_similarity is not None else getattr(settings, "RAG_MIN_SIMILARITY", 0.64)
        )

        normalized_query, explicit_codes, stems, numeric_tokens = normalize_query(query)
        if not normalized_query or (not explicit_codes and not stems and not numeric_tokens):
            return RetrievalResult(
                normalized_query=normalized_query,
                sufficient=False,
                reason="empty_or_non_informative_query",
            )

        active_doc = RuleDocument.objects.filter(is_active=True).first()
        if not active_doc:
            return RetrievalResult(
                normalized_query=normalized_query,
                sufficient=False,
                reason="no_active_document",
            )

        base_qs = RuleChunk.objects.filter(document=active_doc).select_related("section", "rule_point")
        if section_id is not None:
            base_qs = base_qs.filter(section_id=section_id)

        if not base_qs.exists():
            return RetrievalResult(
                normalized_query=normalized_query,
                sufficient=False,
                reason="no_chunks_indexed",
            )

        emb_provider = embedding_provider or get_embedding_provider()
        is_mock = bool(getattr(emb_provider, "is_mock", False))
        emb_model = getattr(emb_provider, "model_name", "")

        effective_min_sim = min(configured_min_sim, 0.20) if is_mock else configured_min_sim

        # 1. Векторний пошук по сумісній моделі embeddings
        vector_candidates: dict[int, tuple[RuleChunk, float]] = {}
        vector_qs = base_qs.filter(embedding_model=emb_model, embedding__isnull=False)
        retrieval_mode = "hybrid"

        if vector_qs.exists():
            try:
                emb_res = emb_provider.embed_texts([normalized_query], task_type="RETRIEVAL_QUERY")
                query_vec = emb_res.vectors[0]
                vec_rows = (
                    vector_qs.annotate(distance=CosineDistance("embedding", query_vec))
                    .order_by("distance")[: max(top_k * 5, 25)]
                )
                for chunk in vec_rows:
                    dist = float(getattr(chunk, "distance", 1.0) or 1.0)
                    sim = max(0.0, min(1.0, 1.0 - dist))
                    vector_candidates[chunk.id] = (chunk, sim)
            except AITimeoutError as exc:
                logger.warning("Таймаут embedding-провайдера під час retrieval: %s", exc)
                return RetrievalResult(
                    normalized_query=normalized_query,
                    sufficient=False,
                    reason="embedding_timeout",
                    retrieval_mode="error",
                    embedding_model=emb_model,
                    is_mock_embedding=is_mock,
                    error_message=str(exc.detail),
                )
            except AIError as exc:
                logger.error("Помилка embedding-провайдера під час retrieval: %s", exc)
                return RetrievalResult(
                    normalized_query=normalized_query,
                    sufficient=False,
                    reason="embedding_error",
                    retrieval_mode="error",
                    embedding_model=emb_model,
                    is_mock_embedding=is_mock,
                    error_message=str(exc),
                )
            except Exception as exc:
                logger.error("Несподівана помилка embedding під час retrieval: %s", exc)
                return RetrievalResult(
                    normalized_query=normalized_query,
                    sufficient=False,
                    reason="embedding_error",
                    retrieval_mode="error",
                    embedding_model=emb_model,
                    is_mock_embedding=is_mock,
                    error_message="Помилка сервісу векторного пошуку.",
                )
        else:
            # Якщо корпус ще не проіндексовано цією моделлю (напр., mock у тестах без переіндексації)
            retrieval_mode = "lexical_fallback"
            logger.warning(
                "Відсутні векторні індекси для моделі '%s' — використовується лексичний пошук.",
                emb_model,
            )

        # 2. Лексичний та точний кодний пошук для доповнення кандидатів
        lex_q = Q()
        if explicit_codes:
            lex_q |= Q(provision_code__in=explicit_codes)
            for code in explicit_codes:
                lex_q |= Q(text__icontains=code)
        for s in stems[:8]:
            lex_q |= Q(text__icontains=s)
        for n in numeric_tokens[:4]:
            lex_q |= Q(text__icontains=n)

        lex_chunks = list(base_qs.filter(lex_q)[:60]) if lex_q else []

        merged_chunks: dict[int, RuleChunk] = {cid: ch for cid, (ch, _) in vector_candidates.items()}
        for ch in lex_chunks:
            merged_chunks.setdefault(ch.id, ch)

        if not merged_chunks:
            return RetrievalResult(
                normalized_query=normalized_query,
                sufficient=False,
                reason="no_results",
                retrieval_mode=retrieval_mode,
                embedding_model=emb_model,
                is_mock_embedding=is_mock,
            )

        # 3. Ранжування кандидатів
        scored: list[tuple[RetrievedChunk, int]] = []
        for cid, ch in merged_chunks.items():
            vec_sim = vector_candidates[cid][1] if cid in vector_candidates else 0.0
            lex_score, hit_count = _compute_lexical_score(ch.text, ch.title, stems, numeric_tokens)
            exact_match = _matches_explicit_code(ch, explicit_codes)
            code_boost = 0.35 if exact_match else 0.0

            if retrieval_mode == "hybrid":
                final_score = (0.82 * vec_sim) + (0.18 * lex_score) + code_boost
            else:
                final_score = lex_score + code_boost

            scored.append(
                (
                    RetrievedChunk(
                        chunk_id=ch.id,
                        section_number=ch.section.number,
                        section_title=ch.section.title,
                        provision_type=ch.provision_type,
                        provision_code=ch.provision_code,
                        chunk_index=ch.chunk_index,
                        title=ch.title,
                        text=ch.text,
                        vector_score=vec_sim,
                        lexical_score=lex_score,
                        exact_code_match=exact_match,
                        final_score=final_score,
                    ),
                    hit_count,
                )
            )

        scored.sort(key=lambda item: item[0].final_score, reverse=True)
        best_chunk, best_hits = scored[0]
        max_vec = max(item[0].vector_score for item in scored)

        # 4. Перевірка порогу релевантності: захист від підстановки випадкових фрагментів
        if retrieval_mode == "hybrid":
            is_relevant = (
                best_chunk.exact_code_match
                or (best_chunk.vector_score >= effective_min_sim and (best_hits >= 1 or best_chunk.vector_score >= effective_min_sim + 0.12))
                or (best_chunk.lexical_score >= 0.45 and best_hits >= 2)
            )
        else:
            is_relevant = best_chunk.exact_code_match or (best_chunk.lexical_score >= 0.35 and best_hits >= 2)

        if not is_relevant:
            return RetrievalResult(
                normalized_query=normalized_query,
                chunks=[],
                sufficient=False,
                reason="low_relevance",
                retrieval_mode=retrieval_mode,
                embedding_model=emb_model,
                is_mock_embedding=is_mock,
                max_score=best_chunk.final_score,
                max_vector_score=max_vec,
            )

        # 5. Відбір top-k з дедуплікацією та дотриманням ліміту контексту
        selected: list[RetrievedChunk] = []
        seen_keys: set[tuple[str, str, int]] = set()
        total_chars = 0

        for item, hits in scored:
            if len(selected) >= top_k:
                break
            if retrieval_mode == "hybrid":
                min_item_score = max(0.32, effective_min_sim - 0.12)
                if not item.exact_code_match and item.vector_score < min_item_score and item.lexical_score < 0.35:
                    continue
            else:
                if not item.exact_code_match and hits < 1:
                    continue

            dedup_key = (item.provision_type, item.provision_code, item.chunk_index)
            if dedup_key in seen_keys:
                continue
            if selected and total_chars + len(item.text) > max_context_chars:
                continue

            seen_keys.add(dedup_key)
            selected.append(item)
            total_chars += len(item.text)

        return RetrievalResult(
            normalized_query=normalized_query,
            chunks=selected,
            sufficient=bool(selected),
            reason="ok" if selected else "low_relevance",
            retrieval_mode=retrieval_mode,
            embedding_model=emb_model,
            is_mock_embedding=is_mock,
            max_score=best_chunk.final_score,
            max_vector_score=max_vec,
        )
