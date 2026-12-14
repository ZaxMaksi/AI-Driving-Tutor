from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, ValidationError as PydanticValidationError

from ai_tutor.context_builder import (
    BuiltContext,
    expand_provision_code_token,
    extract_chunk_provision_codes,
)
from ai_tutor.exceptions import AIInvalidResponseError, AIQuestionValidationError
from traffic_rules.models import RuleChunk, RulePoint


class GeminiAnswerOptionWire(BaseModel):
    text: str = Field(description="Текст варіанта відповіді")
    is_correct: bool = Field(description="Чи є цей варіант відповіді правильним")


class GeminiQuestionWireSchema(BaseModel):
    """Схема для Gemini response_schema (без additionalProperties: false, яке не підтримується API)."""

    text: str = Field(description="Текст навчального питання")
    explanation: str = Field(
        description="Вичерпне офіційне пояснення правильної відповіді з посиланням на ПДР"
    )
    rule_point_number: str = Field(
        description="Номер пункту ПДР, на якому базується питання (наприклад, '1.10' або '12.4')"
    )
    answers: list[GeminiAnswerOptionWire] = Field(
        description="Список від 3 до 4 унікальних варіантів відповідей, з яких РІВНО один правильний"
    )


class GeminiVerificationWireSchema(BaseModel):
    """Схема верифікації для Gemini response_schema."""

    is_supported: bool = Field(description="Чи повністю підтверджується правильна відповідь текстом ПДР")
    reason: str = Field(description="Коротке обґрунтування результату перевірки")


class GeneratedAnswerOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=500, description="Текст варіанта відповіді")
    is_correct: bool = Field(description="Чи є цей варіант відповіді правильним")


class GeneratedQuestionSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=15, max_length=1000, description="Текст навчального питання")
    explanation: str = Field(
        min_length=20,
        max_length=2000,
        description="Вичерпне офіційне пояснення правильної відповіді з посиланням на ПДР",
    )
    rule_point_number: str = Field(
        min_length=2,
        max_length=30,
        description="Номер пункту ПДР, на якому базується питання (наприклад, '1.10' або '12.4')",
    )
    answers: list[GeneratedAnswerOption] = Field(
        description="Список від 3 до 4 унікальних варіантів відповідей, з яких РІВНО один правильний"
    )


class QuestionVerificationSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_supported: bool = Field(description="Чи повністю підтверджується правильна відповідь текстом ПДР")
    reason: str = Field(min_length=3, max_length=500, description="Коротке обґрунтування результату перевірки")


@dataclass
class ValidatedGeneratedQuestion:
    parsed: GeneratedQuestionSchema
    rule_point: RulePoint
    normalized_point_number: str


@dataclass
class CitationValidationResult:
    """Результат перевірки нормативних посилань у згенерованій відповіді моделі."""

    retrieved_codes: list[str] = field(default_factory=list)
    model_cited_codes: list[str] = field(default_factory=list)
    verified_citations: list[str] = field(default_factory=list)
    rejected_out_of_context: list[str] = field(default_factory=list)
    rejected_nonexistent: list[str] = field(default_factory=list)
    is_refusal: bool = False
    is_grounded: bool = False


_CITATION_CODE_TOKEN = r"\d{1,2}\.\d{1,2}(?:\.\d{1,2})?"
_CITATION_SUBITEM_SUFFIX = r"(?:\s*[\(«\"']?[а-яіїєґ][\)\"'»]?)?"
_CITATION_CHAIN = (
    rf"{_CITATION_CODE_TOKEN}{_CITATION_SUBITEM_SUFFIX}"
    rf"(?:\s*(?:,|та|і|й|або|/)\s*{_CITATION_CODE_TOKEN}{_CITATION_SUBITEM_SUFFIX})*"
)
_UNIT_AFTER_CODE_RE = re.compile(
    r"^\s*(?:мм|см|м\b|км|т\b|тонн|кг|л\b|літр|с\b|сек|хв|год|%|проміле|квт)\b",
    re.I,
)
_POINT_CITE_RE = re.compile(
    rf"(?<![а-яіїєґa-z0-9.])(?:п\.|пп\.|підпункт\w*|пункт\w*)\s*(?:№\s*)?({_CITATION_CHAIN})",
    re.I,
)
_SIGN_CITE_RE = re.compile(
    rf"(?<![а-яіїєґa-z0-9])(?:дорожн\w+\s+знак\w*|знак\w*|табличк\w*)\s*(?:№\s*)?[«\"']?({_CITATION_CHAIN})",
    re.I,
)
_MARKING_CITE_RE = re.compile(
    rf"(?<![а-яіїєґa-z0-9])(?:дорожн\w+\s+розмітк\w*|розмітк\w*|ліні\w+(?:\s+розмітки)?)\s*(?:№\s*)?[«\"']?({_CITATION_CHAIN})",
    re.I,
)
_STRUCTURED_SOURCE_RE = re.compile(
    r"(?:використані\s+норми(?:\s+пдр)?|нормативні\s+джерела|прив'язана\s+норма|\[код(?:и)?)\s*:\s*([^\n\]]+)",
    re.I,
)
_EXTRACT_CODE_RE = re.compile(rf"({_CITATION_CODE_TOKEN})")

