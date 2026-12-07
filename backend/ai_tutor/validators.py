from __future__ import annotations

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, ValidationError as PydanticValidationError

from ai_tutor.exceptions import AIInvalidResponseError, AIQuestionValidationError
from traffic_rules.models import RulePoint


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
