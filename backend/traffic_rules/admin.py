from django.contrib import admin
from .models import RuleChunk, RuleDocument, RulePoint, RuleSection


class RulePointInline(admin.TabularInline):
    model = RulePoint
    extra = 0
    fields = ("number", "order", "is_active", "text")


@admin.register(RuleDocument)
class RuleDocumentAdmin(admin.ModelAdmin):
    list_display = ("title", "document_number", "edition_date", "is_active", "version")
    list_filter = ("is_active", "edition_date")
    search_fields = ("title", "document_number")


@admin.register(RuleSection)
class RuleSectionAdmin(admin.ModelAdmin):
    list_display = ("number", "title", "document", "order")
    list_filter = ("document",)
    search_fields = ("title",)
    inlines = [RulePointInline]


@admin.register(RulePoint)
class RulePointAdmin(admin.ModelAdmin):
    list_display = ("number", "section", "order", "is_active")
    list_filter = ("section__document", "section", "is_active")
    search_fields = ("number", "text")


@admin.register(RuleChunk)
class RuleChunkAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "section",
        "provision_type",
        "provision_code",
        "chunk_index",
        "embedding_model",
        "char_count",
        "updated_at",
    )
    list_filter = ("provision_type", "embedding_model", "section")
    search_fields = ("provision_code", "title", "text")
    readonly_fields = ("source_hash", "created_at", "updated_at")
