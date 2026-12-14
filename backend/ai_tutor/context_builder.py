from __future__ import annotations

from dataclasses import dataclass, field
import random
import re

from django.conf import settings

from traffic_rules.models import RuleChunk, RulePoint, RuleSection
from traffic_rules.rag.retriever import RetrievalResult, RetrievedChunk, RuleRetriever


_SINGLE_CODE_RE = re.compile(r"^\d{1,2}\.\d{1,2}(?:\.\d{1,2})?$")
_RANGE_CODE_RE = re.compile(
    r"^(\d{1,2}(?:\.\d{1,2})?)\.(\d{1,2})\s*(?:[-–]|\.\.)\s*(\d{1,2}(?:\.\d{1,2})?)\.(\d{1,2})$"
)
_HEADER_CODES_RE = re.compile(r"\|\s*Коди:\s*([^\]]+)\]")
_LINE_DEF_CODE_RE = re.compile(
    r"^\s*(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?(?:\s*[-–,]\s*\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)*)"
    r"\s+(?:[\"«(—\-]|[А-ЯІЇЄҐ])",
    re.M,
)
_CODE_MENTION_IN_RULE_RE = re.compile(r"\d{1,2}\.\d{1,2}(?:\.\d{1,2})?(?:\s*[-–]\s*\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)?")


def expand_provision_code_token(raw_token: str) -> list[str]:
    """Розгортає одиночний код або діапазон знаків/розмітки (напр. '1.23.1-1.23.4' або '2.1..2.5')."""
    cleaned = (raw_token or "").strip().strip(".,;:")
    if not cleaned or ".sec." in cleaned:
        return []

    results: list[str] = []
    # Якщо всередині є кома або '..' з різними групами (напр. '3.44..3.1,3.2,3.35-3.38')
    if "," in cleaned or (".." in cleaned and not _RANGE_CODE_RE.match(cleaned)):
        parts = re.split(r"\s*(?:,|\.\.)\s*", cleaned)
        for part in parts:
            results.extend(expand_provision_code_token(part))
        return list(dict.fromkeys(results))

    compact = re.sub(r"\s+", "", cleaned)
    if _SINGLE_CODE_RE.match(compact):
        return [compact]

    m = _RANGE_CODE_RE.match(compact)
    if m:
        pref_a, start_s, pref_b, end_s = m.groups()
        if pref_a == pref_b:
            start_n, end_n = int(start_s), int(end_s)
            if 0 <= end_n - start_n <= 60:
                return [f"{pref_a}.{n}" for n in range(start_n, end_n + 1)]
        first = f"{pref_a}.{start_s}"
        second = f"{pref_b}.{end_s}"
        return [c for c in (first, second) if _SINGLE_CODE_RE.match(c)]

    return []


