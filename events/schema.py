import logging
from datetime import timedelta
from typing import List, Optional

import graphene
from auditlog_extra.graphene_decorators import auditlog_access
from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Prefetch, Q, prefetch_related_objects
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from graphene import Connection, ObjectType, relay
from graphene_django import DjangoObjectType
from graphene_django.filter import DjangoFilterConnectionField
from graphene_django.utils import bypass_get_queryset
from graphene_file_upload.scalars import Upload
from graphql_relay import from_global_id

from children.cache import ChildRequestCache
from children.models import Child
from children.schema import ChildNode
from common.schema import ErrorType, LanguageEnum
from common.utils import (
    get_node_id_from_global_id,
    get_obj_if_user_can_administer,
    login_required,
    map_enums_to_values_in_kwargs,
    project_user_required,
    update_object_with_translations,
)
from events.consts import (
    ENROLMENT_DENIED_REASON_TO_GRAPHQL_ERROR,
    MIN_SEATS_PER_ENROLMENT,
)
from events.enums import EnrolmentDeniedReason, InvitationMessageFormat
from events.exceptions import (
    InvalidTicketSystemError,
    NoFreePasswordsError,
    PasswordAlreadyAssignedError,
)
from events.filters import EventFilter, OccurrenceFilter
from events.models import (
    Enrolment,
    Event,
    EventGroup,
    Occurrence,
    TicketSystemPassword,
)
from events.services import (
    UNSET,
    EnrolmentAPIService,
    EventAPIService,
    OccurrenceAPIService,
)
from events.ticket_service import check_ticket_validity
from kukkuu.exceptions import (
    ApiUsageError,
    DataValidationError,
    EventAlreadyPublishedError,
    NoFreeTicketSystemPasswordsError,
    ObjectDoesNotExistError,
    PastEnrolmentError,
    TicketSystemPasswordAlreadyAssignedError,
    TicketSystemPasswordNothingToImportError,
    TicketVerificationError,
    TooLateToUnenrolError,
)
from kukkuu.utils import get_kukkuu_error_by_code
from languages.models import Language
from languages.schema import LanguageNode
from projects.models import Project
from tags.models import Accessibility, ThemePath
from tags.schema import AccessibilityNode, ThemePathNode
from users.cache import UserRequestCache

logger = logging.getLogger(__name__)

EventTranslation = apps.get_model("events", "EventTranslation")

EventGroupTranslation = apps.get_model("events", "EventGroupTranslation")


def validate_extra_participants(
    event: Event, extra_children_count: int, extra_guardians_count: int
) -> None:
    if extra_children_count < 0 or extra_guardians_count < 0:
        raise DataValidationError("Extra participant counts cannot be negative.")

    max_children, max_guardians = Event.MAX_EXTRA_PARTICIPANTS.get(
        event.participants_per_invite, (0, 0)
    )
    if extra_children_count > max_children:
        raise DataValidationError(
            f"Extra children count exceeds limit ({max_children}) for "
            f"{event.participants_per_invite}."
        )
    if extra_guardians_count > max_guardians:
        raise DataValidationError(
            f"Extra guardians count exceeds limit ({max_guardians}) for "
            f"{event.participants_per_invite}."
        )


def validate_enrolment(
    child: Child, occurrence: Occurrence, requested_seats: int = MIN_SEATS_PER_ENROLMENT
) -> None:
    if reason := occurrence.get_enrolment_denied_reason(
        child, requested_seats=requested_seats
    ):
        raise ENROLMENT_DENIED_REASON_TO_GRAPHQL_ERROR[reason]


def validate_enrolment_deletion(enrolment: Enrolment) -> None:
    now = timezone.now()
    occurrence_time = enrolment.occurrence.time

    # Check if the enrolment is for an upcoming occurrence.
    # User should never be able to unenrol, if the occurrence is in the past.
    if not enrolment.is_upcoming():
        raise PastEnrolmentError(
            "Cannot unenrol from an occurrence that is in the past."
        )

    # Get the unenrol hours limit from settings, 0 means no time limit
    # (only past occurrences are not allowed to unenrol).
    hours_before = settings.KUKKUU_ENROLMENT_UNENROL_HOURS_BEFORE
    if hours_before > 0 and (occurrence_time - now) <= timedelta(hours=hours_before):
        raise TooLateToUnenrolError(
            "Cannot unenrol from an occurrence that starts within "
            f"{hours_before} hours."
        )


def get_visible_ticket_system_url(event: Event, url: str, user) -> Optional[str]:
    """
    Hide the external ticket system URL before the event's registration opens from
    users who can't administer the event.

    :return: None if the given event's registration is not open and the user can not
        administer the event, otherwise the given url.
    """
    if event.is_registration_open() or event.can_user_administer(user):
        return url
    return None


TICKET_SYSTEM_URL_DESCRIPTION = (
    "Null before the event's registration opens, unless the user can administer "
    "the event."
)


class EventParticipantsPerInvite(graphene.Enum):
    CHILD_AND_GUARDIAN = "child_and_guardian"
    FAMILY = "family"


class TicketSystem(graphene.Enum):
    INTERNAL = Event.INTERNAL
    TICKETMASTER = Event.TICKETMASTER
    LIPPUPISTE = Event.LIPPUPISTE
    TIXLY = Event.TIXLY


EnrolmentDeniedReasonEnum = graphene.Enum.from_enum(EnrolmentDeniedReason)
ENROLMENT_DENIED_REASON_DESCRIPTION = (
    "Null if the child can enroll, otherwise a reason why not."
)
InvitationMessageFormatEnum = graphene.Enum.from_enum(InvitationMessageFormat)


class EventTicketSystem(graphene.Interface):
    # workaround needed because we have field named "type"
    type_ = TicketSystem(required=True, name="type")

    def resolve_type_(self, info, **kwargs):
        return self.ticket_system

    @classmethod
    def resolve_type(cls, instance, info):
        if instance.ticket_system == Event.INTERNAL:
            return InternalEventTicketSystem
        elif instance.ticket_system == Event.TICKETMASTER:
            return TicketmasterEventTicketSystem
        elif instance.ticket_system == Event.LIPPUPISTE:
            return LippupisteEventTicketSystem
        elif instance.ticket_system == Event.TIXLY:
            return TixlyEventTicketSystem
        else:
            raise InvalidTicketSystemError(
                f'Invalid ticket system "{instance.ticket_system}".'
            )


EVENT_END_TIME_DEPRECATION_REASON = (
    "Deprecated in favor of the event's single occurrence time."
)