_STRONG_REFUSAL_MARKERS = (
    "немає достатньої нормативної підстави",
    "немає достатньої підстави",
    "не знайдено достатньої нормативної підстави",
    "не вдалося підтвердити наданим нормативним контекстом",
    "не дає однозначної відповіді",
    "неможливо надати відповідь",
    "неможливо відповісти на",
    "не містить інформації про",
    "не міститься інформації про",
    "не містить відомостей про",
    "не міститься відомостей про",
    "відсутня інформація про",
    "відсутні відомості про",
    "не регулюється наданими",
    "не встановлює розмір",
    "поза межами наданого контексту",
)

_GENERAL_REFUSAL_MARKERS = (
    "не знайдено",
    "немає достатньої",
    "немає інформації",
    "немає відомостей",
    "недостатньо відомостей",
    "недостатньо контексту",
    "недостатніх підстав",
    "не містить",
    "не регулюється",
    "не встановлено",
    "відсутня інформація",
    "відсутні будь-які відомості",
    "не маю права вигадувати",
    "не вдалося знайти",
)


class CitationValidator:
    """
    Сувора серверна перевірка нормативних посилань у відповідях AI:
    відокремлює пошукову видачу (retrieved_codes) від фактично використаних
    моделлю та підтверджених у БД і переданому контексті норм (verified_citations).
    """

    @staticmethod
    def extract_model_references(text: str) -> list[tuple[str, str]]:
        """Повертає список пар (kind, code), де kind in {'point', 'sign', 'marking', 'any'}."""
        if not text:
            return []

        found: list[tuple[int, str, str]] = []
        pattern_specs = (
            ("point", _POINT_CITE_RE),
            ("sign", _SIGN_CITE_RE),
            ("marking", _MARKING_CITE_RE),
            ("any", _STRUCTURED_SOURCE_RE),
        )
        for kind, pattern in pattern_specs:
            for match in pattern.finditer(text):
                chain_str = match.group(1)
                chain_start = match.start(1)
                for code_m in _EXTRACT_CODE_RE.finditer(chain_str):
                    code = code_m.group(1)
                    abs_end = chain_start + code_m.end()
                    if _UNIT_AFTER_CODE_RE.match(text[abs_end : abs_end + 16]):
                        continue
                    found.append((chain_start + code_m.start(), kind, code))

        found.sort(key=lambda item: item[0])
        deduped: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for _, kind, code in found:
            key = (kind, code)
            if key not in seen:
                seen.add(key)
                deduped.append(key)
        return deduped

    @staticmethod
    def _load_db_sign_and_marking_codes(
        need_signs: bool,
        need_markings: bool,
    ) -> tuple[set[str], set[str]]:
        db_signs: set[str] = set()
        db_markings: set[str] = set()
        sections: list[int] = []
        if need_signs:
            sections.append(33)
        if need_markings:
            sections.append(34)
        if not sections:
            return db_signs, db_markings

        chunk_rows = RuleChunk.objects.filter(
            document__is_active=True,
            section__number__in=sections,
        ).values_list("provision_type", "provision_code", "text", "section__number")

        for prov_type, prov_code, ch_text, sec_num in chunk_rows:
            _, signs, marks = extract_chunk_provision_codes(prov_type, prov_code, ch_text, sec_num)
            db_signs.update(signs)
            db_markings.update(marks)
        return db_signs, db_markings

    @classmethod
    def validate_response_citations(
        cls,
        text: str,
        built_ctx: BuiltContext | None = None,
        *,
        allowed_codes: list[str] | None = None,
    ) -> CitationValidationResult:
        low_text = (text or "").lower()
        strong_refusal = any(marker in low_text for marker in _STRONG_REFUSAL_MARKERS)

        if built_ctx is not None:
            retrieved_codes = list(built_ctx.retrieved_codes or built_ctx.cited_codes)
            if built_ctx.allowed_codes_initialized:
                ctx_points = set(built_ctx.allowed_point_codes)
                ctx_signs = set(built_ctx.allowed_sign_codes)
                ctx_markings = set(built_ctx.allowed_marking_codes)
            else:
                expanded: list[str] = []
                for raw_c in retrieved_codes:
                    expanded.extend(expand_provision_code_token(raw_c))
                ctx_points = set(expanded)
                ctx_signs = set(expanded)
                ctx_markings = set(expanded)
        else:
            retrieved_codes = list(allowed_codes or [])
            expanded = []
            for raw_c in retrieved_codes:
                expanded.extend(expand_provision_code_token(raw_c))
            ctx_points = set(expanded)
            ctx_signs = set(expanded)
            ctx_markings = set(expanded)

        refs = cls.extract_model_references(text or "")
        model_cited_codes = list(dict.fromkeys(code for _, code in refs))
        candidate_codes = set(model_cited_codes)

        db_points: set[str] = set()
        if candidate_codes:
            db_points = set(
                RulePoint.objects.filter(
                    section__document__is_active=True,
                    number__in=candidate_codes,
                    is_active=True,
                ).values_list("number", flat=True)
            )

        need_signs = any(kind in ("sign", "any") for kind, _ in refs)
        need_markings = any(kind in ("marking", "any") for kind, _ in refs)
        db_signs, db_markings = cls._load_db_sign_and_marking_codes(need_signs, need_markings)

        verified: list[str] = []
        out_of_ctx: list[str] = []
        nonexistent: list[str] = []

        for kind, code in refs:
            if kind == "point":
                in_db = code in db_points
                in_ctx = in_db and (code in ctx_points)
            elif kind == "sign":
                in_db = code in db_signs
                in_ctx = in_db and (code in ctx_signs)
            elif kind == "marking":
                in_db = code in db_markings
                in_ctx = in_db and (code in ctx_markings)
            else:
                in_db = (code in db_points) or (code in db_signs) or (code in db_markings)
                in_ctx = (
                    (code in db_points and code in ctx_points)
                    or (code in db_signs and code in ctx_signs)
                    or (code in db_markings and code in ctx_markings)
                )

            if in_db and in_ctx:
                if code not in verified:
                    verified.append(code)
            elif in_db and not in_ctx:
                if code not in out_of_ctx and code not in verified:
                    out_of_ctx.append(code)
            else:
                if code not in nonexistent and code not in verified:
                    nonexistent.append(code)

        # Очищуємо out_of_ctx від кодів, які вже були підтверджені іншим типом у контексті
        out_of_ctx = [c for c in out_of_ctx if c not in verified]
        nonexistent = [c for c in nonexistent if c not in verified and c not in out_of_ctx]

        is_refusal = strong_refusal or (
            not verified and any(marker in low_text for marker in _GENERAL_REFUSAL_MARKERS)
        )
        if is_refusal:
            verified = []

        return CitationValidationResult(
            retrieved_codes=retrieved_codes,
            model_cited_codes=model_cited_codes,
            verified_citations=verified,
            rejected_out_of_context=out_of_ctx,
            rejected_nonexistent=nonexistent,
            is_refusal=is_refusal,
            is_grounded=(not is_refusal) and bool(verified),
        )


