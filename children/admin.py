from auditlog_extra.mixins import AuditlogAdminViewAccessLogMixin
from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from events.models import Enrolment, TicketSystemPassword
from languages.forms import LanguageSpokenAtHomeInlineForm
from languages.models import Language
from subscriptions.models import FreeSpotNotificationSubscription

from .models import Child, Relationship


class RelationshipInline(admin.TabularInline):
    model = Relationship
    extra = 0
    fields = ("guardian", "type", "created_at")
    readonly_fields = ("created_at",)
    autocomplete_fields = ("guardian",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("guardian")

    def has_change_permission(self, request, obj=None):
        return False


class EnrolmentInline(admin.TabularInline):
    model = Enrolment
    extra = 0
    readonly_fields = ("created_at",)
    autocomplete_fields = ("occurrence",)
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("occurrence")


class LanguagesSpokenAtHomeInline(admin.TabularInline):
    model = Language.children.through
    form = LanguageSpokenAtHomeInlineForm
    extra = 0
    verbose_name = _("Language spoken at home")
    verbose_name_plural = _("Languages spoken at home")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("language")
            .prefetch_related("language__translations")
        )


class SubscriptionInline(admin.TabularInline):
    model = FreeSpotNotificationSubscription
    extra = 0
    readonly_fields = ("created_at",)
    autocomplete_fields = ("occurrence",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("child", "occurrence")


class TicketSystemPasswordInline(admin.TabularInline):
    model = TicketSystemPassword
    extra = 0
    fields = ("event", "value", "assigned_at")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("event", "event__project")
            .prefetch_related("event__translations")
        )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Child)
class ChildAdmin(AuditlogAdminViewAccessLogMixin, admin.ModelAdmin):
    # To write access log to audit log of each instance in the admin list view
    enable_list_view_audit_logging = True

    list_display = (
        "id",
        "name",
        "birthyear",
        "postal_code",
        "get_project",
        "get_guardian",
        "created_at",
        "updated_at",
    )
    fields = ("project", "name", "birthyear", "postal_code", "theme_path", "notes")
    autocomplete_fields = ("theme_path",)
    search_fields = (
        "name",
        "birthyear",
        "guardians__first_name",
        "guardians__last_name",
        "guardians__email",
    )
    inlines = (
        RelationshipInline,
        EnrolmentInline,
        LanguagesSpokenAtHomeInline,
        SubscriptionInline,
        TicketSystemPasswordInline,
    )
    list_filter = ("project", "theme_path")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("project")
            .with_theme_path()
            .prefetch_related("guardians")
        )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "project":
            kwargs["queryset"] = db_field.remote_field.model.objects.prefetch_related(
                "translations"
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description=_("guardian"))
    def get_guardian(self, obj):
        try:
            return obj.guardians.all()[0]
        except IndexError:
            return None

    @admin.display(description=_("project"))
    def get_project(self, obj):
        return obj.project.year