class ExternalEventTicketSystem(ObjectType):
    child_password = graphene.String(child_id=graphene.ID())
    has_any_free_passwords = graphene.Boolean(required=True)
    free_password_count = graphene.Int(required=True)
    used_password_count = graphene.Int(required=True)
    url = graphene.String(description=TICKET_SYSTEM_URL_DESCRIPTION)
    # Note: end_time is deprecated in favor of external event occurrences.
    # Kept for backwards compatibility.
    end_time = graphene.DateTime(deprecation_reason=EVENT_END_TIME_DEPRECATION_REASON)

    class Meta:
        abstract = True

    @staticmethod
    def resolve_child_password(event: Event, info, **kwargs):
        child = ChildRequestCache.get_or_fetch(info, kwargs["child_id"])
        return child.get_ticket_system_passwords_by_event_id().get(event.id)

    @staticmethod
    @login_required
    def resolve_has_any_free_passwords(event: Event, info, **kwargs) -> bool:
        """
        Is there at least one free password available for the event?

        NOTE:
            This is available to all logged-in users, no anonymous access,
            but no project permission required either.

        Returns:
            bool: True if there is at least one free password available for the event,
                  otherwise False.
        """
        if hasattr(event, "_has_free_passwords"):
            return bool(event._has_free_passwords)
        return event.ticket_system_passwords.free().count() > 0

    @staticmethod
    @login_required
    def resolve_free_password_count(event: Event, info, **kwargs):
        if not event.can_user_administer(info.context.user):
            raise PermissionDenied()
        return event.ticket_system_passwords.free().count()

    @staticmethod
    @login_required
    def resolve_used_password_count(event: Event, info, **kwargs):
        if not event.can_user_administer(info.context.user):
            raise PermissionDenied()
        return event.ticket_system_passwords.used().count()

    @staticmethod
    def resolve_url(event: Event, info, **kwargs):
        return EventAPIService.get_visible_ticket_system_url(
            event, event.ticket_system_url, info.context.user
        )

    @staticmethod
    def resolve_end_time(event: Event, info, **kwargs):
        return event.ticket_system_end_time


class TicketmasterEventTicketSystem(ExternalEventTicketSystem):
    class Meta:
        interfaces = (EventTicketSystem,)


class LippupisteEventTicketSystem(ExternalEventTicketSystem):
    class Meta:
        interfaces = (EventTicketSystem,)


class TixlyEventTicketSystem(ExternalEventTicketSystem):
    class Meta:
        interfaces = (EventTicketSystem,)


class InternalEventTicketSystem(ObjectType):
    class Meta:
        interfaces = (EventTicketSystem,)


class EventTranslationType(DjangoObjectType):
    language_code = LanguageEnum(required=True)

    class Meta:
        model = EventTranslation
        exclude = ("id", "master")


class EventsConnection(graphene.Connection):
    class Meta:
        abstract = True

    count = graphene.Int(required=True)

    def resolve_count(self, info, **kwargs):
        """Return the total count of events matching the connection query."""
        return self.length


class PrefetchableFilterConnectionField(DjangoFilterConnectionField):
    """
    FilterConnectionField that supports returning a pre-filtered Python list.

    When `EventNode.resolve_occurrences` detects that `_prefetched_upcoming_occurrences`
    is populated and only `upcoming=True` (plus standard Relay pagination args) was
    requested, it returns the prefetched list directly. Returning that list here
    is safe because the `Prefetch` queryset in `EventSearchService.get_base_queryset`
    already applied `Occurrence.objects.user_can_view(user).upcoming()`, capacity
    annotations, and chronological ordering.
    """

    @classmethod
    def resolve_queryset(
        cls, connection, iterable, info, args, filtering_args, filterset_class
    ):
        """
        Resolve the queryset or pass through an already-filtered Python list.
        """
        if isinstance(iterable, list):
            return iterable
        return super().resolve_queryset(
            connection, iterable, info, args, filtering_args, filterset_class
        )


class EventNode(DjangoObjectType):
    name = graphene.String()
    description = graphene.String()
    short_description = graphene.String()
    image_alt_text = graphene.String()
    participants_per_invite = EventParticipantsPerInvite(required=True)
    ticket_system = graphene.Field(EventTicketSystem)
    organisation = graphene.Field("organisations.schema.OrganisationNode")
    theme_paths = graphene.List(graphene.NonNull(ThemePathNode), required=True)
    occurrences = PrefetchableFilterConnectionField("events.schema.OccurrenceNode")
    can_user_administer = graphene.Boolean()
    can_child_enroll = graphene.Boolean(child_id=graphene.ID(required=True))
    enrolment_denied_reason = EnrolmentDeniedReasonEnum(
        child_id=graphene.ID(required=True),
        description=ENROLMENT_DENIED_REASON_DESCRIPTION,
    )

    class Meta:
        model = Event
        interfaces = (relay.Node,)
        connection_class = EventsConnection
        filterset_class = EventFilter
        fields = (
            "id",
            "created_at",
            "updated_at",
            "image",
            "image_alt_text",
            "participants_per_invite",
            "duration",
            "capacity_per_occurrence",
            "published_at",
            "registration_opens_at",
            "project",
            "event_group",
            "ready_for_event_group_publishing",
            "translations",
            "occurrences",
            "messages",
            "name",
            "description",
            "short_description",
            "ticket_system",
            "organisation",
            "theme_paths",
            "can_user_administer",
        )

    def resolve_can_user_administer(self, info):
        return self.can_user_administer(
            info.context.user,
            user_organisation_ids=UserRequestCache.get_organisation_ids(info),
        )

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        lang = get_language()
        return (
            queryset.user_can_view(info.context.user)
            .select_related("project")
            .prefetch_related(
                Prefetch(
                    "translations",
                    queryset=EventTranslation.objects.order_by("language_code"),
                ),
                Prefetch(
                    "theme_paths",
                    queryset=ThemePathNode.get_queryset(ThemePath.objects.all(), info),
                ),
            )
            .order_by("-created_at")
            .language(lang)
        )

    @classmethod
    @login_required
    def get_node(cls, info, id):
        return super().get_node(info, id)

    def resolve_theme_paths(self, info, **kwargs):
        prefetch_related_objects(
            [self],
            Prefetch(
                "theme_paths",
                queryset=ThemePathNode.get_queryset(ThemePath.objects.all(), info),
            ),
        )
        return self.theme_paths.all()

    def resolve_image(self, info, **kwargs):
        if self.image:
            return info.context.build_absolute_uri(self.image.url)
        return ""

    def resolve_occurrences(self, info, **kwargs):
        if (
            hasattr(self, "_prefetched_upcoming_occurrences")
            and set(kwargs.keys())
            <= {"upcoming", "first", "after", "last", "before", "offset"}
            and kwargs.get("upcoming") is True
        ):
            return self._prefetched_upcoming_occurrences
        return self.occurrences.annotate(
            enrolment_count=Count("enrolments", distinct=True)
        ).order_by("time")

    def resolve_translations(self, info, **kwargs):
        return self.translations.order_by("language_code")

    def resolve_ticket_system(self, info, **kwargs):
        # Event object is needed for resolving EventTicketSystem fields
        return self

    def resolve_can_child_enroll(self: Event, info, **kwargs) -> Optional[bool]:
        child = ChildRequestCache.get_or_fetch(info, kwargs["child_id"])
        return self.can_child_enroll(child)

    def resolve_enrolment_denied_reason(self: Event, info, **kwargs):
        child = ChildRequestCache.get_or_fetch(info, kwargs["child_id"])
        return self.get_enrolment_denied_reason(child)


class EventConnection(Connection):
    class Meta:
        node = EventNode


class EventGroupTranslationType(DjangoObjectType):
    language_code = LanguageEnum(required=True)

    class Meta:
        model = EventGroupTranslation
        exclude = ("id", "master")