def normalize_option_text(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "").strip().lower())
    return collapsed.strip(" .!?;:")


@dataclass(frozen=True)
class NumericFact:
    """Нормалізоване числове твердження з канонічною одиницею вимірювання (якщо вона є)."""

    value: Decimal
    unit: str | None
    raw: str


_EDITORIAL_NOTE_RE = re.compile(r"\{[^{}]*\}")
_PROVISION_REF_MASK_RE = re.compile(
    r"(?<![а-яіїєґa-z0-9.])"
    r"(?:п\.|пп\.|підпункт\w*|пункт\w*|дорожн\w+\s+знак\w*|знак\w*|табличк\w*|дорожн\w+\s+розмітк\w*|розмітк\w*|ліні\w+)"
    r"\s*(?:№\s*)?[«\"']?\d{1,2}\.\d{1,2}(?:\.\d{1,2})?"
    r"(?:\s*(?:[-–,]|та|і|й|або)\s*\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)*",
    re.I,
)
_CROSS_REF_POINT_RE = re.compile(
    r"(?<![а-яіїєґa-z0-9.])(?:п\.|пп\.|підпункт\w*|пункт\w*)\s*(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)",
    re.I,
)

# Важливо: довші та складені одиниці стоять перед короткими ('км/год' перед 'км' і 'год'; 'мм'/'см' перед 'м')
_UNIT_SPECS: tuple[tuple[str, str], ...] = (
    ("km_h", r"км\s*[/\\]\s*год\.?|км\s*[/\\]\s*г\.?|кілометр\w*\s+(?:на|за)\s+годин\w*"),
    ("cm3", r"см[³3]\b|куб\.?\s*см\.?|кубічн\w*\s+сантиметр\w*"),
    ("mm", r"мм\.?(?![а-яіїєґ0-9])|міліметр\w*"),
    ("cm", r"см\.?(?![а-яіїєґ0-9³3])|сантиметр\w*"),
    ("km", r"км\.?(?![а-яіїєґ0-9/\\])|кілометр\w*"),
    ("m", r"м\.?(?![а-яіїєґ0-9/\\³3])|метр\w*"),
    ("s", r"сек\.?(?![а-яіїєґ0-9])|секунд\w*|с\.?(?![а-яіїєґ0-9³3])"),
    ("min", r"хв\.?(?![а-яіїєґ0-9])|хвилин\w*"),
    ("h", r"годин\w*|год\.?(?![а-яіїєґ0-9])"),
    ("day", r"діб\b|доб[аиуі]\b|дн(?:і|ів|ям|ями|ях)\b|день\b"),
    ("year", r"рок(?:ів|и|у|ам|ами|ах)\b|рік\b|р\.(?![а-яіїєґ0-9])"),
    ("percent", r"%|відсотк\w*|відсоток\b|процент\w*"),
    ("kg", r"кг\.?(?![а-яіїєґ0-9])|кілограм\w*"),
    ("t", r"тонн\w*|т\.?(?![а-яіїєґ0-9])"),
    ("l", r"літр\w*|л\.?(?![а-яіїєґ0-9])"),
    ("kw", r"квт\.?(?![а-яіїєґ0-9])|кіловат\w*"),
    ("deg", r"°|градус\w*"),
    ("promille", r"‰|проміле\b"),
)

