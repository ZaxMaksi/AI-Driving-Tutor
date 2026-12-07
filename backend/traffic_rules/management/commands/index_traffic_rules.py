import time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from ai_tutor.exceptions import AIRateLimitError
from ai_tutor.providers import get_embedding_provider
from traffic_rules.models import RuleChunk, RuleDocument
from traffic_rules.rag.chunker import ChunkSpec, build_corpus_chunks


class Command(BaseCommand):
    help = "Індексація та переіндексація фрагментів ПДР (chunks + embeddings) у PostgreSQL + pgvector"

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Примусово перестворити embeddings для всіх фрагментів",
        )
        parser.add_argument(
            "--provider",
            type=str,
            choices=["auto", "gemini", "mock"],
            default="auto",
            help="Провайдер embeddings (auto | gemini | mock)",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=25,
            help="Розмір пакета текстів для одного виклику embedding-провайдера",
        )
        parser.add_argument(
            "--batch-delay",
            type=float,
            default=None,
            help="Пауза (сек) між пакетами для дотримання квот API (за замовч. 16с для Gemini, 0 для mock)",
        )

    def handle(self, *args, **options):
        document = RuleDocument.objects.filter(is_active=True).first()
        if not document:
            raise CommandError("У БД не знайдено активного RuleDocument. Спочатку запустіть import_traffic_rules.")

        force_mode = None if options["provider"] == "auto" else options["provider"]
        emb_provider = get_embedding_provider(force_mode=force_mode)
        batch_size = max(1, min(100, options["batch_size"]))
        batch_delay = (
            float(options["batch_delay"])
            if options["batch_delay"] is not None
            else (0.0 if emb_provider.is_mock else 16.0)
        )

        specs = build_corpus_chunks(document)
        if not specs:
            raise CommandError("Не вдалося сформувати жодного фрагмента для індексації.")

        self.stdout.write(
            f"Індексація документа «{document.title}» (v{document.version}): "
            f"{len(specs)} фрагментів, провайдер={emb_provider.provider_name}, модель={emb_provider.model_name}"
        )

        existing_qs = RuleChunk.objects.filter(document=document)
        existing_by_key = {
            (c.section_id, c.provision_type, c.provision_code, c.chunk_index): c
            for c in existing_qs
        }

        target_keys = {
            (s.section.id, s.provision_type, s.provision_code, s.chunk_index)
            for s in specs
        }
        stale_ids = [c.id for key, c in existing_by_key.items() if key not in target_keys]

        to_embed: list[tuple[ChunkSpec, RuleChunk | None]] = []
        skipped_count = 0

        for spec in specs:
            key = (spec.section.id, spec.provision_type, spec.provision_code, spec.chunk_index)
            existing = existing_by_key.get(key)
            needs_embed = (
                options["force"]
                or existing is None
                or existing.source_hash != spec.source_hash
                or existing.embedding is None
                or existing.embedding_model != emb_provider.model_name
                or existing.embedding_dim != emb_provider.dim
            )
            if needs_embed:
                to_embed.append((spec, existing))
            else:
                skipped_count += 1

        created_count = 0
        updated_count = 0
        deleted_count = 0

        if stale_ids:
            deleted_count, _ = RuleChunk.objects.filter(id__in=stale_ids).delete()

        total_batches = (len(to_embed) + batch_size - 1) // batch_size
        for batch_num, i in enumerate(range(0, len(to_embed), batch_size), start=1):
            batch_items = to_embed[i : i + batch_size]
            batch_texts = [item[0].text for item in batch_items]

            # Повторюємо при перевищенні хвилинної квоти Free Tier
            for rate_try in range(3):
                try:
                    emb_res = emb_provider.embed_texts(batch_texts, task_type="RETRIEVAL_DOCUMENT")
                    break
                except AIRateLimitError:
                    if rate_try == 2:
                        raise
                    self.stdout.write(
                        self.style.WARNING(
                            f"Досягнуто ліміту RPM для пакета {batch_num}/{total_batches}; очікування 62с..."
                        )
                    )
                    time.sleep(62)

            with transaction.atomic():
                for (spec, existing), vec in zip(batch_items, emb_res.vectors):
                    defaults = {
                        "rule_point": spec.rule_point,
                        "title": spec.title,
                        "text": spec.text,
                        "char_count": spec.char_count,
                        "token_estimate": spec.token_estimate,
                        "source_hash": spec.source_hash,
                        "document_version": spec.document_version,
                        "embedding_model": emb_provider.model_name,
                        "embedding_dim": emb_provider.dim,
                        "embedding": vec,
                    }
                    if existing is None:
                        RuleChunk.objects.create(
                            document=document,
                            section=spec.section,
                            provision_type=spec.provision_type,
                            provision_code=spec.provision_code,
                            chunk_index=spec.chunk_index,
                            **defaults,
                        )
                        created_count += 1
                    else:
                        for field_name, val in defaults.items():
                            setattr(existing, field_name, val)
                        existing.save()
                        updated_count += 1

            self.stdout.write(
                f"  Пакет {batch_num}/{total_batches}: збережено {len(batch_items)} фрагментів."
            )
            if batch_num < total_batches and batch_delay > 0:
                time.sleep(batch_delay)

        # Оновлюємо зв'язки сусідніх фрагментів у межах розділу/пункту
        with transaction.atomic():
            all_chunks = list(
                RuleChunk.objects.filter(document=document).order_by(
                    "section__number", "provision_type", "provision_code", "chunk_index", "id"
                )
            )
            prev_by_group: dict[tuple[int, str, str], RuleChunk] = {}
            to_update_prev: list[RuleChunk] = []
            for ch in all_chunks:
                grp = (ch.section_id, ch.provision_type, ch.provision_code)
                expected_prev = prev_by_group.get(grp)
                if ch.prev_chunk_id != (expected_prev.id if expected_prev else None):
                    ch.prev_chunk = expected_prev
                    to_update_prev.append(ch)
                prev_by_group[grp] = ch

            if to_update_prev:
                RuleChunk.objects.bulk_update(to_update_prev, ["prev_chunk"])

        self.stdout.write(
            self.style.SUCCESS(
                f"Індексація завершена: створено={created_count}, оновлено={updated_count}, "
                f"пропущено={skipped_count}, видалено={deleted_count}, "
                f"всього фрагментів у БД={RuleChunk.objects.filter(document=document).count()}."
            )
        )