class EventGroupNode(DjangoObjectType):
    name = graphene.String()
    description = graphene.String()
    short_description = graphene.String()
    image_alt_text = graphene.String()
    invitation_message = graphene.String(
        format=InvitationMessageFormatEnum(
            default_value=InvitationMessageFormat.TEXT.value,
            description=(
                "Format of the invitation message. "
                "Defaults to plain text without HTML tags."
            ),
        ),
        description=(
            "Invitation letter for the event group in the active language, "
            "without email footer/unsubscribe notes."
        ),
    )
    can_child_enroll = graphene.Boolean(child_id=graphene.ID(required=True))
    enrolment_denied_reason = EnrolmentDeniedReasonEnum(
        child_id=graphene.ID(required=True),
        description=ENROLMENT_DENIED_REASON_DESCRIPTION,
    )

    class Meta:
        model = EventGroup
        interfaces = (relay.Node,)
        fields = (
            "id",
            "created_at",
            "updated_at",
            "name",
            "description",
            "short_description",
            "image",
            "image_alt_text",
            "published_at",
            "project",
            "translations",
            "events",
        )
        filter_fields = ("project_id",)

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        lang = get_language()
        return (
            queryset.user_can_view(info.context.user)
            .prefetch_related(
                Prefetch(
                    "translations",
                    queryset=EventGroupTranslation.objects.order_by("language_code"),
                )
            )
            .order_by("-created_at")
            .language(lang)
        )

    @classmethod
    @login_required
    def get_node(cls, info, id):
        return super().get_node(info, id)

    def resolve_translations(self: EventGroup, info, **kwargs):
        return self.translations.order_by("language_code")

    def resolve_can_child_enroll(self: EventGroup, info, **kwargs) -> Optional[bool]:
        child = ChildRequestCache.get_or_fetch(info, kwargs["child_id"])
        return self.can_child_enroll(child)

    def resolve_enrolment_denied_reason(self: EventGroup, info, **kwargs):
        child = ChildRequestCache.get_or_fetch(info, kwargs["child_id"])
        return self.get_enrolment_denied_reason(child)

    def resolve_invitation_message(
        self: EventGroup,
        info,
        format=InvitationMessageFormat.TEXT.value,
        **kwargs,
    ) -> Optional[str]:
        message_format = InvitationMessageFormat(
            getattr(format, "value", format) or InvitationMessageFormat.TEXT.value
        )
        return EventAPIService.get_invitation_message(
            self, message_format=message_format
        )


class EventOrEventGroupUnion(graphene.Union):
    class Meta:
        types = (EventNode, EventGroupNode)


class EventOrEventGroupConnection(Connection):
    class Meta:
        node = EventOrEventGroupUnion


class EventGroupConnection(Connection):
    class Meta:
        node = EventGroupNode


class OccurrenceTicketSystem(graphene.Interface):
    # workaround needed because we have field named "type"
    type_ = TicketSystem(required=True, name="type")

    def resolve_type_(self, info, **kwargs):
        return self.event.ticket_system

    @classmethod
    def resolve_type(cls, instance, info):
        ticket_system = instance.event.ticket_system

        if ticket_system == Event.INTERNAL:
            return InternalOccurrenceTicketSystem
        elif ticket_system == Event.TICKETMASTER:
            return TicketmasterOccurrenceTicketSystem
        elif ticket_system == Event.LIPPUPISTE:
            return LippupisteOccurrenceTicketSystem
        elif ticket_system == Event.TIXLY:
            return TixlyOccurrenceTicketSystem
        else:
            raise InvalidTicketSystemError(f'Invalid ticket system "{ticket_system}".')


class ExternalOccurrenceTicketSystem(ObjectType):
    url = graphene.String(description=TICKET_SYSTEM_URL_DESCRIPTION)

    def resolve_url(self: Occurrence, info, **kwargs):
        return EventAPIService.get_visible_ticket_system_url(
            self.event, self.ticket_system_url, info.context.user
        )


class TicketmasterOccurrenceTicketSystem(ExternalOccurrenceTicketSystem):
    class Meta:
        interfaces = (OccurrenceTicketSystem,)


class LippupisteOccurrenceTicketSystem(ExternalOccurrenceTicketSystem):
    class Meta:
        interfaces = (OccurrenceTicketSystem,)


class TixlyOccurrenceTicketSystem(ExternalOccurrenceTicketSystem):
    class Meta:
        interfaces = (OccurrenceTicketSystem,)


class InternalOccurrenceTicketSystem(ObjectType):
    class Meta:
        interfaces = (OccurrenceTicketSystem,)