_COMBINED_UNIT_PATTERN = "|".join(f"(?P<u_{name}>{pat})" for name, pat in _UNIT_SPECS)
_UNIT_ONLY_RE = re.compile(rf"^(?:{_COMBINED_UNIT_PATTERN})$", re.I)

_NUM_TOKEN_PATTERN = r"\d{1,3}(?:[\s\u00a0]\d{3})+|\d+(?:[.,]\d+)?"
_MEASURED_EXPR_RE = re.compile(
    rf"(?<!\d)(?:від\s+)?(?P<n1>{_NUM_TOKEN_PATTERN})"
    rf"(?:\s*(?P<sep>[-–—]|до|і|та|,)\s*(?P<n2>{_NUM_TOKEN_PATTERN}))?"
    rf"\s*(?P<unit>{_COMBINED_UNIT_PATTERN})",
    re.I,
)
_WORD_NUMERALS: tuple[tuple[str, Decimal], ...] = (
    (r"(?:один|одного|одній|однієї|одному|кожний|кожного|кожну)", Decimal("1")),
    (r"(?:два|дві|двох|двом)", Decimal("2")),
    (r"(?:три|трьох|трьом)", Decimal("3")),
    (r"(?:чотири|чотирьох)", Decimal("4")),
    (r"(?:п'ять|п'яти)", Decimal("5")),
    (r"(?:шість|шести)", Decimal("6")),
    (r"(?:десять|десяти)", Decimal("10")),
)
_WORD_MEASURED_RE = re.compile(
    rf"\b(?P<word>{'|'.join(pat for pat, _ in _WORD_NUMERALS)})\s+(?P<unit>{_COMBINED_UNIT_PATTERN})",
    re.I,
)
_BARE_NUM_RE = re.compile(rf"(?<![\d.])({_NUM_TOKEN_PATTERN})(?![\d.])")

_QUESTION_UNIT_HINTS: tuple[tuple[str, str], ...] = (
    ("km_h", r"км\s*[/\\]\s*год|кілометр\w*\s+(?:на|за)\s+годин"),
    ("mm", r"\bмм\b|міліметр"),
    ("cm3", r"см[³3]|куб\.?\s*см|кубічн\w*\s+сантиметр"),
    ("cm", r"\bсм\b|сантиметр"),
    ("km", r"\bкм\b(?![\s/\\]*год)|кілометр\w*(?!\s+(?:на|за)\s+годин)"),
    ("m", r"\bметр\w*|\bу\s+м\b"),
    ("s", r"\bсекунд\w*|\bсек\b"),
    ("min", r"\bхвилин\w*|\bхв\b"),
    ("h", r"\bгодин\w*"),
    ("year", r"\bрок(?:ів|и|у)\b|\bрік\b"),
    ("percent", r"%|відсотк|процент"),
    ("kg", r"\bкілограм\w*|\bкг\b"),
    ("t", r"\bтонн\w*"),
    ("l", r"\bлітр\w*"),
    ("kw", r"\bкіловат\w*|\bквт\b"),
    ("deg", r"градус"),
    ("promille", r"проміле|‰"),
)


