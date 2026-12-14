from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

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


def _extract_numeric_claims(text: str) -> list[str]:
    """Виділяє вимірювані числові норми (км/год, м, мм, см, т, %) для перевірки за контекстом."""
    patterns = [
        r"\b(\d+(?:[.,]\d+)?)\s*(?:км/год|км\\год|м\b|мм\b|см\b|т\b|%)",
    ]
    claims: list[str] = []
    low = text.lower()
    for pat in patterns:
        for m in re.finditer(pat, low):
            claims.append(m.group(0).replace(" ", ""))
    return list(dict.fromkeys(claims))


def _normalize_numeric_token(claim: str) -> str:
    return claim.replace(",", ".").replace(" ", "").lower()


def _extract_stems(text: str) -> set[str]:
    stop = {
        "який", "яка", "яке", "які", "що", "як", "чи", "для", "при", "під",
        "час", "згідно", "пдр", "україни", "пункт", "пункту", "водій", "водію",
        "правило", "правил", "відповідно", "дорожнього", "руху", "транспортного",
        "засобу", "дозволено", "заборонено", "повинен",
    }
    words = re.findall(r"[а-яіїєґa-z0-9]+", text.lower())
    stems: set[str] = set()
    for w in words:
        if w in stop or len(w) < 4:
            continue
        stems.add(w[:5] if len(w) >= 6 else w[:4])
    return stems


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

        # 4. Перевірка узгодженості відповіді з контекстом ПДР (числові факти + змістовний зв'язок)
        correct_text = correct_answers[0].text
        authoritative_text = f"{rule_point.text}\n{context_text}"
        auth_norm_num = _normalize_numeric_token(authoritative_text)
        auth_digits = set(re.findall(r"\b\d+(?:[.,]\d+)?\b", authoritative_text.replace(",", ".")))

        for claim in _extract_numeric_claims(correct_text):
            norm_claim = _normalize_numeric_token(claim)
            num_only = re.match(r"\d+(?:\.\d+)?", norm_claim)
            num_str = num_only.group(0) if num_only else ""
            if norm_claim not in auth_norm_num and num_str not in auth_digits:
                raise AIQuestionValidationError(
                    f"Правильна відповідь містить числову норму '{claim}', не підтверджену пунктом {point_number} ПДР."
                )

        # Перевірка семантичної/лексичної спорідненості з пунктом (якщо це не mock-шаблон)
        if not parsed.text.startswith("[Mock-режим]"):
            q_stems = _extract_stems(f"{parsed.text} {correct_text}")
            p_stems = _extract_stems(rule_point.text)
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
