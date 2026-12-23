from django.contrib import admin
from .models import Contract, HourImport, Punch, PunchCorrectionLog, PunchCorrectionRequest, ServiceReport, WorkdayChangeLog


@admin.register(Contract)
class ContractAdmin(admin.ModelAdmin):
    list_display = ("company", "employee", "hourly_rate", "is_active", "created_at")
    list_filter = ("is_active", "company")
    search_fields = ("company__name", "employee__full_name", "employee__user__email", "employee__user__username")


@admin.register(Punch)
class PunchAdmin(admin.ModelAdmin):
    list_display = ("contract", "timestamp", "is_cancelled", "cancelled_at", "created_at")
    list_filter = ("is_cancelled", "contract__company")
    search_fields = ("contract__company__name", "contract__employee__user__email")
    readonly_fields = ("timestamp", "created_at", "cancelled_at", "cancelled_by")


@admin.register(PunchCorrectionLog)
class PunchCorrectionLogAdmin(admin.ModelAdmin):
    list_display = ("punch", "admin_user", "action_type", "old_status", "new_status", "created_at")
    list_filter = ("action_type", "created_at")
    search_fields = ("punch__id", "admin_user__email", "reason")
    readonly_fields = ("punch", "admin_user", "action_type", "old_datetime", "new_datetime", "old_status", "new_status", "reason", "created_at")


@admin.register(PunchCorrectionRequest)
class PunchCorrectionRequestAdmin(admin.ModelAdmin):
    list_display = ("employee", "company", "problem_date", "problem_type", "status", "created_at")
    list_filter = ("status", "problem_type", "company")
    search_fields = ("employee__full_name", "user__email", "company__name", "description")
    readonly_fields = ("created_at", "updated_at", "resolved_at")


@admin.register(WorkdayChangeLog)
class WorkdayChangeLogAdmin(admin.ModelAdmin):
    list_display = ("employee", "company", "edited_date", "change_type", "changed_at")
    list_filter = ("change_type", "company", "edited_date", "changed_at")
    search_fields = ("employee__full_name", "employee__user__email", "company__name", "note")
    readonly_fields = (
        "user",
        "employee",
        "company",
        "contract",
        "edited_date",
        "before_data",
        "after_data",
        "change_type",
        "ip_address",
        "user_agent",
        "note",
        "changed_at",
    )


@admin.register(ServiceReport)
class ServiceReportAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "company",
        "employee",
        "status",
        "payment_status",
        "paid_at",
        "conference_final_status",
        "conference_first_viewed_at",
        "conference_reviewed_at",
        "conference_revoked_at",
    )
    list_filter = ("status", "payment_status", "conference_final_status", "company")
    search_fields = ("title", "company__name", "employee__full_name", "employee__user__email", "conference_comment")
    readonly_fields = (
        "conference_token",
        "conference_link_created_at",
        "conference_first_viewed_at",
        "conference_reviewed_at",
        "conference_comment",
        "conference_final_status",
        "conference_revoked_at",
        "created_at",
        "updated_at",
    )


@admin.register(HourImport)
class HourImportAdmin(admin.ModelAdmin):
    list_display = ("contract", "owner", "source", "status", "days_count", "punches_count", "created_at", "confirmed_at")
    list_filter = ("status", "source")
    search_fields = ("contract__company__name", "owner__email")
    readonly_fields = (
        "owner", "contract", "source", "status", "raw_text", "filename", "rows", "days_count", "punches_count",
        "first_day", "last_day", "previous_start_date", "created_at", "confirmed_at", "undone_at",
    )
