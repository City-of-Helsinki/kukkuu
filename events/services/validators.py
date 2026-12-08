from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from events.models import Event, EventGroup
from kukkuu.consts import DATA_VALIDATION_ERROR


def validate_event_and_event_group_project_match(event):
    """
    Validate that an event belongs to the same project as its event group.

    This validation ensures that if an Event is assigned to an EventGroup,
    both share the exact same project_id. Uses the in-memory event_group
    instance if loaded to correctly honor unsaved project changes.
    """
    if event.event_group_id and event.project_id:
        try:
            # Use the instance directly to respect any unsaved in-memory changes
            event_group = event.event_group
        except EventGroup.DoesNotExist:
            return

        if event_group.project_id != event.project_id:
            raise ValidationError(
                _("The event and the event group must belong to the same project."),
                code=DATA_VALIDATION_ERROR,
            )


def validate_event_group_and_events_project_match(
    event_group, *, events=None, project=None
):
    """
    Validate that an event group belongs to the same project as all its events.

    If ``events`` is given (e.g. the admin form's selected events), those are
    checked in-memory. Otherwise the event group's events are checked with a
    database query, bypassing any prefetch cache on the related manager so the
    check can't be skewed by stale or filtered prefetches.
    """
    project_id = (
        project.pk if project is not None else getattr(event_group, "project_id", None)
    )

    if events is not None:
        has_mismatch = any(event.project_id != project_id for event in events)
    elif event_group and event_group.pk:
        has_mismatch = (
            Event.objects.filter(event_group_id=event_group.pk)
            .exclude(project_id=project_id)
            .exists()
        )
    else:
        has_mismatch = False

    if has_mismatch:
        raise ValidationError(
            _("The event group and its events must belong to the same project."),
            code=DATA_VALIDATION_ERROR,
        )


def validate_registration_opens_at(registration_opens_at, *, now=None) -> None:
    """Validate the registration opening time given when publishing events."""
    if registration_opens_at is None:
        raise ValidationError(
            _("Registration opening time must be given a value."),
            code=DATA_VALIDATION_ERROR,
        )
    if timezone.is_naive(registration_opens_at):
        raise ValidationError(
            _("Registration opening time must include a timezone offset."),
            code=DATA_VALIDATION_ERROR,
        )
    current_time = timezone.now() if now is None else now
    if registration_opens_at < current_time:
        raise ValidationError(
            _("Registration opening time must be now or in the future."),
            code=DATA_VALIDATION_ERROR,
        )


def validate_registration_opens_at_is_not_before_published_at(
    *, registration_opens_at, published_at
) -> None:
    """Validate that registration opening time is not before publication time"""
    if (
        registration_opens_at is not None
        and published_at is not None
        and registration_opens_at < published_at
    ):
        raise ValidationError(
            _("Registration opening time must not be before publication time"),
            code=DATA_VALIDATION_ERROR,
        )


_TICKET_SYSTEM_URL_VALIDATOR = URLValidator(schemes=["https"])


def validate_ticket_system_url(url: str) -> None:
    """Raise ValidationError unless `url` is an absolute https URL."""
    try:
        _TICKET_SYSTEM_URL_VALIDATOR(url)
    except ValidationError:
        # Message-style (not dict-style) on purpose: the publish mutation
        # reads `e.code` and `e.message`, which dict-style ValidationErrors
        # do not have.
        raise ValidationError(
            _("Ticket system URL must be a valid URL starting with https://."),
            code=DATA_VALIDATION_ERROR,
        )