def _parse_decimal_token(raw_num: str) -> Decimal | None:
    cleaned = re.sub(r"[\s\u00a0]+", "", (raw_num or "")).replace(",", ".")
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    normalized = val.normalize()
    # Decimal('50').normalize() -> Decimal('5E+1'), тому приводимо через фіксований формат без зайвих нулів
    text = format(val, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return Decimal(text or "0")


def _canonical_unit_from_match(unit_text: str) -> str | None:
    m = _UNIT_ONLY_RE.match((unit_text or "").strip())
    if not m:
        return None
    for key, val in m.groupdict().items():
        if val is not None and key.startswith("u_"):
            return key[2:]
    return None


def _prepare_text_for_numeric_scan(text: str) -> str:
    without_notes = _EDITORIAL_NOTE_RE.sub(" ", text or "")
    return _PROVISION_REF_MASK_RE.sub(" ", without_notes)


def extract_numeric_facts(text: str, *, include_word_numerals: bool = False) -> list[NumericFact]:
    """
    Виділяє числові факти разом із канонічною одиницею вимірювання (або unit=None для голих чисел),
    враховуючи діапазони ('4-6 м', 'від 4 до 6 м'), десяткові роздільники ('1,6' / '1.6') та розряди ('3 500').
    """
    cleaned = _prepare_text_for_numeric_scan(text)
    facts: list[NumericFact] = []
    covered_spans: list[tuple[int, int]] = []

    for m in _MEASURED_EXPR_RE.finditer(cleaned):
        unit = _canonical_unit_from_match(m.group("unit"))
        v1 = _parse_decimal_token(m.group("n1"))
        if v1 is not None and unit is not None:
            facts.append(NumericFact(value=v1, unit=unit, raw=m.group(0).strip()))
        if m.group("n2"):
            v2 = _parse_decimal_token(m.group("n2"))
            if v2 is not None and unit is not None:
                facts.append(NumericFact(value=v2, unit=unit, raw=m.group(0).strip()))
        covered_spans.append((m.start(), m.end()))

    if include_word_numerals:
        for m in _WORD_MEASURED_RE.finditer(cleaned):
            unit = _canonical_unit_from_match(m.group("unit"))
            word_low = m.group("word").lower()
            if unit is None:
                continue
            for pat, dec_val in _WORD_NUMERALS:
                if re.fullmatch(pat, word_low):
                    facts.append(NumericFact(value=dec_val, unit=unit, raw=m.group(0).strip()))
                    break

    for m in _BARE_NUM_RE.finditer(cleaned):
        pos_s, pos_e = m.span(1)
        if any(cs <= pos_s and pos_e <= ce for cs, ce in covered_spans):
            continue
        val = _parse_decimal_token(m.group(1))
        if val is not None:
            facts.append(NumericFact(value=val, unit=None, raw=m.group(1).strip()))

    deduped: list[NumericFact] = []
    seen: set[tuple[Decimal, str | None]] = set()
    for f in facts:
        key = (f.value, f.unit)
        if key not in seen:
            seen.add(key)
            deduped.append(f)
    return deduped


def _infer_single_question_unit(question_text: str) -> str | None:
    cleaned = _prepare_text_for_numeric_scan(question_text).lower()
    matched_units: list[str] = []
    for unit_code, pat in _QUESTION_UNIT_HINTS:
        if re.search(pat, cleaned, flags=re.I) and unit_code not in matched_units:
            matched_units.append(unit_code)
    return matched_units[0] if len(matched_units) == 1 else None


def _extract_stems(text: str, *, distinctive_only: bool = False) -> set[str]:
    stop = {
        "який", "яка", "яке", "які", "що", "як", "чи", "для", "при", "під",
        "час", "згідно", "пдр", "україни", "пункт", "пункту", "водій", "водію",
        "правило", "правил", "відповідно", "дорожнього", "руху", "транспортного",
        "засобу", "засобів", "дозволено", "дозволяється", "заборонено", "забороняється",
        "повинен", "повинна", "повинні", "можна", "треба", "цього", "цих",
    }
    if distinctive_only:
        stop |= {
            "швидкість", "швидкості", "швидкістю", "відстань", "відстані",
            "максимальна", "максимальною", "мінімальна", "мінімальною",
            "більше", "більш", "менше", "менш", "ближче", "далі", "межах",
            "становить", "складає", "скільки", "якою", "якій", "якому",
            "метр", "метра", "метрів", "кілометрів", "годину", "секунд",
            "хвилин", "відсотків", "тонн", "кілограмів", "міліметрів",
        }
    cleaned = _EDITORIAL_NOTE_RE.sub(" ", text or "")
    words = re.findall(r"[а-яіїєґa-z0-9]+", cleaned.lower())
    stems: set[str] = set()
    for w in words:
        if w.isdigit() or w in stop or len(w) < 4:
            continue
        stem = w[:5] if len(w) >= 6 else w[:4]
        if distinctive_only and stem in {"швидк", "відст", "макси", "мінім", "транс", "дорож"}:
            continue
        stems.add(stem)
    return stems


def _split_normative_subclauses(point_text: str) -> list[str]:
    """Розбиває пункт ПДР з підпунктами (а), б), ...) або окремими абзацами/реченнями на смислові положення."""
    cleaned = _EDITORIAL_NOTE_RE.sub(" ", point_text or "").strip()
    paragraphs = [p.strip() for p in re.split(r"\n+", cleaned) if p.strip()]
    clauses: list[str] = []
    for para in paragraphs:
        if len(paragraphs) == 1:
            sents = [s.strip() for s in re.split(r"(?<=[.;])\s+", para) if s.strip()]
            clauses.extend(sents if len(sents) > 1 else [para])
        else:
            clauses.append(para)
    return clauses or [cleaned]


class QuestionGenerationValidator:
    """Багаторівнева детермінована та семантична валідація згенерованих AI-питань."""

    MIN_OPTIONS = 3
    MAX_OPTIONS = 4

    @classmethod
    def parse_and_validate(
        cls,
        *,
        raw_json_text: str,
        section_id: int,
        allowed_point_numbers: list[str] | None = None,
        context_text: str = "",
    ) -> ValidatedGeneratedQuestion:
        # 1. Розбір JSON та сувора Pydantic-схема
        try:
            data = json.loads(raw_json_text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise AIInvalidResponseError(
                "Модель повернула некоректний JSON при генерації питання.",
                log_status="validation_failed",
            ) from exc

        try:
            parsed = GeneratedQuestionSchema.model_validate(data)
        except PydanticValidationError as exc:
            raise AIQuestionValidationError(
                f"Структура згенерованого питання не відповідає схемі: {exc.errors()[0].get('msg', 'помилка схеми')}"
            ) from exc

        # 2. Структурна валідація варіантів відповідей
        if not (cls.MIN_OPTIONS <= len(parsed.answers) <= cls.MAX_OPTIONS):
            raise AIQuestionValidationError(
                f"Неприпустима кількість варіантів відповіді ({len(parsed.answers)}). Потрібно від {cls.MIN_OPTIONS} до {cls.MAX_OPTIONS}."
            )

        normalized_seen: set[str] = set()
        for ans in parsed.answers:
            clean_txt = ans.text.strip()
            if not clean_txt:
                raise AIQuestionValidationError("Варіант відповіді не може бути порожнім.")
            norm = normalize_option_text(clean_txt)
            if not norm:
                raise AIQuestionValidationError("Варіант відповіді не містить змістовного тексту.")
            if norm in normalized_seen:
                raise AIQuestionValidationError("Виявлено дублікати варіантів відповідей після нормалізації.")
            normalized_seen.add(norm)

        correct_answers = [a for a in parsed.answers if a.is_correct]
        if len(correct_answers) != 1:
            raise AIQuestionValidationError(
                f"Має бути рівно один правильний варіант відповіді (отримано: {len(correct_answers)})."
            )

        # 3. Перевірка існування пункту ПДР у БД
        point_number = parsed.rule_point_number.strip().rstrip(".")
        if not re.match(r"^\d{1,2}\.\d{1,2}(?:\.\d{1,2})?$", point_number):
            raise AIQuestionValidationError(
                f"Некоректний формат номера пункту ПДР: '{parsed.rule_point_number}'."
            )

        rule_point = RulePoint.objects.filter(
            section_id=section_id,
            number=point_number,
            is_active=True,
        ).select_related("section").first()

        if not rule_point:
            raise AIQuestionValidationError(
                f"Пункт ПДР '{point_number}' не існує у вибраному розділі бази даних."
            )

        if allowed_point_numbers and point_number not in allowed_point_numbers:
            raise AIQuestionValidationError(
                f"Пункт ПДР '{point_number}' не входив до наданого нормативного контексту."
            )

        # 4. Визначення суворої нормативної підстави питання (конкретний пункт + лише явно пов'язані ним норми)
        correct_text = correct_answers[0].text
        authoritative_points = cls._resolve_authoritative_points(
            primary_point=rule_point,
            question_text=parsed.text,
            explanation_text=parsed.explanation,
            allowed_point_numbers=allowed_point_numbers,
        )
        cls._validate_numeric_consistency(
            parsed=parsed,
            correct_text=correct_text,
            primary_point=rule_point,
            authoritative_points=authoritative_points,
        )

        # Перевірка семантичної/лексичної спорідненості з пунктом (якщо це не mock-шаблон)
        if not parsed.text.startswith("[Mock-режим]"):
            auth_combined_text = "\n".join(pt.text for pt in authoritative_points)
            q_stems = _extract_stems(f"{parsed.text} {correct_text}")
            p_stems = _extract_stems(auth_combined_text)
            overlap = q_stems & p_stems
            if len(overlap) < 1 and len(p_stems) >= 3:
                raise AIQuestionValidationError(
                    f"Зміст згенерованого питання не узгоджується з текстом пункту {point_number} ПДР."
                )

        return ValidatedGeneratedQuestion(
            parsed=parsed,
            rule_point=rule_point,
            normalized_point_number=point_number,
        )

    @staticmethod
    def _resolve_authoritative_points(
        *,
        primary_point: RulePoint,
        question_text: str,
        explanation_text: str,
        allowed_point_numbers: list[str] | None,
    ) -> list[RulePoint]:
        """
        Формує нормативну підставу конкретного питання:
        сам заявлений пункт ПДР + ЛИШЕ ті пункти, на які є пряме нормативне відсилання
        у тексті самого primary_point (без редакційних приміток) І які водночас присутні
        в дозволеному контексті та явно згадані в питанні/поясненні.
        Сусідні пункти розділу ніколи не додаються автоматично.
        """
        points = [primary_point]
        clean_primary = _EDITORIAL_NOTE_RE.sub(" ", primary_point.text or "")
        cross_refs_in_rule = {
            m.group(1)
            for m in _CROSS_REF_POINT_RE.finditer(clean_primary)
            if m.group(1) != primary_point.number
        }
        if not cross_refs_in_rule:
            return points

        mentioned_by_ai = {
            m.group(1)
            for m in _CROSS_REF_POINT_RE.finditer(f"{question_text}\n{explanation_text}")
        }
        linked_codes = cross_refs_in_rule & mentioned_by_ai
        if allowed_point_numbers is not None:
            linked_codes &= set(allowed_point_numbers)

        if linked_codes:
            extra_pts = list(
                RulePoint.objects.filter(
                    section__document_id=primary_point.section.document_id,
                    number__in=linked_codes,
                    is_active=True,
                )
            )
            points.extend(extra_pts)
        return points

    @classmethod
    def _validate_numeric_consistency(
        cls,
        *,
        parsed: GeneratedQuestionSchema,
        correct_text: str,
        primary_point: RulePoint,
        authoritative_points: list[RulePoint],
    ) -> None:
        """
        Перевіряє числові значення та одиниці вимірювання строго відносно нормативної підстави питання
        (без використання сусідніх пунктів розділу) та захищає від підміни змісту між різними положеннями.
        """
        auth_text = "\n".join(pt.text for pt in authoritative_points)
        auth_facts = extract_numeric_facts(auth_text, include_word_numerals=True)
        auth_measured_pairs: set[tuple[Decimal, str]] = {
            (f.value, f.unit) for f in auth_facts if f.unit is not None
        }
        auth_all_values: set[Decimal] = {f.value for f in auth_facts}

        answer_facts = extract_numeric_facts(correct_text, include_word_numerals=False)
        inferred_q_unit = _infer_single_question_unit(parsed.text)

        for claim in answer_facts:
            if claim.unit is not None:
                if (claim.value, claim.unit) not in auth_measured_pairs:
                    raise AIQuestionValidationError(
                        f"Правильна відповідь містить числову норму '{claim.raw}', "
                        f"яка (з урахуванням одиниці вимірювання) не підтверджується пунктом {primary_point.number} ПДР."
                    )
                cls._verify_numeric_meaning_alignment(
                    parsed=parsed,
                    claim_value=claim.value,
                    claim_unit=claim.unit,
                    claim_raw=claim.raw,
                    primary_point=primary_point,
                    authoritative_points=authoritative_points,
                )
            else:
                if inferred_q_unit is not None and auth_measured_pairs:
                    if (claim.value, inferred_q_unit) not in auth_measured_pairs:
                        raise AIQuestionValidationError(
                            f"Числове значення '{claim.raw}' не відповідає одиниці вимірювання або нормі пункту {primary_point.number} ПДР."
                        )
                    cls._verify_numeric_meaning_alignment(
                        parsed=parsed,
                        claim_value=claim.value,
                        claim_unit=inferred_q_unit,
                        claim_raw=claim.raw,
                        primary_point=primary_point,
                        authoritative_points=authoritative_points,
                    )
                elif claim.value not in auth_all_values:
                    raise AIQuestionValidationError(
                        f"Правильна відповідь містить число '{claim.raw}', відсутнє у пункті {primary_point.number} ПДР."
                    )

        # Також перевіряємо вимірювані числа у поясненні (за винятком чисел зі свідомо неправильних дистракторів)
        distractor_measured: set[tuple[Decimal, str]] = set()
        for opt in parsed.answers:
            if not opt.is_correct:
                for df in extract_numeric_facts(opt.text):
                    if df.unit is not None:
                        distractor_measured.add((df.value, df.unit))

        for exp_claim in extract_numeric_facts(parsed.explanation):
            if exp_claim.unit is not None:
                pair = (exp_claim.value, exp_claim.unit)
                if pair not in auth_measured_pairs and pair not in distractor_measured:
                    raise AIQuestionValidationError(
                        f"Пояснення містить непідтверджену числову норму '{exp_claim.raw}' поза межами пункту {primary_point.number} ПДР."
                    )

    @staticmethod
    def _verify_numeric_meaning_alignment(
        *,
        parsed: GeneratedQuestionSchema,
        claim_value: Decimal,
        claim_unit: str,
        claim_raw: str,
        primary_point: RulePoint,
        authoritative_points: list[RulePoint],
    ) -> None:
        """
        Запобігає хибним збігам, коли число присутнє в кількох підпунктах або сусідніх пунктах з іншим змістом
        (наприклад, 30 м для зупинки маршруток замість 10 м для пішохідного переходу в п. 15.9,
        або 50 км/год при буксируванні замість 50 км/год у населених пунктах за п. 12.4).
        """
        if parsed.text.startswith("[Mock-режим]"):
            return

        q_distinct_stems = _extract_stems(parsed.text, distinctive_only=True)
        if not q_distinct_stems:
            return

        # 1. Перевірка між підпунктами/положеннями всередині самого пункту (напр., п. 12.6 або п. 15.9)
        subclauses: list[str] = []
        for pt in authoritative_points:
            subclauses.extend(_split_normative_subclauses(pt.text))

        if len(subclauses) > 1:
            measured_subs: list[tuple[set[tuple[Decimal, str]], set[str]]] = []
            preamble_stems: set[str] = set()
            for idx, sub in enumerate(subclauses):
                sub_facts = extract_numeric_facts(sub, include_word_numerals=True)
                sub_measured = {(f.value, f.unit) for f in sub_facts if f.unit is not None}
                sub_stems = _extract_stems(sub, distinctive_only=True)
                if not sub_measured:
                    if idx == 0:
                        preamble_stems |= sub_stems
                    continue
                measured_subs.append((sub_measured, sub_stems))

            if len(measured_subs) > 1:
                matching_overlaps: list[int] = []
                competing_overlaps: list[int] = []
                for i, (sub_measured, sub_stems) in enumerate(measured_subs):
                    other_stems = set().union(
                        *(s for j, (_, s) in enumerate(measured_subs) if j != i)
                    )
                    discriminative_stems = (sub_stems - preamble_stems - other_stems) or (
                        sub_stems - preamble_stems
                    )
                    ov = len(q_distinct_stems & discriminative_stems)
                    if (claim_value, claim_unit) in sub_measured:
                        matching_overlaps.append(ov)
                    else:
                        competing_overlaps.append(ov)

                if (
                    matching_overlaps
                    and competing_overlaps
                    and max(matching_overlaps) == 0
                    and max(competing_overlaps) >= 1
                ):
                    raise AIQuestionValidationError(
                        f"Числова норма '{claim_raw}' у пункті {primary_point.number} стосується іншого положення, "
                        "ніж те, про яке запитується."
                    )

        # 2. Перевірка між різними пунктами одного розділу з однаковим числом, але різним предметом регулювання
        auth_ids = {pt.id for pt in authoritative_points}
        auth_distinct_stems = _extract_stems(
            "\n".join(pt.text for pt in authoritative_points), distinctive_only=True
        )
        if auth_distinct_stems and len(q_distinct_stems & auth_distinct_stems) == 0:
            sibling_points = RulePoint.objects.filter(
                section_id=primary_point.section_id,
                is_active=True,
            ).exclude(id__in=auth_ids)
            for sib in sibling_points:
                sib_pairs = {
                    (f.value, f.unit)
                    for f in extract_numeric_facts(sib.text, include_word_numerals=True)
                    if f.unit is not None
                }
                if (claim_value, claim_unit) in sib_pairs:
                    sib_stems = _extract_stems(sib.text, distinctive_only=True)
                    if len(q_distinct_stems & sib_stems) >= 1:
                        raise AIQuestionValidationError(
                            f"Числова норма '{claim_raw}' взята зі змісту сусіднього пункту {sib.number}, "
                            f"а не заявленого пункту {primary_point.number} ПДР."
                        )