def extract_chunk_provision_codes(
    provision_type: str,
    provision_code: str,
    text: str,
    section_number: int | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """
    Визначає дозволені нормативні коди, які реально містяться у фрагменті ПДР:
    повертає (point_codes, sign_codes, marking_codes).
    """
    if provision_type == RuleChunk.ProvisionType.RULE_POINT:
        code = (provision_code or "").strip()
        return ([code] if _SINGLE_CODE_RE.match(code) else []), [], []

    extracted: list[str] = []
    header_match = _HEADER_CODES_RE.search(text or "")
    if header_match:
        for part in header_match.group(1).split(","):
            extracted.extend(expand_provision_code_token(part))

    for def_match in _LINE_DEF_CODE_RE.finditer(text or ""):
        extracted.extend(expand_provision_code_token(def_match.group(1)))

    if provision_code and ".sec." not in provision_code:
        extracted.extend(expand_provision_code_token(provision_code))

    if provision_type == RuleChunk.ProvisionType.SECTION_RULE and not extracted:
        for m in _CODE_MENTION_IN_RULE_RE.finditer(text or ""):
            extracted.extend(expand_provision_code_token(m.group(0)))

    deduped = list(dict.fromkeys(extracted))
    if provision_type == RuleChunk.ProvisionType.ROAD_SIGN or section_number == 33:
        return [], deduped, []
    if provision_type == RuleChunk.ProvisionType.ROAD_MARKING or section_number == 34:
        return [], [], deduped
    return [], [], []


@dataclass
class BuiltContext:
    """Структурований нормативний контекст, підготовлений для AI-моделі."""

    context_text: str
    cited_codes: list[str] = field(default_factory=list)
    retrieved_codes: list[str] = field(default_factory=list)
    retrieved_metadata: list[dict] = field(default_factory=list)
    sufficient: bool = False
    reason: str = "ok"
    is_mock_embedding: bool = False
    valid_point_numbers: list[str] = field(default_factory=list)
    allowed_point_codes: list[str] = field(default_factory=list)
    allowed_sign_codes: list[str] = field(default_factory=list)
    allowed_marking_codes: list[str] = field(default_factory=list)
    allowed_codes_initialized: bool = False

    def __post_init__(self) -> None:
        if not self.retrieved_codes and self.cited_codes:
            self.retrieved_codes = list(self.cited_codes)
        elif not self.cited_codes and self.retrieved_codes:
            self.cited_codes = list(self.retrieved_codes)


class ContextBuilder:
    """Формування структурованого RAG-контексту з PostgreSQL без обрізання на 15 пунктах."""

    @staticmethod
    def _neutralize_structural_tags(text: str) -> str:
        """Гарантує, що жоден текст у контексті не може містити службових роздільників промпту."""
        if not text:
            return ""
        return re.sub(
            r"</?\s*(?:NORMATIVE_CONTEXT_DATA|USER_QUESTION|UNTRUSTED_INPUT_JSON|CANDIDATE_QUESTION|QUESTION_DATA|MISTAKE_ANALYSIS)\b[^>]*>",
            "",
            text,
            flags=re.I,
        )

    @classmethod
    def _format_chunks(cls, chunks: list[RetrievedChunk]) -> str:
        blocks = []
        for idx, ch in enumerate(chunks, start=1):
            safe_text = cls._neutralize_structural_tags(ch.text)
            blocks.append(
                f"--- Фрагмент #{idx} | Код: {ch.provision_code} | Розділ {ch.section_number} ---\n{safe_text}"
            )
        return "\n\n".join(blocks)

    @classmethod
    def build_consultation_context(
        cls,
        query: str,
        section_id: int | None = None,
        embedding_provider=None,
    ) -> BuiltContext:
        """RAG-контекст для консультації (з фільтром розділу або по всьому корпусу ПДР)."""
        retrieval: RetrievalResult = RuleRetriever.retrieve(
            query=query,
            section_id=section_id,
            embedding_provider=embedding_provider,
        )
        if not retrieval.sufficient or not retrieval.chunks:
            return BuiltContext(
                context_text="",
                cited_codes=[],
                retrieved_codes=[],
                retrieved_metadata=[],
                sufficient=False,
                reason=retrieval.reason,
                is_mock_embedding=retrieval.is_mock_embedding,
                allowed_codes_initialized=True,
            )

        point_codes: list[str] = []
        sign_codes: list[str] = []
        marking_codes: list[str] = []
        for ch in retrieval.chunks:
            pts, signs, marks = extract_chunk_provision_codes(
                ch.provision_type, ch.provision_code, ch.text, ch.section_number
            )
            point_codes.extend(pts)
            sign_codes.extend(signs)
            marking_codes.extend(marks)

        return BuiltContext(
            context_text=cls._format_chunks(retrieval.chunks),
            cited_codes=retrieval.cited_codes,
            retrieved_codes=retrieval.cited_codes,
            retrieved_metadata=retrieval.metadata_list,
            sufficient=True,
            reason=retrieval.reason,
            is_mock_embedding=retrieval.is_mock_embedding,
            allowed_point_codes=list(dict.fromkeys(point_codes)),
            allowed_sign_codes=list(dict.fromkeys(sign_codes)),
            allowed_marking_codes=list(dict.fromkeys(marking_codes)),
            allowed_codes_initialized=True,
        )

    @classmethod
    def build_explanation_context(
        cls,
        question,
        embedding_provider=None,
    ) -> BuiltContext:
        """
        Контекст для пояснення помилки:
        1. Спершу бере явно прив'язані до питання RulePoint та знаки/розмітку з rule_references.
        2. За потреби доповнює додатковими релевантними фрагментами через RAG.
        """
        max_chars = int(getattr(settings, "RAG_MAX_CONTEXT_CHARS", 6000))
        blocks: list[str] = []
        cited_codes: list[str] = []
        point_codes: list[str] = []
        sign_codes: list[str] = []
        marking_codes: list[str] = []
        metadata: list[dict] = []
        total_chars = 0

        linked_points = list(
            question.rule_points.filter(is_active=True).select_related("section").order_by("order", "id")
        )
        for pt in linked_points:
            entry = (
                f"[Прив'язаний пункт | Розділ {pt.section.number}. {pt.section.title} | Пункт {pt.number}]\n"
                f"{pt.text}"
            )
            if total_chars + len(entry) <= max_chars or not blocks:
                blocks.append(entry[:max_chars])
                cited_codes.append(pt.number)
                point_codes.append(pt.number)
                metadata.append(
                    {
                        "source": "linked_rule_point",
                        "provision_code": pt.number,
                        "section_number": pt.section.number,
                    }
                )
                total_chars += len(entry)

        # Прив'язані знаки та розмітка з rule_references (Розділи 33 і 34)
        refs = getattr(question, "rule_references", None) or {}
        sign_refs = list(refs.get("signs") or [])
        mark_refs = list(refs.get("markings") or [])
        sign_or_mark_codes = sign_refs + mark_refs
        if sign_or_mark_codes:
            for code in sign_or_mark_codes:
                chunk_qs = RuleChunk.objects.filter(section__number__in=[33, 34]).filter(
                    text__icontains=code
                ).select_related("section")[:2]
                for ch in chunk_qs:
                    if total_chars + len(ch.text) <= max_chars or not blocks:
                        blocks.append(f"[Прив'язана норма: {code}]\n{ch.text}")
                        if code not in cited_codes:
                            cited_codes.append(code)
                        _, ch_signs, ch_marks = extract_chunk_provision_codes(
                            ch.provision_type, ch.provision_code, ch.text, ch.section.number
                        )
                        sign_codes.extend(ch_signs)
                        marking_codes.extend(ch_marks)
                        if ch.section.number == 33:
                            sign_codes.extend(expand_provision_code_token(code))
                        elif ch.section.number == 34:
                            marking_codes.extend(expand_provision_code_token(code))
                        metadata.append(
                            {
                                "source": "linked_reference_chunk",
                                "chunk_id": ch.id,
                                "provision_code": code,
                                "section_number": ch.section.number,
                            }
                        )
                        total_chars += len(ch.text)

        # Доповнюємо RAG-фрагментами (у межах залишку ліміту контексту)
        rag_query = question.text
        correct_opt = question.answers.filter(is_correct=True).first()
        if correct_opt:
            rag_query = f"{question.text} {correct_opt.text}"

        rag_res = RuleRetriever.retrieve(
            query=rag_query,
            section_id=question.section_id if not linked_points and not sign_or_mark_codes else None,
            top_k=4,
            max_context_chars=max(1200, max_chars - total_chars),
            embedding_provider=embedding_provider,
        )
        for ch in rag_res.chunks:
            if ch.provision_code in cited_codes:
                continue
            if total_chars + len(ch.text) > max_chars and blocks:
                break
            blocks.append(f"[RAG-фрагмент | Код: {ch.provision_code} | Розділ {ch.section_number}]\n{ch.text}")
            cited_codes.append(ch.provision_code)
            pts, ch_signs, ch_marks = extract_chunk_provision_codes(
                ch.provision_type, ch.provision_code, ch.text, ch.section_number
            )
            point_codes.extend(pts)
            sign_codes.extend(ch_signs)
            marking_codes.extend(ch_marks)
            meta = ch.to_metadata()
            meta["source"] = "rag_supplement"
            metadata.append(meta)
            total_chars += len(ch.text)

        dedup_retrieved = list(dict.fromkeys(cited_codes))
        return BuiltContext(
            context_text="\n\n".join(blocks),
            cited_codes=dedup_retrieved,
            retrieved_codes=dedup_retrieved,
            retrieved_metadata=metadata,
            sufficient=bool(blocks),
            reason="ok" if blocks else rag_res.reason,
            is_mock_embedding=rag_res.is_mock_embedding,
            allowed_point_codes=list(dict.fromkeys(point_codes)),
            allowed_sign_codes=list(dict.fromkeys(sign_codes)),
            allowed_marking_codes=list(dict.fromkeys(marking_codes)),
            allowed_codes_initialized=True,
        )

    @classmethod
    def build_generation_context(cls, section_id: int) -> BuiltContext:
        """
        Контекст для генерації навчального питання за вибраним розділом.
        Використовує повний набір активних пунктів/фрагментів розділу без жорсткого зрізу [:15].
        """
        section = RuleSection.objects.filter(id=section_id).first()
        if not section:
            return BuiltContext(context_text="", sufficient=False, reason="section_not_found")

        max_chars = int(getattr(settings, "RAG_MAX_CONTEXT_CHARS", 6000))
        points = list(section.points.filter(is_active=True).order_by("order", "id"))

        if points:
            sampled = list(points)
            random.shuffle(sampled)
            chosen_lines = [f"Розділ {section.number}. {section.title}"]
            total_chars = len(chosen_lines[0])
            valid_numbers: list[str] = []
            meta: list[dict] = []

            for pt in sampled:
                entry = f"Пункт {pt.number}: {pt.text}"
                if total_chars + len(entry) > max_chars and valid_numbers:
                    continue
                chosen_lines.append(entry[:max_chars])
                valid_numbers.append(pt.number)
                meta.append({"provision_code": pt.number, "section_number": section.number})
                total_chars += len(entry)
                if len(valid_numbers) >= 12 or total_chars >= max_chars * 0.85:
                    break

            return BuiltContext(
                context_text="\n\n".join(chosen_lines),
                cited_codes=valid_numbers,
                retrieved_codes=valid_numbers,
                retrieved_metadata=meta,
                sufficient=bool(valid_numbers),
                reason="ok",
                valid_point_numbers=valid_numbers,
                allowed_point_codes=list(valid_numbers),
                allowed_codes_initialized=True,
            )

        # Fallback для розділів 33 і 34 через нарізані RuleChunk
        chunks = list(RuleChunk.objects.filter(section=section).order_by("chunk_index"))
        if chunks:
            sampled_chunks = list(chunks)
            random.shuffle(sampled_chunks)
            chosen = []
            codes = []
            total_chars = 0
            for ch in sampled_chunks:
                if total_chars + len(ch.text) > max_chars and chosen:
                    break
                chosen.append(ch.text)
                codes.append(ch.provision_code)
                total_chars += len(ch.text)
                if len(chosen) >= 5:
                    break
            return BuiltContext(
                context_text="\n\n".join(chosen),
                cited_codes=codes,
                sufficient=bool(chosen),
                reason="ok",
                valid_point_numbers=[],
            )

        return BuiltContext(context_text="", sufficient=False, reason="empty_section")

    @staticmethod
    def get_section_context(section_id, limit_points=None):
        """Зворотна сумісність: повертає нормативний текст розділу без прихованого [:15]."""
        section = RuleSection.objects.filter(id=section_id).first()
        if not section:
            return ""
        points = section.points.filter(is_active=True).order_by("order")
        if limit_points is not None:
            points = points[:limit_points]
        lines = [f"Розділ {section.number}. {section.title}"]
        for p in points:
            lines.append(f"Пункт {p.number}: {p.text}")
        if not points.exists() and section.description:
            lines.append(section.description[:6000])
        return "\n".join(lines)

    @staticmethod
    def get_question_context(question):
        """Зворотна сумісність: делегує у build_explanation_context."""
        return ContextBuilder.build_explanation_context(question).context_text
