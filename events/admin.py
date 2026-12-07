from auditlog_extra.mixins import AuditlogAdminViewAccessLogMixin
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.admin.utils import model_format_dict, quote
from django.contrib.admin.widgets import AdminSplitDateTime, FilteredSelectMultiple
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count
from django.forms import BaseInlineFormSet, ModelMultipleChoiceField
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from parler.admin import TranslatableAdmin
from parler.forms import TranslatableModelForm

from events.services import (
    sync_external_event_occurrence,
    sync_external_occurrence_to_event,
    validate_event_group_and_events_project_match,
    validate_registration_opens_at,
)
from events.ticket_service import check_ticket_validity
from languages.forms import OccurrenceLanguageInlineForm
from subscriptions.models import FreeSpotNotificationSubscription
from venues.models import Venue

from .models import (
    Enrolment,
    Event,
    EventGroup,
    EventThemePath,
    Occurrence,
    OccurrenceAccessibility,
    OccurrenceLanguage,
    TicketSystemPassword,
)


class RegistrationOpensAtForm(forms.Form):
    registration_opens_at = forms.SplitDateTimeField(
        label=_("registration opens at"), widget=AdminSplitDateTime()
    )

    def __init__(self, *args, now=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._now = now

    def clean_registration_opens_at(self):
        registration_opens_at = self.cleaned_data["registration_opens_at"]
        validate_registration_opens_at(registration_opens_at, now=self._now)
        return registration_opens_at


class PublishActionMixin:
    """
    Provide a "publish" admin action, which asks for the registration opening time
    on an intermediate page and passes it to the selected objects' publish().
    """

    publish_help_text = ""  # Should be overridden by the using admin class

    @admin.action(description=_("Publish selected %(verbose_name_plural)s"))
    def publish(self, request, queryset) -> TemplateResponse | None:
        is_apply = "apply" in request.POST
        published_at = timezone.now() if is_apply else None
        form = RegistrationOpensAtForm(
            request.POST if is_apply else None, now=published_at
        )
        if not form.is_valid():
            return TemplateResponse(
                request,
                "admin/events/publish_with_registration_opens_at.html",
                {
                    **self.admin_site.each_context(request),
                    "title": _("Publish selected %(verbose_name_plural)s")
                    % model_format_dict(self.opts),
                    "opts": self.opts,
                    "queryset": queryset,
                    "form": form,
                    "help_text": self.publish_help_text,
                    "media": self.media + form.media,
                    "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                },
            )

        success_count = 0
        for obj in queryset:
            try:
                obj.publish(
                    registration_opens_at=form.cleaned_data["registration_opens_at"],
                    published_at=published_at,
                )
                success_count += 1
            except ValidationError as e:
                self.message_user(request, f"{obj}: {e.message}", level=messages.ERROR)
        if success_count:
            self.message_user(request, _("%s successfully published.") % success_count)
        return None


class BaseBooleanListFilter(admin.SimpleListFilter):
    def lookups(self, request, model_admin):
        return ("1", _("Yes")), ("0", _("No"))


class IsPublishedFilter(BaseBooleanListFilter):
    title = _("published")
    parameter_name = "is_published"
    lookup_kwarg = "published_at__isnull"

    def queryset(self, request, queryset):
        if self.value() == "0":
            return queryset.filter(**{self.lookup_kwarg: True})
        if self.value() == "1":
            return queryset.filter(**{self.lookup_kwarg: False})


class OccurrenceIsPublishedFilter(IsPublishedFilter):
    lookup_kwarg = "event__published_at__isnull"


class OccurrenceIsUpcomingFilter(BaseBooleanListFilter):
    title = _("upcoming")
    parameter_name = "is_upcoming"

    def queryset(self, request, queryset):
        if self.value() == "0":
            return queryset.in_past()
        if self.value() == "1":
            return queryset.upcoming()


class OccurrencesInline(admin.StackedInline):
    model = Occurrence
    extra = 0
    show_change_link = True
    readonly_fields = ("event", "venue")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("event", "event__project", "venue", "venue__project")
            .prefetch_related("event__translations", "venue__translations")
        )

    def has_add_permission(self, request, obj=None):
        """
        Disabled because the inline has no languages field. Use OccurrenceAdmin to add.
        """
        return False

    def has_delete_permission(self, request, obj=None):
        if getattr(obj, "is_external_ticket_system_event", False):
            return False
        return super().has_delete_permission(request, obj)


class ThroughModelTabularInline(admin.TabularInline):
    """Inline for an explicit many-to-many through model.

    Django checks the permissions of the through model, for example
    change_eventthemepath. Those currently cannot be assigned in the
    Django admin's user and group pages (see users.admin.PermissionFilterMixin),
    which offer only project and report permissions. So staff who may
    change the parent object could not edit its through rows. The
    permissions of the parent model are checked instead.
    """

    def get_parent_admin(self):
        return self.admin_site.get_model_admin(self.parent_model)

    def has_view_permission(self, request, obj=None):
        return self.get_parent_admin().has_view_permission(request, obj)

    def has_add_permission(self, request, obj=None):
        parent_admin = self.get_parent_admin()
        if obj is None:
            return parent_admin.has_add_permission(request)
        return parent_admin.has_change_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return self.get_parent_admin().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self.get_parent_admin().has_change_permission(request, obj)


class EventThemePathInline(ThroughModelTabularInline):
    model = EventThemePath
    extra = 0
    autocomplete_fields = ("theme_path",)

    def get_queryset(self, request):
        # The row labels (EventThemePath.__str__) use the event and the theme path
        return (
            super()
            .get_queryset(request)
            .select_related("event", "event__project", "theme_path")
            .prefetch_related("theme_path__translations")
        )


class OccurrenceAccessibilityInline(ThroughModelTabularInline):
    model = OccurrenceAccessibility
    extra = 0
    autocomplete_fields = ("accessibility",)

    def get_queryset(self, request):
        # The row labels (OccurrenceAccessibility.__str__) use the occurrence
        # and the accessibility
        return (
            super()
            .get_queryset(request)
            .select_related("occurrence", "accessibility")
            .prefetch_related("accessibility__translations")
        )


class OccurrenceLanguageInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if all(
            not form.cleaned_data.get("language") or form.cleaned_data.get("DELETE")
            for form in self.forms
        ):
            raise ValidationError(_("At least one occurrence language is required."))


class OccurrenceLanguageInline(ThroughModelTabularInline):
    model = OccurrenceLanguage
    form = OccurrenceLanguageInlineForm
    formset = OccurrenceLanguageInlineFormSet
    extra = 0
    min_num = 1

    def get_queryset(self, request):
        # The row labels (OccurrenceLanguage.__str__) use the occurrence and the
        # language
        return (
            super()
            .get_queryset(request)
            .select_related("occurrence", "language")
            .prefetch_related("language__translations")
        )


@admin.register(Event)
class EventAdmin(PublishActionMixin, TranslatableAdmin):
    list_display = (
        "id",
        "name",
        "organisation",
        "capacity_per_occurrence",
        "participants_per_invite",
        "published_at",
        "registration_opens_at",
        "project",
        "created_at",
        "updated_at",
        "event_group",
        "ready_for_event_group_publishing",
        "ticket_system",
        "ticket_system_url",
        "ticket_system_end_time",
    )
    list_display_links = ("id", "name")
    autocomplete_fields = ["organisation", "event_group"]
    fields = (
        "project",
        "name",
        "short_description",
        "description",
        "capacity_per_occurrence",
        "participants_per_invite",
        "duration",
        "image",
        "image_alt_text",
        "published_at",
        "registration_opens_at",
        "event_group",
        "ready_for_event_group_publishing",
        "ticket_system",
        "ticket_system_url",
        "ticket_system_end_time",
        "organisation",
    )
    search_fields = ("translations__name", "event_group__translations__name")
    inlines = [
        EventThemePathInline,
        OccurrencesInline,
    ]
    actions = ["publish"]
    publish_help_text = _(
        "The registration opening time is set to each selected event. Already "
        "published events are published again, and guardians are notified again."
    )
    readonly_fields = ("published_at",)
    list_filter = (
        "project",
        "organisation",
        "theme_paths",
        IsPublishedFilter,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "organisation",
                "project",
                "event_group",
                "event_group__project",
            )
            .prefetch_related(
                "translations",
                "event_group__translations",
                "project__translations",
            )
        )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "project":
            kwargs["queryset"] = db_field.remote_field.model.objects.prefetch_related(
                "translations"
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        sync_external_event_occurrence(obj)


class EnrolmentsInlineFormSet(BaseInlineFormSet):
    def delete_existing(self, obj, commit=True):
        if commit:
            obj.delete_and_send_notification()


class EnrolmentsInline(admin.TabularInline):
    model = Enrolment
    extra = 0
    fields = (
        "child",
        "attended",
        "arrived_children_count",
        "arrived_guardians_count",
        "created_at",
        "updated_at",
        "reminder_sent_at",
        "feedback_notification_sent_at",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
    )

    formset = EnrolmentsInlineFormSet
    autocomplete_fields = ("child",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("child")


class FreeSpotNotificationSubscriptionInline(admin.TabularInline):
    model = FreeSpotNotificationSubscription
    extra = 0
    fields = ("child", "created_at")
    readonly_fields = ("created_at",)
    autocomplete_fields = ("child",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("child", "occurrence")


@admin.register(Occurrence)
class OccurrenceAdmin(AuditlogAdminViewAccessLogMixin, admin.ModelAdmin):
    enable_list_view_audit_logging = False  # Not needed in list view
    # Fields that are read-only for occurrences of external ticket system events:
    # external occurrences always use the global system venue and do not track
    # internal seat capacity or manual attendance count overrides.
    EXTERNAL_EVENT_READONLY_FIELDS = (
        "venue",
        "capacity_override",
        "attended_children_count_override",
        "attended_adults_count_override",
    )
    list_display = (
        "time",
        "get_event_link",
        "venue",
        "get_enrolments",
        "get_attended_seats",
        "get_free_spot_notification_subscriptions",
        "get_languages",
        "ticket_system_url",
        "created_at",
        "updated_at",
    )
    fields = (
        "time",
        "event",
        "venue",
        "capacity_override",
        "attended_children_count_override",
        "attended_adults_count_override",
        "ticket_system_url",
    )
    autocomplete_fields = ("event", "venue")
    inlines = [
        OccurrenceLanguageInline,
        OccurrenceAccessibilityInline,
        EnrolmentsInline,
        FreeSpotNotificationSubscriptionInline,
    ]
    list_filter = (
        "event__project",
        ("event", admin.RelatedOnlyFieldListFilter),
        ("venue", admin.RelatedOnlyFieldListFilter),
        OccurrenceIsPublishedFilter,
        OccurrenceIsUpcomingFilter,
    )
    ordering = ("-time",)
    search_fields = ("event__translations__name",)

    @admin.display(description=_("event"), ordering="event")
    def get_event_link(self, obj):
        if not obj.event_id:
            return "-"
        url = reverse("admin:events_event_change", args=[quote(obj.event_id)])
        return format_html('<a href="{}">{}</a>', url, obj.event)

    @admin.display(description=_("enrolments"))
    def get_enrolments(self, obj):
        return f"{obj.get_reserved_seats()} / {obj.get_capacity()}"

    @admin.display(description=_("attended seats"))
    def get_attended_seats(self, obj):
        effective = obj.get_attended_seats()
        if obj.is_attended_count_overridden:
            calculated = obj.get_calculated_attended_seats()
            return f"{effective} ({_('calculated')}: {calculated})"
        return str(effective)

    @admin.display(description=_("subscriptions"))
    def get_free_spot_notification_subscriptions(self, obj):
        return obj.free_spot_notification_subscription_count

    @admin.display(description=_("languages"))
    def get_languages(self, obj):
        return ", ".join(
            sorted(language.alpha_3_code for language in obj.languages.all())
        )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "venue":
            kwargs["queryset"] = Venue.objects.filter(is_system=False)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if obj and obj.event and obj.event.is_external_ticket_system_event:
            for field in self.EXTERNAL_EVENT_READONLY_FIELDS:
                if field not in readonly:
                    readonly.append(field)
        return tuple(readonly)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.event and obj.event.is_external_ticket_system_event:
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        sync_external_occurrence_to_event(obj)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .with_reserved_seats()
            .with_attended_seats()
            .with_free_spot_notification_subscription_count()
            .select_related("event", "event__project", "venue", "venue__project")
            .prefetch_related(
                "event__translations",
                "venue__translations",
                "languages",
            )
        )


class EventGroupForm(TranslatableModelForm):
    events = ModelMultipleChoiceField(
        queryset=Event.objects.select_related("project").prefetch_related(
            "translations"
        ),
        widget=FilteredSelectMultiple(verbose_name="events", is_stacked=False),
        required=False,
    )

    class Meta:
        model = EventGroup
        fields = (
            "project",
            "name",
            "short_description",
            "description",
            "image",
            "image_alt_text",
            "published_at",
            "events",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["events"].initial = self.instance.events.all()

    def clean(self):
        cleaned_data = super().clean()
        project = cleaned_data.get("project")
        events = cleaned_data.get("events")
        if project and events:
            try:
                validate_event_group_and_events_project_match(
                    self.instance, events=events, project=project
                )
            except ValidationError as e:
                self.add_error("events", e)
        return cleaned_data


@admin.register(EventGroup)
class EventGroupAdmin(PublishActionMixin, TranslatableAdmin):
    list_display = (
        "id",
        "name_with_fallback",
        "short_description_with_fallback",
        "project",
        "get_event_count",
        "published_at",
        "created_at",
        "updated_at",
    )
    list_display_links = ("id", "name_with_fallback")
    readonly_fields = ("published_at",)
    form = EventGroupForm
    actions = ("publish",)
    publish_help_text = _(
        "The registration opening time is set only to the unpublished events of an "
        "event group, and already published events are left unchanged. "
        "Republishing an already published event group without unpublished events "
        "is not allowed."
    )
    list_filter = ("project", IsPublishedFilter)
    search_fields = ("translations__name", "translations__short_description")

    @admin.display(description=_("name"))
    def name_with_fallback(self, obj):
        """By default the current active language is used,
        but if the browser is using some other locale than what is set as a default
        in the Django, then there might be some missing translations,
        because the Kukkuu and Kukkuu Admin UI has been empty string to
        untranslated fields. This uses the ddefault language ("fi") in cases
        when the current active language returns an empty string.

        Args:
            obj (EventGroup): EventGroup model instance

        Returns:
            string: name in the current active language or in Finnish as a fallback
        """
        return obj.safe_translation_getter(
            "name", any_language=True
        ) or obj.safe_translation_getter("name", language_code=settings.LANGUAGE_CODE)

    @admin.display(description=_("short description"))
    def short_description_with_fallback(self, obj):
        """By default the current active language is used,
        but if the browser is using some other locale than what is set as a default
        in the Django, then there might be some missing translations,
        because the Kukkuu and Kukkuu Admin UI has been empty string to
        untranslated fields. This uses the default language ("fi") in cases
        when the current active language returns an empty string.

        Args:
            obj (EventGroup): EventGroup model instance

        Returns:
            string: short description in the current active language
                or in Finnish as a fallback
        """
        return obj.safe_translation_getter(
            "short_description", any_language=True
        ) or obj.safe_translation_getter("name", language_code=settings.LANGUAGE_CODE)

    @admin.display(description=_("event count"))
    def get_event_count(self, obj):
        return obj.event_count

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        obj.save()
        obj.events.set(form.cleaned_data["events"])

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("project")
            .prefetch_related("translations", "project__translations")
            .annotate(event_count=Count("events", distinct=True))
        )


class PasswordAssignedListFilter(BaseBooleanListFilter):
    title = _("assigned")
    parameter_name = "assigned"

    def queryset(self, request, queryset):
        if self.value() == "0":
            return queryset.filter(child=None)
        if self.value() == "1":
            return queryset.exclude(child=None)


@admin.register(TicketSystemPassword)
class TicketSystemChildPasswordAdmin(AuditlogAdminViewAccessLogMixin, admin.ModelAdmin):
    enable_list_view_audit_logging = True
    fields = (
        "value",
        "event",
        "child",
        "assigned_at",
    )
    autocomplete_fields = (
        "child",
        "event",
    )
    list_display = (
        "value",
        "event",
        "child",
        "get_guardian",
        "created_at",
        "assigned_at",
    )
    list_filter = ("event", PasswordAssignedListFilter)
    search_fields = (
        "child__name",
        "child__guardians__first_name",
        "child__guardians__last_name",
        "child__guardians__email",
    )

    @admin.display(description=_("guardian"))
    def get_guardian(self, obj):
        try:
            return obj.child.guardians.all()[0]
        except (AttributeError, IndexError):
            return None

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("child", "event", "event__project")
            .prefetch_related("child__guardians", "event__translations")
        )


@admin.register(Enrolment)
class EnrolmentAdmin(AuditlogAdminViewAccessLogMixin, admin.ModelAdmin):
    enable_list_view_audit_logging = True
    list_display = (
        "id",
        "child",
        "get_project_year",
        "get_event",
        "occurrence",
        "attended",
        "created_at",
        "reminder_sent_at",
        "feedback_notification_sent_at",
    )
    list_filter = (
        "occurrence__event__project__year",
        "attended",
        "created_at",
        "reminder_sent_at",
        "feedback_notification_sent_at",
    )
    fieldsets = (
        (
            None,
            {
                "fields": [
                    "child",
                    "occurrence",
                    "attended",
                    "arrived_children_count",
                    "arrived_guardians_count",
                    "extra_children_count",
                    "extra_guardians_count",
                    "created_at",
                    "reminder_sent_at",
                    "feedback_notification_sent_at",
                ],
            },
        ),
        (
            _("Ticket validity"),
            {
                "fields": [
                    "reference_id",
                    "is_reference_id_valid",
                ],
            },
        ),
    )
    search_fields = (
        "child__name",
        "occurrence__event__translations__name",
    )
    autocomplete_fields = [
        "child",
        "occurrence",
    ]
    readonly_fields = [
        "reminder_sent_at",
        "feedback_notification_sent_at",
        "created_at",
        "reference_id",
        "is_reference_id_valid",
    ]
    date_hierarchy = "created_at"
    order = "-created_at"

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "child",
                "occurrence",
                "occurrence__event",
                "occurrence__event__project",
            )
            .prefetch_related("occurrence__event__translations")
        )

    @admin.display(description=_("event"))
    def get_event(self, obj: Enrolment):
        return obj.occurrence.event

    @admin.display(description=_("project year"))
    def get_project_year(self, obj: Enrolment):
        return obj.occurrence.event.project.year

    @admin.display(description=_("reference id validity"))
    def is_reference_id_valid(self, obj: Enrolment):
        _, is_valid = check_ticket_validity(obj.reference_id)
        return is_valid