class OccurrenceNode(DjangoObjectType):
    remaining_capacity = graphene.Int()
    enrolment_count = graphene.Int(required=True)
    attended_enrolment_count = graphene.Int(required=True)
    handled_enrolment_count = graphene.Int(
        required=True,
        description=(
            "Number of enrolments whose attendance has been handled "
            "(marked arrived or absent)."
        ),
    )
    attended_count_override = graphene.Int(
        description=(
            "Read-only total (children + adults) of the manual arrival override, or "
            "null when no override is set. When set, reports and Admin UI use it "
            "instead of calculatedAttendedSeats."
        ),
    )
    attended_children_count_override = graphene.Int(
        description=(
            "Manual override for arrived children. Set together with "
            "attendedAdultsCountOverride, or both null."
        ),
    )
    attended_adults_count_override = graphene.Int(
        description=(
            "Manual override for arrived adults. Set together with "
            "attendedChildrenCountOverride, or both null."
        ),
    )
    attended_seats = graphene.Int(
        required=True,
        description=(
            "Effective arrived physical seats (children and adults), using "
            "the arrival count override (attendedCountOverride) when set."
        ),
    )
    calculated_attended_seats = graphene.Int(
        required=True,
        description=(
            "Sum of arrived physical seats calculated from enrolments, ignoring "
            "the arrival count override."
        ),
    )
    pending_arrival_seats = graphene.Int(
        required=True,
        description=(
            "Booked physical seats belonging to enrolled tickets not yet marked "
            "arrived or absent."
        ),
    )
    remaining_empty_seats = graphene.Int(
        description=(
            "Total physical seats currently unoccupied in the occurrence "
            "(capacity minus attendedSeats), or null if capacity is unset."
        ),
    )
    seat_count = graphene.Int(required=True)
    free_spot_notification_subscription_count = graphene.Int(required=True)
    capacity = graphene.Int()
    child_has_free_spot_notification_subscription = graphene.Boolean(
        child_id=graphene.ID()
    )
    ticket_system = graphene.Field(
        OccurrenceTicketSystem,
        deprecation_reason=(
            "There is no need for this because the only field ticketSystemUrl has been "
            "moved to EventNode.ticketSystem."
        ),
    )
    accessibilities = graphene.List(graphene.NonNull(AccessibilityNode), required=True)
    languages = graphene.List(graphene.NonNull(LanguageNode), required=True)

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        VenueTranslation = apps.get_model("venues", "VenueTranslation")

        return (
            queryset.user_can_view(info.context.user)
            .with_end_time()
            .with_doorway_metrics()
            .with_free_spot_notification_subscription_count()
            .order_by("time")
            .select_related("event", "event__project", "venue", "venue__project")
            .prefetch_related(
                Prefetch(
                    "venue__translations",
                    queryset=VenueTranslation.objects.order_by("language_code"),
                    to_attr="prefetched_translations",
                ),
                Prefetch(
                    "accessibilities",
                    queryset=AccessibilityNode.get_queryset(
                        Accessibility.objects.all(), info
                    ),
                ),
                Prefetch(
                    "languages",
                    queryset=LanguageNode.get_queryset(Language.objects.all(), info),
                ),
            )
        )

    @classmethod
    @login_required
    def get_node(cls, info, id):
        return super().get_node(info, id)

    def resolve_remaining_capacity(self, info, **kwargs):
        return self.get_remaining_capacity()

    def resolve_enrolment_count(self, info, **kwargs):
        return self.get_enrolment_count()

    def resolve_attended_enrolment_count(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_attended_enrolment_count()

    def resolve_handled_enrolment_count(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_handled_enrolment_count()

    @staticmethod
    def _resolve_override_field(occurrence, info, field_name: str):
        OccurrenceAPIService.check_can_user_administer(occurrence, info)
        if occurrence.event.is_external_ticket_system_event:
            return None
        return getattr(occurrence, field_name)

    def resolve_attended_count_override(self, info, **kwargs):
        return OccurrenceNode._resolve_override_field(
            self, info, "attended_count_override"
        )

    def resolve_attended_children_count_override(self, info, **kwargs):
        return OccurrenceNode._resolve_override_field(
            self, info, "attended_children_count_override"
        )

    def resolve_attended_adults_count_override(self, info, **kwargs):
        return OccurrenceNode._resolve_override_field(
            self, info, "attended_adults_count_override"
        )

    def resolve_attended_seats(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_attended_seats()

    def resolve_calculated_attended_seats(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_calculated_attended_seats()

    def resolve_pending_arrival_seats(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_pending_arrival_seats()

    def resolve_remaining_empty_seats(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_remaining_empty_seats()

    def resolve_free_spot_notification_subscription_count(self, info, **kwargs):
        OccurrenceAPIService.check_can_user_administer(self, info)
        return self.get_free_spot_notification_subscription_count()

    def resolve_capacity(self, info, **kwargs):
        return self.get_capacity()

    def resolve_seat_count(self, info, **kwargs):
        return self.get_reserved_seats()

    def resolve_child_has_free_spot_notification_subscription(self, info, **kwargs):
        child_id = get_node_id_from_global_id(kwargs["child_id"], "ChildNode")
        if not child_id:
            return None

        try:
            return (
                Child.objects.user_can_view(info.context.user)
                .get(pk=child_id)
                .free_spot_notification_subscriptions.filter(occurrence_id=self.id)
                .exists()
            )
        except Child.DoesNotExist:
            return None

    def resolve_ticket_system(self, info, **kwargs):
        # Occurrence object is needed for resolving OccurrenceTicketSystem fields
        return self

    def resolve_accessibilities(self, info, **kwargs):
        prefetch_related_objects(
            [self],
            Prefetch(
                "accessibilities",
                queryset=AccessibilityNode.get_queryset(
                    Accessibility.objects.all(), info
                ),
            ),
        )
        return self.accessibilities.all()

    def resolve_languages(self, info, **kwargs):
        prefetch_related_objects(
            [self],
            Prefetch(
                "languages",
                queryset=LanguageNode.get_queryset(Language.objects.all(), info),
            ),
        )
        return self.languages.all()

    @bypass_get_queryset
    def resolve_venue(self, info, **kwargs):
        """
        Bypass VenueNode.get_queryset to avoid N+1 queries.

        By default in graphene-django, if a related DjangoObjectType overrides
        `get_queryset()` (as VenueNode does), graphene-django wraps the relation
        resolver in a helper that calls `VenueNode.get_node(info, pk)`. This
        forces a fresh SQL query for every single occurrence in the list,
        ignoring any `.select_related("venue")` on the parent queryset.

        The `@bypass_get_queryset` decorator (from `graphene_django.utils`)
        sets `_bypass_get_queryset = True` on this resolver. Graphene-django's
        field converter checks this flag and skips the wrapping query, allowing
        Django ORM's already-joined `self.venue` to be returned directly.
        """
        return self.venue

    class Meta:
        model = Occurrence
        interfaces = (relay.Node,)
        filterset_class = OccurrenceFilter
        fields = (
            "id",
            "created_at",
            "updated_at",
            "time",
            "event",
            "venue",
            "children",
            "enrolments",
            "capacity",
            "capacity_override",
            "remaining_capacity",
            "enrolment_count",
            "seat_count",
            "free_spot_notification_subscriptions",
            "child_has_free_spot_notification_subscription",
            "ticket_system",
            "accessibilities",
            "languages",
        )


@auditlog_access
class EnrolmentNode(DjangoObjectType):
    reference_id = graphene.String(description="An unique encoded reference id")
    attended = graphene.Boolean(
        description=(
            "Indicates whether the ticket has been handled and someone with the ticket "
            "has attended: true if handled and at least one participant attended, "
            "false if handled and no one attended, or null if not yet handled."
        )
    )
    total_seats = graphene.Int(
        required=True,
        description=(
            "Total physical seats reserved by this enrolment "
            "(2 + extraChildrenCount + extraGuardiansCount)."
        ),
    )
    booked_children_count = graphene.Int(
        required=True,
        description=(
            "Read-only number of children booked on this enrolment "
            "(1 + extraChildrenCount)."
        ),
    )
    booked_guardians_count = graphene.Int(
        required=True,
        description=(
            "Read-only number of adults/guardians booked on this enrolment "
            "(1 + extraGuardiansCount)."
        ),
    )
    arrived_seats = graphene.Int(
        required=True,
        description=(
            "Total arrived physical seats recorded for this enrolment "
            "(arrivedChildrenCount + arrivedGuardiansCount, or totalSeats fallback "
            "if attended=True without explicit counts)."
        ),
    )

    class Meta:
        model = Enrolment
        interfaces = (relay.Node,)
        fields = (
            "occurrence",
            "child",
            "attended",
            "arrived_children_count",
            "arrived_guardians_count",
            "extra_children_count",
            "extra_guardians_count",
            "created_at",
            "updated_at",
        )

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        return queryset.user_can_view(info.context.user)

    def resolve_reference_id(self, info, **kwargs):
        return self.reference_id

    def resolve_total_seats(self, info, **kwargs):
        return self.total_seats

    def resolve_booked_children_count(self, info, **kwargs):
        return self.booked_children_count

    def resolve_booked_guardians_count(self, info, **kwargs):
        return self.booked_guardians_count

    def resolve_arrived_seats(self, info, **kwargs):
        return self.arrived_seats


@auditlog_access
class ExternalTicketSystemEnrolmentNode(DjangoObjectType):
    created_at = graphene.DateTime(required=True)

    class Meta:
        abstract = True

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        user = info.context.user
        guardian_q = Q(child__guardians__user=user)
        admin_q = Q(child__project__in=user.administered_projects)
        if not user.is_system_administrator:
            admin_q &= Q(event__organisation__in=user.organisations.all())
        return queryset.filter(guardian_q | admin_q).distinct()

    def resolve_created_at(self, info):
        return self.assigned_at


class TicketmasterEnrolmentNode(ExternalTicketSystemEnrolmentNode):
    class Meta:
        model = TicketSystemPassword
        interfaces = (relay.Node,)
        fields = ("event", "created_at")

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        q = super().get_queryset(queryset, info)
        return q.filter(event__ticket_system=Event.TICKETMASTER)


class LippupisteEnrolmentNode(ExternalTicketSystemEnrolmentNode):
    class Meta:
        model = TicketSystemPassword
        interfaces = (relay.Node,)
        fields = ("event", "created_at")

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        return (
            super()
            .get_queryset(queryset, info)
            .filter(event__ticket_system=Event.LIPPUPISTE)
        )


class TixlyEnrolmentNode(ExternalTicketSystemEnrolmentNode):
    class Meta:
        model = TicketSystemPassword
        interfaces = (relay.Node,)
        fields = ("event", "created_at")

    @classmethod
    @login_required
    def get_queryset(cls, queryset, info):
        return (
            super()
            .get_queryset(queryset, info)
            .filter(event__ticket_system=Event.TIXLY)
        )


class InternalOrTicketSystemEnrolmentUnion(graphene.Union):
    class Meta:
        types = (
            EnrolmentNode,
            TicketmasterEnrolmentNode,
            LippupisteEnrolmentNode,
            TixlyEnrolmentNode,
        )


class InternalOrTicketSystemEnrolmentConnection(Connection):
    class Meta:
        node = InternalOrTicketSystemEnrolmentUnion


# In KK-1224, `verifyTicket` and `updateTicketAttended` were left accessible without
# authentication so doorway QR scanners can verify tickets via their secret referenceId.
# All fields on `OccurrenceArrivalStatusNode` are marked deprecated to document that
# occurrence-wide arrival totals should eventually move behind authenticated endpoints.
OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON = (
    "This field exposes potentially sensitive data "
    "and will be removed in a future release. "
    "Consider using a more secure method to access this information."
)


class OccurrenceArrivalStatusNode(ObjectType):
    enrolment_count = graphene.Int(
        required=True,
        description="**DEPRECATED:** Total number of enrolments for this occurrence.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    attended_enrolment_count = graphene.Int(
        required=True,
        description="**DEPRECATED:**  Number of enrolments marked as attended "
        "for this occurrence.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    handled_enrolment_count = graphene.Int(
        required=True,
        description="**DEPRECATED:** Number of enrolments whose attendance has been "
        "processed (arrived or absent) for this occurrence.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    attended_seats = graphene.Int(
        required=True,
        description="**DEPRECATED:** Effective count of arrived physical seats "
        "(using the arrival count override when set) for this occurrence.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    reserved_seats = graphene.Int(
        required=True,
        description="**DEPRECATED:** Total reserved physical seats "
        "for this occurrence.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    capacity = graphene.Int(
        description="**DEPRECATED:** Total physical seat capacity for this occurrence.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    pending_arrival_seats = graphene.Int(
        required=True,
        description="**DEPRECATED:** Booked physical seats belonging to enrolled "
        "tickets whose attendance has not been processed yet.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )
    remaining_empty_seats = graphene.Int(
        description="**DEPRECATED:** Total physical seats currently unoccupied in "
        "this occurrence (capacity minus arrived seats), or null if capacity is unset.",
        deprecation_reason=OCCURRENCE_ARRIVAL_STATUS_FIELD_DEPRECATION_REASON,
    )


class TicketVerificationNode(ObjectType):
    event_name = graphene.String(required=True, description="The name of the event")
    occurrence_time = graphene.DateTime(
        required=True, description="The time of the event occurrence"
    )
    venue_name = graphene.String(description="The name of the venue")
    validity = graphene.Boolean(required=True)
    attended = graphene.Boolean(
        description=(
            "Indicates whether the ticket has been handled and someone with the ticket "
            "has attended: true if handled and at least one participant attended, "
            "false if handled and no one attended, or null if not yet handled."
        )
    )
    booked_children_count = graphene.Int(
        required=True,
        description="Read-only number of children booked on this ticket.",
    )
    booked_guardians_count = graphene.Int(
        required=True,
        description="Read-only number of adults/guardians booked on this ticket.",
    )
    arrived_children_count = graphene.Int(
        description="Number of arrived children recorded for this ticket, "
        "or null if unset.",
    )
    arrived_guardians_count = graphene.Int(
        description="Number of arrived adults/guardians recorded for this ticket, "
        "or null if unset.",
    )

    # Occurrence arrival status should not be public information.
    # The information of this node should be moved in another node
    # e.g. in OccurrenceNode, where it would always be available and
    # not only by verifying a ticket. The information should need
    # an authorization so it should not be available for anonymous users.
    occurrence_arrival_status = graphene.Field(
        OccurrenceArrivalStatusNode,
        description=(
            "**DEPRECATED:** Use `OccurrenceNode` instead (requires authorization). "
            "Provides a summary of arrivals for this occurrence. "
            "This field will be removed in a future release "
            "to protect sensitive attendance data."
        ),
        deprecation_reason="This field exposes potentially sensitive data "
        "and will be removed in a future release. "
        "The attendance information should not be publicly available.",
    )


def _build_ticket_verification_node(
    enrolment: Enrolment, validity: bool
) -> TicketVerificationNode:
    """Build a TicketVerificationNode with arrival summary for a verified ticket."""
    occurrence_qs = Occurrence.objects.select_related(
        "event", "venue"
    ).prefetch_related("event__translations", "venue__translations")
    if validity:
        occurrence_qs = occurrence_qs.with_doorway_metrics(
            include_remaining_capacity=False
        )
    occurrence = occurrence_qs.get(pk=enrolment.occurrence_id)
    occurrence_arrival_status = (
        OccurrenceArrivalStatusNode(
            enrolment_count=occurrence.get_enrolment_count(),
            attended_enrolment_count=occurrence.get_attended_enrolment_count(),
            handled_enrolment_count=occurrence.get_handled_enrolment_count(),
            attended_seats=occurrence.get_attended_seats(),
            reserved_seats=occurrence.get_reserved_seats(),
            capacity=occurrence.get_capacity(),
            pending_arrival_seats=occurrence.get_pending_arrival_seats(),
            remaining_empty_seats=occurrence.get_remaining_empty_seats(),
        )
        if validity
        else None
    )
    return TicketVerificationNode(
        event_name=occurrence.event.name,
        occurrence_time=occurrence.time,
        venue_name=occurrence.venue.name,
        validity=validity,
        attended=enrolment.attended,
        booked_children_count=enrolment.booked_children_count,
        booked_guardians_count=enrolment.booked_guardians_count,
        arrived_children_count=enrolment.arrived_children_count,
        arrived_guardians_count=enrolment.arrived_guardians_count,
        occurrence_arrival_status=occurrence_arrival_status,
    )


class EventTranslationsInput(graphene.InputObjectType):
    name = graphene.String()
    short_description = graphene.String()
    description = graphene.String()
    image_alt_text = graphene.String()
    language_code = LanguageEnum(required=True)


class AddEventTicketSystemInput(graphene.InputObjectType):
    type = TicketSystem(required=True)
    # Keep this optional until Kukkuu admin supports the field.
    url = graphene.String()
    # Note: end_time is deprecated in favor of external event occurrences.
    end_time = graphene.String(deprecation_reason=EVENT_END_TIME_DEPRECATION_REASON)


class UpdateEventTicketSystemInput(graphene.InputObjectType):
    url = graphene.String()
    # Note: end_time is deprecated in favor of external event occurrences.
    end_time = graphene.String(deprecation_reason=EVENT_END_TIME_DEPRECATION_REASON)


class ImportTicketSystemPasswordsMutation(graphene.relay.ClientIDMutation):
    class Input:
        event_id = graphene.GlobalID(required=True)
        passwords = graphene.List(graphene.NonNull(graphene.String), required=True)

    event = graphene.Field(EventNode)
    passwords = graphene.List(
        graphene.String, description="A list of imported passwords"
    )
    errors = graphene.List(
        ErrorType,
        description="A list of passwords which could not be imported",
    )

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event_id = get_node_id_from_global_id(kwargs.get("event_id"), "EventNode")
        given_passwords = kwargs.get("passwords")

        if not given_passwords:
            raise TicketSystemPasswordNothingToImportError(
                "There is no passwords given to be imported. "
                "At least 1 password required."
            )

        try:
            event = Event.objects.user_can_view(info.context.user).get(pk=event_id)
        except Event.DoesNotExist as e:
            raise ObjectDoesNotExistError(e)

        # Save passwords one by one instead of bulk, to also collect the errors...
        (imported_passwords, errors) = cls._create_batch(
            event,
            [
                TicketSystemPassword(event=event, value=password)
                for password in given_passwords
            ],
        )

        return ImportTicketSystemPasswordsMutation(
            event=event,
            passwords=[
                ticket_system_password.value
                for ticket_system_password in imported_passwords
            ],
            errors=errors,
        )

    @classmethod
    def _create_batch(cls, event: Event, passwords_batch: List[TicketSystemPassword]):
        # Fetch the existing passwords for integrity test, because
        # if the passwords already exists,
        # an integrity error will be raised by bulk_create.
        existing_passwords = TicketSystemPassword.objects.filter(
            event=event, value__in=[p.value for p in passwords_batch]
        )
        # The errors can be collected before the bulk-create.
        # The Django's bulk_create does not return any errors or PKs
        # that could be used to check which instances were created and which were not.
        errors = (
            cls._get_errors_field_value(e.value for e in existing_passwords)
            if existing_passwords
            else None
        )

        passwords_to_be_imported = [
            p
            for p in passwords_batch
            if p.value not in [e.value for e in existing_passwords]
        ]

        imported_passwords = TicketSystemPassword.objects.bulk_create(
            passwords_to_be_imported
        )

        return imported_passwords, errors

    @classmethod
    def _get_errors_field_value(cls, passwords_with_errors: List[str]):
        return (
            [
                ErrorType(
                    field="passwords", message="Could not import password", value=p
                )
                for p in passwords_with_errors
            ]
            if passwords_with_errors
            else None
        )


class AssignTicketSystemPasswordMutation(graphene.relay.ClientIDMutation):
    class Input:
        event_id = graphene.GlobalID(required=True)
        child_id = graphene.GlobalID(required=True)

    event = graphene.Field(EventNode)
    child = graphene.Field(ChildNode)
    password = graphene.String(description="The assigned ticket system password")

    @classmethod
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event_id = get_node_id_from_global_id(kwargs.get("event_id"), "EventNode")
        child_id = get_node_id_from_global_id(kwargs.get("child_id"), "ChildNode")

        try:
            event = Event.objects.user_can_view(info.context.user).get(pk=event_id)
            child = Child.objects.user_can_update(info.context.user).get(pk=child_id)
        except (Event.DoesNotExist, Child.DoesNotExist) as e:
            raise ObjectDoesNotExistError(e)

        if event.ticket_system == Event.INTERNAL:
            raise ApiUsageError(
                "Password can not be assigned to internal ticket system event"
            )

        if reason := event.get_enrolment_denied_reason(child):
            raise ENROLMENT_DENIED_REASON_TO_GRAPHQL_ERROR[reason]

        try:
            password = TicketSystemPassword.objects.assign(event=event, child=child)
        except NoFreePasswordsError as e:
            raise NoFreeTicketSystemPasswordsError(str(e))
        except PasswordAlreadyAssignedError as e:
            raise TicketSystemPasswordAlreadyAssignedError(str(e))

        ChildRequestCache.invalidate(info, child.id)

        return AssignTicketSystemPasswordMutation(
            event=event, child=child, password=password.value
        )


class EventInputMixin:
    translations = graphene.List(EventTranslationsInput)
    duration = graphene.Int()
    participants_per_invite = EventParticipantsPerInvite(required=True)
    capacity_per_occurrence = graphene.Int(
        description="Required for internal ticket system events."
    )
    image = Upload()
    project_id = graphene.GlobalID()
    organisation_id = graphene.GlobalID()
    event_group_id = graphene.GlobalID(required=False)
    ready_for_event_group_publishing = graphene.Boolean()
    ticket_system = AddEventTicketSystemInput()


class AddEventMutation(graphene.relay.ClientIDMutation):
    class Input(EventInputMixin):
        theme_path_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            required=True,
            description="At least one theme path is required.",
        )

    event = graphene.Field(EventNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        return AddEventMutation(event=EventAPIService.create_event(info, kwargs))


class CopyEventMutation(graphene.relay.ClientIDMutation):
    class Input(EventInputMixin):
        source_event_id = graphene.GlobalID(required=True)
        theme_path_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            description="Omit to copy the source event's theme paths. "
            "If given, at least one theme path is required. "
            "The resulting theme paths must not be empty.",
        )

    event = graphene.Field(EventNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        source = get_obj_if_user_can_administer(
            info, kwargs.pop("source_event_id"), Event
        )
        return CopyEventMutation(
            event=EventAPIService.create_event(info, kwargs, source_event=source)
        )


class UpdateEventMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()
        duration = graphene.Int()
        participants_per_invite = EventParticipantsPerInvite()
        capacity_per_occurrence = graphene.Int()
        image = Upload()
        translations = graphene.List(EventTranslationsInput)
        project_id = graphene.GlobalID(required=False)
        organisation_id = graphene.GlobalID(required=False)
        event_group_id = graphene.GlobalID(required=False)
        ready_for_event_group_publishing = graphene.Boolean()
        ticket_system = UpdateEventTicketSystemInput()
        theme_path_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            description="Omit to keep the current theme paths. "
            "If given, at least one theme path is required.",
        )

    event = graphene.Field(EventNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        return UpdateEventMutation(event=EventAPIService.update_event(info, kwargs))


class DeleteEventMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event = get_obj_if_user_can_administer(info, kwargs["id"], Event)
        event.delete()

        logger.info(f"user {info.context.user.uuid} deleted event {event}")

        return DeleteEventMutation()


class EnrolOccurrenceMutation(graphene.relay.ClientIDMutation):
    class Input:
        occurrence_id = graphene.GlobalID(description="Occurrence id of event")
        child_id = graphene.GlobalID(description="Guardian's child id")
        extra_children_count = graphene.Int(
            default_value=0, description="Count of extra children in enrolment"
        )
        extra_guardians_count = graphene.Int(
            default_value=0, description="Count of extra guardians in enrolment"
        )

    enrolment = graphene.Field(EnrolmentNode)

    @classmethod
    @login_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        occurrence_id = from_global_id(kwargs["occurrence_id"])[1]
        child_id = from_global_id(kwargs["child_id"])[1]
        extra_children_count = kwargs.get("extra_children_count", 0) or 0
        extra_guardians_count = kwargs.get("extra_guardians_count", 0) or 0
        user = info.context.user
        try:
            occurrence = (
                Occurrence.objects.select_for_update(of=("self",))
                .select_related("event", "event__project")
                .get(pk=occurrence_id)
            )
        except Occurrence.DoesNotExist as e:
            raise ObjectDoesNotExistError(e)

        if occurrence.event.is_external_ticket_system_event:
            raise ApiUsageError(
                _(
                    "Direct enrolment is not supported for external ticket system "
                    "events. Use ticket system passwords instead."
                )
            )
        try:
            child = Child.objects.user_can_update(user).get(pk=child_id)
        except Child.DoesNotExist as e:
            raise ObjectDoesNotExistError(e)

        validate_extra_participants(
            occurrence.event, extra_children_count, extra_guardians_count
        )
        requested_seats = (
            MIN_SEATS_PER_ENROLMENT + extra_children_count + extra_guardians_count
        )
        validate_enrolment(child, occurrence, requested_seats=requested_seats)
        enrolment = Enrolment.objects.create(
            child=child,
            occurrence=occurrence,
            extra_children_count=extra_children_count,
            extra_guardians_count=extra_guardians_count,
        )
        ChildRequestCache.invalidate(info, child.id)

        logger.info(
            f"user {user.uuid} enrolled child {child.pk} to occurrence {occurrence}"
        )

        return EnrolOccurrenceMutation(enrolment=enrolment)


class UnenrolOccurrenceMutation(graphene.relay.ClientIDMutation):
    class Input:
        occurrence_id = graphene.GlobalID(description="Occurrence id of event")
        child_id = graphene.GlobalID(description="Guardian's child id")

    occurrence = graphene.Field(OccurrenceNode)
    child = graphene.Field(ChildNode)

    @classmethod
    @login_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        occurrence_id = from_global_id(kwargs["occurrence_id"])[1]
        child_id = from_global_id(kwargs["child_id"])[1]
        user = info.context.user
        try:
            child = Child.objects.user_can_update(user).get(pk=child_id)
        except Child.DoesNotExist as e:
            raise ObjectDoesNotExistError(e)

        try:
            enrolment = child.enrolments.select_related("occurrence").get(
                occurrence_id=occurrence_id
            )
        except Enrolment.DoesNotExist as e:
            raise ObjectDoesNotExistError(e)

        validate_enrolment_deletion(enrolment)

        occurrence = enrolment.occurrence
        enrolment.delete_and_send_notification()
        ChildRequestCache.invalidate(info, child.id)

        logger.info(
            f"user {user.uuid} unenrolled child {child.pk} from occurrence {occurrence}"
        )

        return UnenrolOccurrenceMutation(child=child, occurrence=occurrence)


class SetEnrolmentAttendanceMutation(graphene.relay.ClientIDMutation):
    class Input:
        enrolment_id = graphene.GlobalID()
        attended = graphene.Boolean(
            description=(
                "Indicates whether the ticket has been handled and someone with the "
                "ticket has attended: true if handled and at least one participant "
                "attended, false if handled and no one attended, or null if not yet "
                "handled. Optional when arrived counts are given."
            )
        )
        arrived_children_count = graphene.Int(
            description="Number of arrived children (0 to bookedChildrenCount)."
        )
        arrived_guardians_count = graphene.Int(
            description="Number of arrived adults/guardians "
            "(0 to bookedGuardiansCount)."
        )

    enrolment = graphene.Field(EnrolmentNode)

    @classmethod
    @login_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        has_attended = "attended" in kwargs
        arrived_children_count = kwargs.get("arrived_children_count")
        arrived_guardians_count = kwargs.get("arrived_guardians_count")
        if (
            not has_attended
            and arrived_children_count is None
            and arrived_guardians_count is None
        ):
            raise DataValidationError(
                '"attended" or arrived participant counts are required.'
            )

        enrolment = get_obj_if_user_can_administer(
            info, kwargs["enrolment_id"], Enrolment
        )

        EnrolmentAPIService.apply_arrival(
            enrolment,
            attended=kwargs["attended"] if has_attended else UNSET,
            arrived_children_count=arrived_children_count,
            arrived_guardians_count=arrived_guardians_count,
        )

        logger.info(
            f"user {info.context.user.uuid} updated enrolment {enrolment} arrival to "
            f"attended={enrolment.attended}, "
            f"children={enrolment.arrived_children_count}, "
            f"guardians={enrolment.arrived_guardians_count}"
        )

        return SetEnrolmentAttendanceMutation(enrolment=enrolment)


class OccurrenceTicketSystemInput(graphene.InputObjectType):
    url = graphene.String()


class AddOccurrenceMutation(graphene.relay.ClientIDMutation):
    class Input:
        time = graphene.DateTime(required=True)
        event_id = graphene.GlobalID()
        venue_id = graphene.GlobalID()
        language_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            required=True,
            description="Languages of the occurrence. At least one is required.",
        )
        capacity_override = graphene.Int()
        ticket_system = OccurrenceTicketSystemInput()
        accessibility_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            description="Accessibilities of the occurrence. Omit for none.",
        )

    occurrence = graphene.Field(OccurrenceNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        return AddOccurrenceMutation(
            occurrence=OccurrenceAPIService.create_occurrence(info, kwargs)
        )


class UpdateOccurrenceMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()
        time = graphene.DateTime()
        event_id = graphene.GlobalID(required=False)
        venue_id = graphene.GlobalID(required=False)
        language_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            description="Omit to keep the current languages. "
            "If given, replaces them. At least one is required.",
        )
        capacity_override = graphene.Int()
        attended_children_count_override = graphene.Int()
        attended_adults_count_override = graphene.Int()
        ticket_system = OccurrenceTicketSystemInput()
        accessibility_ids = graphene.List(
            graphene.NonNull(graphene.ID),
            description="Omit to keep the current accessibilities. "
            "If given, replaces them. An empty list removes them all.",
        )

    occurrence = graphene.Field(OccurrenceNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        return UpdateOccurrenceMutation(
            occurrence=OccurrenceAPIService.update_occurrence(info, kwargs)
        )


class DeleteOccurrenceMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        occurrence = get_obj_if_user_can_administer(info, kwargs["id"], Occurrence)
        if occurrence.event.is_external_ticket_system_event:
            raise DataValidationError(
                _("Cannot delete the occurrence of an external ticket system event.")
            )
        log_text = (
            f"user {info.context.user.uuid} deleted occurrence {occurrence} "
            f"of event {occurrence.event}"
        )
        enrolled_child_ids = list(occurrence.children.values_list("id", flat=True))
        occurrence.delete()
        for child_id in enrolled_child_ids:
            ChildRequestCache.invalidate(info, child_id)

        logger.info(log_text)

        return DeleteOccurrenceMutation()


class PublishEventMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()
        registration_opens_at = graphene.DateTime(
            required=True,
            description=(
                "The earliest time when children can be registered to the published "
                "event. Must be now or in the future."
            ),
        )

    event = graphene.Field(EventNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event = get_obj_if_user_can_administer(info, kwargs["id"], Event)
        user = info.context.user

        if not event.can_user_publish(user):
            raise PermissionDenied("No permission to publish the event.")

        if event.is_published():
            raise EventAlreadyPublishedError("Event is already published")

        try:
            event.publish(registration_opens_at=kwargs["registration_opens_at"])
        except ValidationError as e:
            kukkuu_error = get_kukkuu_error_by_code(e.code)
            if kukkuu_error:
                raise kukkuu_error(e.message)
            else:
                raise

        logger.info(f"user {user.uuid} published event {event}")

        return PublishEventMutation(event=event)


class EventGroupTranslationsInput(graphene.InputObjectType):
    name = graphene.String()
    short_description = graphene.String()
    description = graphene.String()
    image_alt_text = graphene.String()
    language_code = LanguageEnum(required=True)


class EventGroupInputMixin:
    translations = graphene.List(EventGroupTranslationsInput)
    project_id = graphene.GlobalID()
    image = Upload()


class AddEventGroupMutation(graphene.relay.ClientIDMutation):
    class Input(EventGroupInputMixin):
        pass

    event_group = graphene.Field(EventGroupNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        return AddEventGroupMutation(
            event_group=EventAPIService.create_event_group(info, kwargs)
        )


class CopyEventGroupMutation(graphene.relay.ClientIDMutation):
    class Input(EventGroupInputMixin):
        source_event_group_id = graphene.GlobalID(required=True)

    event_group = graphene.Field(EventGroupNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        source = get_obj_if_user_can_administer(
            info, kwargs.pop("source_event_group_id"), EventGroup
        )
        if not info.context.user.can_manage_event_groups_in_project(source.project):
            raise PermissionDenied(
                "You do not have permission to copy event groups from this project."
            )

        return CopyEventGroupMutation(
            event_group=EventAPIService.create_event_group(
                info, kwargs, source_event_group=source
            )
        )


class UpdateEventGroupMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()
        image = Upload()
        translations = graphene.List(EventGroupTranslationsInput)
        project_id = graphene.GlobalID(required=False)

    event_group = graphene.Field(EventGroupNode)

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event_group = get_obj_if_user_can_administer(info, kwargs.pop("id"), EventGroup)
        user = info.context.user
        project = event_group.project

        project_global_id = kwargs.pop("project_id", None)
        if project_global_id:
            project = get_obj_if_user_can_administer(info, project_global_id, Project)
            kwargs["project_id"] = project.pk

        if not user.can_manage_event_groups_in_project(project):
            raise PermissionDenied()

        try:
            update_object_with_translations(event_group, kwargs)
        except ValidationError as e:
            raise DataValidationError(str(e))

        logger.info(
            f"user {user.uuid} updated event group {event_group} with data {kwargs}"
        )

        return UpdateEventGroupMutation(event_group=event_group)


class DeleteEventGroupMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()

    @classmethod
    @project_user_required
    @transaction.atomic
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event_group = get_obj_if_user_can_administer(info, kwargs["id"], EventGroup)
        user = info.context.user

        if not user.can_manage_event_groups_in_project(event_group.project):
            raise PermissionDenied()

        event_group.delete()

        logger.info(f"user {user.uuid} deleted event group {event_group}")

        return DeleteEventGroupMutation()


class PublishEventGroupMutation(graphene.relay.ClientIDMutation):
    class Input:
        id = graphene.GlobalID()
        registration_opens_at = graphene.DateTime(
            required=True,
            description=(
                "The earliest time when children can be registered to the published "
                "events. Must be now or in the future. Set only to the unpublished "
                "events of the group, already published events are left unchanged."
            ),
        )

    event_group = graphene.Field(EventGroupNode)

    @classmethod
    @project_user_required
    @map_enums_to_values_in_kwargs
    def mutate_and_get_payload(cls, root, info, **kwargs):
        event_group = get_obj_if_user_can_administer(info, kwargs["id"], EventGroup)
        user = info.context.user

        if not event_group.can_user_publish(user):
            raise PermissionDenied("No permission to publish the event group.")

        try:
            # Republishing an event group is allowed if new unpublished events exist
            event_group.publish(registration_opens_at=kwargs["registration_opens_at"])
        except ValidationError as e:
            kukkuu_error = get_kukkuu_error_by_code(e.code)
            if kukkuu_error:
                raise kukkuu_error(e.message)
            else:
                raise

        logger.info(f"user {user.uuid} published event group {event_group}")

        return PublishEventGroupMutation(event_group=event_group)


class UpdateTicketAttendedMutation(graphene.relay.ClientIDMutation):
    class Input:
        reference_id = graphene.String(required=True)
        arrived_children_count = graphene.Int(required=True)
        arrived_guardians_count = graphene.Int(required=True)

    ticket = graphene.Field(TicketVerificationNode)

    @classmethod
    @transaction.atomic
    # NOTE: It's not ideal that this mutation is available through the public API
    # without any authorization, but in KK-1224, it was decided that it's approved.
    # Only the ticket owner and the admins (or the doorman) should know
    # the reference id of the ticket and the reference id is verified,
    # so if the ticket owner would make some changes to their attended status,
    # they would make harm only to themselves. The attended status is basically only
    # used to track how many person have arrived and how many are still left to come.
    def mutate_and_get_payload(cls, root, info, **kwargs):
        """With a reference id for a ticket,
        record arrived children and adults counts and update attended status.
        """
        enrolment_reference_id = kwargs.get("reference_id", None)
        enrolment, is_ticket_valid = check_ticket_validity(enrolment_reference_id)
        if not is_ticket_valid:
            raise TicketVerificationError("The ticket was invalid.")

        EnrolmentAPIService.apply_arrival(
            enrolment,
            arrived_children_count=kwargs["arrived_children_count"],
            arrived_guardians_count=kwargs["arrived_guardians_count"],
        )

        return UpdateTicketAttendedMutation(
            ticket=_build_ticket_verification_node(enrolment, is_ticket_valid)
        )


class Query:
    events = DjangoFilterConnectionField(EventNode)
    event_groups = DjangoFilterConnectionField(EventGroupNode)
    events_and_event_groups = graphene.ConnectionField(
        EventOrEventGroupConnection,
        project_id=graphene.ID(),
        upcoming=graphene.Boolean(),
        admin_only=graphene.Boolean(
            description=(
                "When true, return only events the current user can administer "
                "(scoped by administered projects and, for non-system-administrators, "
                "assigned organisations)."
            )
        ),
    )
    occurrences = DjangoFilterConnectionField(OccurrenceNode)

    event = relay.Node.Field(EventNode)
    event_group = relay.Node.Field(EventGroupNode)
    occurrence = relay.Node.Field(OccurrenceNode)
    verify_ticket = graphene.Field(
        TicketVerificationNode, reference_id=graphene.String(required=True)
    )

    @staticmethod
    def resolve_events_and_event_groups(_parent, info, **kwargs):
        event_qs = Event.objects.filter(event_group=None)
        event_group_qs = EventGroup.objects.all()

        if "project_id" in kwargs:
            project_id = get_node_id_from_global_id(kwargs["project_id"], "ProjectNode")
            event_qs = event_qs.filter(project_id=project_id)
            event_group_qs = event_group_qs.filter(project_id=project_id)

        if kwargs.get("upcoming", False):
            event_qs = event_qs.upcoming()
            event_group_qs = event_group_qs.upcoming()

        if kwargs.get("admin_only", False):
            event_qs = event_qs.user_can_administer(info.context.user)

        return sorted(
            (
                *EventNode.get_queryset(event_qs, info),
                *EventGroupNode.get_queryset(event_group_qs, info),
            ),
            key=lambda e: e.created_at,
            reverse=True,
        )

    @staticmethod
    def resolve_verify_ticket(_parent, _info, **kwargs):
        enrolment_reference_id = kwargs.get("reference_id", None)
        enrolment, ticket_validity = check_ticket_validity(enrolment_reference_id)
        return _build_ticket_verification_node(enrolment, ticket_validity)


class Mutation:
    add_event = AddEventMutation.Field()
    copy_event = CopyEventMutation.Field()
    update_event = UpdateEventMutation.Field()
    delete_event = DeleteEventMutation.Field()
    publish_event = PublishEventMutation.Field()

    add_occurrence = AddOccurrenceMutation.Field()
    update_occurrence = UpdateOccurrenceMutation.Field()
    delete_occurrence = DeleteOccurrenceMutation.Field()
    enrol_occurrence = EnrolOccurrenceMutation.Field()
    unenrol_occurrence = UnenrolOccurrenceMutation.Field()
    set_enrolment_attendance = SetEnrolmentAttendanceMutation.Field()

    add_event_group = AddEventGroupMutation.Field()
    copy_event_group = CopyEventGroupMutation.Field()
    update_event_group = UpdateEventGroupMutation.Field()
    delete_event_group = DeleteEventGroupMutation.Field()
    publish_event_group = PublishEventGroupMutation.Field()

    assign_ticket_system_password = AssignTicketSystemPasswordMutation.Field()
    import_ticket_system_passwords = ImportTicketSystemPasswordsMutation.Field()

    update_ticket_attended = UpdateTicketAttendedMutation.Field()
