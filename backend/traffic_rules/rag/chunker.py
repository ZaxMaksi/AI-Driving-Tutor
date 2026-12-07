from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from traffic_rules.models import RuleChunk, RuleDocument, RulePoint, RuleSection

CHUNK_MAX_CHARS = 1400
SIGN_CHUNK_MAX_CHARS = 1100

_CODE_HEAD_RE = re.compile(
    r"^(\d+\.\d+(?:\.\d+)?(?:\s*[-–,]\s*\d+\.\d+(?:\.\d+)?)*)\b"
)


@dataclass
class ChunkSpec:
    """Специфікація одного нормативного фрагмента ПДР перед індексацією."""

    section: RuleSection
    rule_point: RulePoint | None
    provision_type: str
    provision_code: str
    chunk_index: int
    title: str
    text: str
    char_count: int
    token_estimate: int
    source_hash: str
    document_version: str


def estimate_tokens(text: str) -> int:
    """Орієнтовна оцінка кількості токенів для українського нормативного тексту."""
    return max(1, len(text) // 4)


def compute_chunk_hash(
    document_sha256: str,
    provision_type: str,
    provision_code: str,
    chunk_index: int,
    text: str,
) -> str:
    payload = f"{document_sha256}|{provision_type}|{provision_code}|{chunk_index}|{text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _split_large_table(table_text: str, max_chars: int) -> list[str]:
    """Розбиває велику Markdown-таблицю за рядками, зберігаючи заголовок таблиці."""
    lines = [ln for ln in table_text.splitlines() if ln.strip()]
    if len(lines) <= 3 or len(table_text) <= max_chars:
        return [table_text]

    header_lines = lines[:2] if len(lines) >= 2 and "---" in lines[1] else lines[:1]
    body_lines = lines[len(header_lines):]
    header_block = "\n".join(header_lines)

    parts: list[str] = []
    current = [header_block]
    current_len = len(header_block)

    for row in body_lines:
        if current_len + len(row) + 1 > max_chars and len(current) > 1:
            parts.append("\n".join(current))
            current = [header_block, row]
            current_len = len(header_block) + len(row) + 1
        else:
            current.append(row)
            current_len += len(row) + 1

    if len(current) > 1 or not parts:
        parts.append("\n".join(current))
    return parts


def _split_long_paragraph(paragraph: str, max_chars: int) -> list[str]:
    """Розбиває наддовгий абзац по межах речень без розриву слів."""
    if len(paragraph) <= max_chars:
        return [paragraph]
    if paragraph.lstrip().startswith("|"):
        return _split_large_table(paragraph, max_chars)

    sentences = re.split(r"(?<=[.;!?])\s+", paragraph)
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for sent in sentences:
        if not sent:
            continue
        if buf_len + len(sent) + 1 > max_chars and buf:
            chunks.append(" ".join(buf))
            buf = [sent]
            buf_len = len(sent)
        else:
            buf.append(sent)
            buf_len += len(sent) + 1
    if buf:
        chunks.append(" ".join(buf))
    return chunks


def _group_blocks(blocks: list[str], max_chars: int) -> list[str]:
    """Об'єднує послідовні абзаци у фрагменти до max_chars без розриву речень."""
    expanded: list[str] = []
    for blk in blocks:
        blk = blk.strip()
        if not blk:
            continue
        if len(blk) > max_chars:
            expanded.extend(_split_long_paragraph(blk, max_chars))
        else:
            expanded.append(blk)

    grouped: list[str] = []
    current: list[str] = []
    current_len = 0

    for blk in expanded:
        add_len = len(blk) + (2 if current else 0)
        if current and current_len + add_len > max_chars:
            grouped.append("\n\n".join(current))
            current = [blk]
            current_len = len(blk)
        else:
            current.append(blk)
            current_len += add_len

    if current:
        grouped.append("\n\n".join(current))
    return grouped


def chunk_rule_point(document: RuleDocument, point: RulePoint) -> list[ChunkSpec]:
    """Формує один або декілька структурованих фрагментів для пункту ПДР."""
    section = point.section
    header = f"[Розділ {section.number}. {section.title} | Пункт {point.number}]"
    raw_text = point.text.strip()

    if len(raw_text) <= CHUNK_MAX_CHARS:
        body_parts = [raw_text]
    else:
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", raw_text) if p.strip()]
        body_parts = _group_blocks(paragraphs, CHUNK_MAX_CHARS)

    specs: list[ChunkSpec] = []
    total_parts = len(body_parts)
    for idx, body in enumerate(body_parts):
        part_tag = f" (частина {idx + 1}/{total_parts})" if total_parts > 1 else ""
        full_text = f"{header}{part_tag}\n{body}"
        specs.append(
            ChunkSpec(
                section=section,
                rule_point=point,
                provision_type=RuleChunk.ProvisionType.RULE_POINT,
                provision_code=point.number,
                chunk_index=idx,
                title=f"Пункт {point.number}{part_tag}",
                text=full_text,
                char_count=len(full_text),
                token_estimate=estimate_tokens(full_text),
                source_hash=compute_chunk_hash(
                    document.sha256,
                    RuleChunk.ProvisionType.RULE_POINT,
                    point.number,
                    idx,
                    full_text,
                ),
                document_version=document.version,
            )
        )
    return specs


def _short_code_label(codes: list[str], fallback: str) -> str:
    if not codes:
        return fallback[:40]
    if len(codes) == 1:
        return codes[0][:40]
    label = f"{codes[0]}..{codes[-1]}"
    return label[:40]


def chunk_section_description(document: RuleDocument, section: RuleSection) -> list[ChunkSpec]:
    """
    Розбиває текстові розділи без окремих RulePoint (напр. Розділ 33 «Дорожні знаки»
    та Розділ 34 «Дорожня розмітка») на семантично цілісні фрагменти зі збереженням кодів.
    """
    raw = (section.description or "").strip()
    if not raw:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
    base_type = (
        RuleChunk.ProvisionType.ROAD_SIGN
        if section.number == 33
        else RuleChunk.ProvisionType.ROAD_MARKING
        if section.number == 34
        else RuleChunk.ProvisionType.SECTION_RULE
    )
    type_label = (
        "Дорожні знаки"
        if section.number == 33
        else "Дорожня розмітка"
        if section.number == 34
        else section.title
    )

    # Групуємо абзаци по групах знаків/розмітки до SIGN_CHUNK_MAX_CHARS
    groups: list[tuple[list[str], list[str]]] = []
    cur_paras: list[str] = []
    cur_codes: list[str] = []
    cur_len = 0

    for para in paragraphs:
        # Якщо це підзаголовок категорії знаків (напр. "1. Попереджувальні знаки"), починаємо нову групу
        is_group_heading = bool(re.match(r"^\d+\.\s+[А-ЯІЇЄҐ]", para)) and len(para) < 90
        m = _CODE_HEAD_RE.match(para)
        code = m.group(1).replace(" ", "") if m else None

        para_parts = _split_long_paragraph(para, SIGN_CHUNK_MAX_CHARS) if len(para) > SIGN_CHUNK_MAX_CHARS else [para]
        for sub_para in para_parts:
            add_len = len(sub_para) + (2 if cur_paras else 0)
            if cur_paras and (is_group_heading or cur_len + add_len > SIGN_CHUNK_MAX_CHARS):
                groups.append((cur_paras, cur_codes))
                cur_paras = [sub_para]
                cur_codes = [code] if code else []
                cur_len = len(sub_para)
            else:
                cur_paras.append(sub_para)
                if code:
                    cur_codes.append(code)
                cur_len += add_len

    if cur_paras:
        groups.append((cur_paras, cur_codes))

    specs: list[ChunkSpec] = []
    for idx, (paras, codes) in enumerate(groups):
        prov_type = base_type if codes else RuleChunk.ProvisionType.SECTION_RULE
        base_code = _short_code_label(codes, f"{section.number}.sec.{idx}")

        code_info = f" | Коди: {', '.join(codes[:8])}" if codes else ""
        header = f"[Розділ {section.number}. {section.title} ({type_label}){code_info}]"
        full_text = f"{header}\n" + "\n\n".join(paras)
        title = f"Розділ {section.number}: {base_code}"[:255]

        specs.append(
            ChunkSpec(
                section=section,
                rule_point=None,
                provision_type=prov_type,
                provision_code=base_code,
                chunk_index=idx,
                title=title,
                text=full_text,
                char_count=len(full_text),
                token_estimate=estimate_tokens(full_text),
                source_hash=compute_chunk_hash(
                    document.sha256,
                    prov_type,
                    base_code,
                    idx,
                    full_text,
                ),
                document_version=document.version,
            )
        )
    return specs


def build_corpus_chunks(document: RuleDocument) -> list[ChunkSpec]:
    """Генерує повний перелік фрагментів для чинного нормативного документа ПДР."""
    all_specs: list[ChunkSpec] = []
    sections = document.sections.prefetch_related("points").order_by("number")

    for section in sections:
        active_points = list(section.points.filter(is_active=True).order_by("order", "id"))
        if active_points:
            for pt in active_points:
                all_specs.extend(chunk_rule_point(document, pt))
        elif section.description:
            all_specs.extend(chunk_section_description(document, section))

    return all_specs
