from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import ProtectedError
from django.utils.timezone import now

from children.factories import ChildFactory
from kukkuu.consts import (
    DATA_VALIDATION_ERROR,
    EVENT_GROUP_ALREADY_PUBLISHED_ERROR,
    TICKET_SYSTEM_URL_MISSING_ERROR,
)
from projects.factories import ProjectFactory
from projects.models import Project
from tags.factories import AccessibilityFactory, ThemePathFactory
from tags.models import Accessibility, ThemePath
from venues.factories import SystemVenueFactory, VenueFactory
from venues.models import Venue

from ..enums import EnrolmentDeniedReason
from ..factories import (
    EnrolmentFactory,
    EventFactory,
    EventGroupFactory,
    LippupisteEventFactory,
    OccurrenceFactory,
    TicketmasterEventFactory,
    TicketSystemPasswordFactory,
    TixlyEventFactory,
)
from ..models import (
    Enrolment,
    Event,
    EventGroup,
    EventThemePath,
    Occurrence,
    OccurrenceAccessibility,
)
from ..services import validate_registration_opens_at

User = get_user_model()


@pytest.mark.django_db
def test_event_creation():
    EventFactory(project=Project.objects.get_or_create(year=2020)[0])

    assert Event.objects.count() == 1


@pytest.mark.django_db
def test_event_has_default_theme_path_from_factory():
    event = EventFactory()

    assert list(event.theme_paths.values_list("slug", flat=True)) == ["rhythm"]


@pytest.mark.django_db
def test_event_theme_paths_many_to_many():
    first, second = ThemePathFactory.create_batch(2)
    event = EventFactory(theme_paths=[first, second])
    other_event = EventFactory(theme_paths=[first])

    assert set(event.theme_paths.all()) == {first, second}
    assert set(first.events.all()) == {event, other_event}
    assert list(second.events.all()) == [event]


@pytest.mark.django_db
def test_event_without_theme_paths():
    event = EventFactory(theme_paths=[])

    assert event.theme_paths.count() == 0


@pytest.mark.django_db
def test_deleting_used_theme_path_is_protected():
    theme_path = ThemePathFactory()
    event = EventFactory(theme_paths=[theme_path])

    with pytest.raises(ProtectedError):
        theme_path.delete()

    assert list(event.theme_paths.all()) == [theme_path]


@pytest.mark.django_db
def test_deleting_unused_theme_path_is_allowed():
    unused = ThemePathFactory()

    unused.delete()

    assert not ThemePath.objects.filter(pk=unused.pk).exists()


@pytest.mark.django_db
def test_deleting_event_keeps_its_theme_paths():
    theme_path = ThemePathFactory()
    event = EventFactory(theme_paths=[theme_path])

    event.delete()

    assert ThemePath.objects.filter(pk=theme_path.pk).exists()
    assert not EventThemePath.objects.exists()


@pytest.mark.django_db
def test_event_theme_path_pair_is_unique():
    theme_path = ThemePathFactory()
    event = EventFactory(theme_paths=[theme_path])

    with pytest.raises(IntegrityError):
        EventThemePath.objects.create(event=event, theme_path=theme_path)


@pytest.mark.django_db
def test_occurrence_creation(event, venue):
    OccurrenceFactory(event=event, venue=venue)

    assert Occurrence.objects.count() == 1
    assert Event.objects.count() == 1
    assert Venue.objects.count() == 1


@pytest.mark.django_db
def test_occurrence_accessibilities_many_to_many():
    acc1, acc2 = AccessibilityFactory.create_batch(2)
    occ1 = OccurrenceFactory(accessibilities=[acc1, acc2])
    occ2 = OccurrenceFactory(accessibilities=[acc1])

    assert set(occ1.accessibilities.all()) == {acc1, acc2}
    assert set(acc1.occurrences.all()) == {occ1, occ2}
    assert list(acc2.occurrences.all()) == [occ1]


@pytest.mark.django_db
def test_occurrence_has_no_accessibilities_by_default():
    occurrence = OccurrenceFactory()

    assert occurrence.accessibilities.count() == 0


@pytest.mark.django_db
def test_deleting_used_accessibility_is_protected():
    accessibility = AccessibilityFactory()
    occurrence = OccurrenceFactory(accessibilities=[accessibility])

    with pytest.raises(ProtectedError):
        accessibility.delete()

    assert list(occurrence.accessibilities.all()) == [accessibility]


@pytest.mark.django_db
def test_deleting_occurrence_keeps_its_accessibilities():
    accessibility = AccessibilityFactory()
    occurrence = OccurrenceFactory(accessibilities=[accessibility])

    occurrence.delete()

    assert Accessibility.objects.filter(pk=accessibility.pk).exists()
    assert not OccurrenceAccessibility.objects.exists()


@pytest.mark.django_db
def test_occurrence_accessibility_pair_is_unique():
    accessibility = AccessibilityFactory()
    occurrence = OccurrenceFactory(accessibilities=[accessibility])

    with pytest.raises(IntegrityError):
        OccurrenceAccessibility.objects.create(
            occurrence=occurrence, accessibility=accessibility
        )


@pytest.mark.django_db
def test_enrolment_creation(occurrence, project):
    child = ChildFactory(project=project)
    occurrence.children.add(child)
    assert occurrence.children.count() == 1
    assert child.occurrences.count() == 1
    assert Enrolment.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("event_published", [False, True])
@pytest.mark.parametrize(
    "ticket_system",
    [Event.TICKETMASTER, Event.LIPPUPISTE, Event.TIXLY],
)
def test_occurrence_clean_ticket_system_url(event_published, ticket_system):
    occurrence = OccurrenceFactory.build(
        event__ticket_system=ticket_system,
        event__published_at=now() if event_published else None,
    )

    if event_published:
        with pytest.raises(ValidationError) as ei:
            occurrence.clean()
        assert ei.value.code == "TICKET_SYSTEM_URL_MISSING_ERROR"
    else:
        occurrence.clean()


@pytest.mark.django_db
def test_enrolment_reference_id():
    enrolments = EnrolmentFactory.create_batch(10)
    for enrolment in enrolments:
        assert len(enrolment.reference_id) == settings.KUKKUU_HASHID_MIN_LENGTH
        assert Enrolment.decode_reference_id(enrolment.reference_id) == enrolment.id


@pytest.mark.django_db
def test_enrolment_serialize():
    enrolment = EnrolmentFactory(
        extra_children_count=2,
        extra_guardians_count=1,
        attended=True,
        arrived_children_count=2,
        arrived_guardians_count=1,
        occurrence__attended_children_count_override=5,
        occurrence__attended_adults_count_override=7,
    )
    serialized = enrolment.serialize()
    assert serialized["key"] == "ENROLMENT"
    data = {
        item["key"]: item["value"] for item in serialized["children"] if "value" in item
    }
    assert data["EXTRA_CHILDREN_COUNT"] == 2
    assert data["EXTRA_GUARDIANS_COUNT"] == 1
    assert data["ARRIVED_CHILDREN_COUNT"] == 2
    assert data["ARRIVED_GUARDIANS_COUNT"] == 1
    occurrence_item = next(
        item for item in serialized["children"] if item["key"] == "OCCURRENCE"
    )
    occurrence_data = {
        item["key"]: item["value"]
        for item in occurrence_item["children"]
        if "value" in item
    }
    assert occurrence_data["ATTENDED_CHILDREN_COUNT_OVERRIDE"] == 5
    assert occurrence_data["ATTENDED_ADULTS_COUNT_OVERRIDE"] == 7


@pytest.mark.django_db
@pytest.mark.parametrize(
    "has_enrolled,can_child_enroll", [(True, False), (False, True)]
)
@pytest.mark.parametrize("use_ticket_system_passwords", [True, False])
def test_event_group_can_child_enroll_already_enrolled(
    has_enrolled,
    can_child_enroll,
    child_with_random_guardian,
    future,
    use_ticket_system_passwords,
):
    """Enrolment shouldn't be allowed since child has enrolled to a different event
    in the same event group.
    """
    event_group = EventGroupFactory(
        name="Event group with one of two events enrolled", published_at=now()
    )
    OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__ticket_system=(
            Event.TICKETMASTER if use_ticket_system_passwords else Event.INTERNAL
        ),
        event__event_group=event_group,
        event__project=event_group.project,
    )
    enrolled_occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__event_group=event_group,
        event__project=event_group.project,
    )
    if has_enrolled:
        if use_ticket_system_passwords:
            TicketSystemPasswordFactory(
                event=enrolled_occurrence.event, child=child_with_random_guardian
            )
        else:
            EnrolmentFactory(
                child=child_with_random_guardian, occurrence=enrolled_occurrence
            )
    assert event_group.can_child_enroll(child_with_random_guardian) is can_child_enroll


@pytest.mark.django_db
@pytest.mark.parametrize(
    "is_published,can_child_enroll",
    [(True, True), (False, False)],
)
def test_event_group_can_child_enroll_unpublished(
    is_published, can_child_enroll, child_with_random_guardian, future
):
    """Enrolment shouldn't be allowed since the event group is unpublished"""
    event_group = EventGroupFactory(
        name="Event group with an occurrence but might not be published yet",
        published_at=now() if is_published else None,
    )
    OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__event_group=event_group,
        event__project=event_group.project,
    )
    assert event_group.can_child_enroll(child_with_random_guardian) is can_child_enroll


@pytest.mark.django_db
def test_event_group_can_child_enroll_no_occurrence(child_with_random_guardian):
    event_group = EventGroupFactory(
        name="Event group without any occurrences", published_at=now()
    )
    assert event_group.can_child_enroll(child_with_random_guardian) is False


@pytest.mark.django_db
def test_event_group_enrolment_year_uses_earliest_published_external_event():
    """
    Ensure event group enrolment year derives from the earliest published_at among
    external events, even if an event published in a later year was created earlier.
    """
    tz = ZoneInfo("Europe/Helsinki")
    group = EventGroupFactory(published_at=datetime(2025, 1, 1, tzinfo=tz))

    # ev1: created earlier, published in 2026
    ev1 = TicketmasterEventFactory(
        event_group=group,
        project=group.project,
        published_at=datetime(2026, 6, 1, tzinfo=tz),
    )
    # ev2: created later, published in 2025
    ev2 = TicketmasterEventFactory(
        event_group=group,
        project=group.project,
        published_at=datetime(2025, 3, 1, tzinfo=tz),
    )

    # Force created_at order: ev1 created before ev2
    Event.objects.filter(id=ev1.id).update(created_at=datetime(2024, 1, 1, tzinfo=tz))
    Event.objects.filter(id=ev2.id).update(created_at=datetime(2024, 6, 1, tzinfo=tz))

    # Un-annotated fallback method
    assert group._get_enrolment_year() == 2025

    # Pre-annotated queryset
    annotated_group = EventGroup.objects.with_enrolment_check_data().get(id=group.id)
    assert annotated_group._group_year == 2025
    assert annotated_group._get_enrolment_year() == 2025


@pytest.mark.django_db
@pytest.mark.parametrize(
    "enrolment_limit,can_child_enroll",
    [(3, True), (2, False), (1, False), (0, False)],
)
@pytest.mark.parametrize("use_ticket_system_passwords", [True, False])
def test_event_group_can_child_enroll_project_limit_reached(
    enrolment_limit,
    can_child_enroll,
    child_with_random_guardian,
    future,
    use_ticket_system_passwords,
):
    """
    Enrolment shouldn't be possible when event group enrolment limit is reached.
    If the child's enrolments count in this year is lower
    than the limit set in the child's project, enrolment should be possible.
    """
    project = ProjectFactory(enrolment_limit=enrolment_limit)
    child_with_random_guardian.project = project
    child_with_random_guardian.save()

    for _ in range(2):
        enrolled_event_group = EventGroupFactory(
            name="Event group where the child has already enrolled",
            published_at=now(),
            project=project,
        )
        enrolled_occurrence = OccurrenceFactory(
            time=future,
            event__published_at=now(),
            event__ticket_system=(
                Event.TICKETMASTER if use_ticket_system_passwords else Event.INTERNAL
            ),
            event__event_group=enrolled_event_group,
            event__project=enrolled_event_group.project,
        )

        if use_ticket_system_passwords:
            TicketSystemPasswordFactory(
                event=enrolled_occurrence.event, child=child_with_random_guardian
            )
        else:
            EnrolmentFactory(
                child=child_with_random_guardian, occurrence=enrolled_occurrence
            )

    assert EventGroup.objects.count() == 2
    assert Enrolment.objects.count() == 0 if use_ticket_system_passwords else 2
    event_group = EventGroupFactory(
        name="Event group with an occurrence", published_at=now(), project=project
    )
    OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__event_group=event_group,
        event__project=event_group.project,
    )
    assert event_group.can_child_enroll(child_with_random_guardian) is can_child_enroll


@pytest.mark.django_db
@pytest.mark.parametrize(
    "is_published,can_child_enroll",
    [(True, True), (False, False)],
)
def test_event_can_child_enroll_unpublished(
    is_published, can_child_enroll, child_with_random_guardian, future
):
    """Enrolment shouldn't be allowed since the event is unpublished"""
    event_group = EventGroupFactory(
        published_at=now(),
    )
    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now() if is_published else None,
        event__event_group=event_group,
        event__project=event_group.project,
    )
    assert (
        occurrence.event.can_child_enroll(child_with_random_guardian)
        is can_child_enroll
    )


@pytest.mark.django_db
def test_event_can_child_enroll_no_occurrence(child_with_random_guardian):
    """Enrolment shouldn't be allowed since it has no occurrences"""
    event_group = EventGroupFactory(
        published_at=now(),
    )
    event = EventFactory(published_at=now(), event_group=event_group)
    assert event.can_child_enroll(child_with_random_guardian) is False


@pytest.mark.django_db
def test_event_can_child_enroll_event_group_unenrollable(child_with_random_guardian):
    """Enrolment shouldn't be allowed since the event group is rejected"""
    event_group = EventGroupFactory(
        name="Unpublished Event Group",
        published_at=None,
    )
    event = EventFactory(published_at=now(), event_group=event_group)
    assert event.can_child_enroll(child_with_random_guardian) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "enrolment_limit,can_child_enroll",
    [(3, True), (2, False), (1, False), (0, False)],
)
@pytest.mark.parametrize("use_ticket_system_passwords", [True, False])
def test_event_can_child_enroll_project_limit_reached(
    enrolment_limit,
    can_child_enroll,
    child_with_random_guardian,
    future,
    use_ticket_system_passwords,
):
    """
    Enrolment shouldn't be possible when event enrolment limit is reached.
    If the child's enrolments count in this year is lower
    than the limit set in the child's project, enrolment should be possible.
    """
    project = ProjectFactory(enrolment_limit=enrolment_limit)
    child_with_random_guardian.project = project
    child_with_random_guardian.save()

    for _ in range(2):
        enrolled_event_group = EventGroupFactory(
            name="Event group where the child has already enrolled",
            published_at=now(),
            project=project,
        )
        enrolled_occurrence = OccurrenceFactory(
            time=future,
            event__published_at=now(),
            event__ticket_system=(
                Event.TICKETMASTER if use_ticket_system_passwords else Event.INTERNAL
            ),
            event__event_group=enrolled_event_group,
            event__project=enrolled_event_group.project,
        )

        if use_ticket_system_passwords:
            TicketSystemPasswordFactory(
                event=enrolled_occurrence.event, child=child_with_random_guardian
            )
        else:
            EnrolmentFactory(
                child=child_with_random_guardian, occurrence=enrolled_occurrence
            )

    assert EventGroup.objects.count() == 2
    assert Enrolment.objects.count() == 0 if use_ticket_system_passwords else 2
    event_group = EventGroupFactory(
        name="Event group with an occurrence", published_at=now(), project=project
    )
    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__event_group=event_group,
        event__project=event_group.project,
    )
    assert (
        occurrence.event.can_child_enroll(child_with_random_guardian)
        is can_child_enroll
    )


@pytest.mark.django_db
@pytest.mark.parametrize("use_ticket_system_passwords", [True, False])
def test_event_can_child_enroll_already_enrolled(
    child_with_random_guardian, future, use_ticket_system_passwords
):
    event_group = EventGroupFactory(published_at=now())
    enrolled_occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__ticket_system=(
            Event.TICKETMASTER if use_ticket_system_passwords else Event.INTERNAL
        ),
        event__event_group=event_group,
        event__project=event_group.project,
    )
    if use_ticket_system_passwords:
        TicketSystemPasswordFactory(
            event=enrolled_occurrence.event, child=child_with_random_guardian
        )
    else:
        EnrolmentFactory(
            child=child_with_random_guardian, occurrence=enrolled_occurrence
        )
    assert (
        enrolled_occurrence.event.can_child_enroll(child_with_random_guardian) is False
    )


@pytest.mark.django_db
@pytest.mark.parametrize("registration_open", [True, False])
def test_enrolment_denied_reason_registration_opens_at(
    registration_open, child_with_random_guardian, future
):
    """Registration opening is decided by the event. Its occurrences report the
    same enrolment denied reason."""
    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__registration_opens_at=now() if registration_open else future,
        event__capacity_per_occurrence=10,
    )
    expected_reason = (
        None if registration_open else EnrolmentDeniedReason.REGISTRATION_NOT_OPEN
    )

    assert (
        occurrence.event.get_enrolment_denied_reason(child_with_random_guardian)
        == expected_reason
    )
    assert (
        occurrence.get_enrolment_denied_reason(child_with_random_guardian)
        == expected_reason
    )


@pytest.mark.django_db
def test_event_save_accepts_empty_registration_opens_at_and_published_at():
    # Should not raise an exception:
    EventFactory.create(published_at=None, registration_opens_at=None)


@pytest.mark.django_db
@pytest.mark.parametrize("registration_opens_at_delta_days", [-100, 0, 100])
def test_event_save_accepts_any_registration_opens_at_if_published_at_not_set(
    registration_opens_at_delta_days,
):
    # Should not raise an exception:
    EventFactory.create(
        published_at=None,
        registration_opens_at=now() + timedelta(days=registration_opens_at_delta_days),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("published_at_delta_days", [-100, 0, 100])
def test_event_save_accepts_any_published_at_if_registration_opens_at_not_set(
    published_at_delta_days,
):
    # Should not raise an exception:
    EventFactory.create(
        published_at=now() + timedelta(days=published_at_delta_days),
        registration_opens_at=None,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "published_at_delta_h, registration_opens_at_delta_h",
    [
        (-1, -1),
        (-1, 100),
        (0, 0),
        (0, 100),
        (100, 100),
        (100, 200),
    ],
)
def test_event_save_accepts_registration_opens_at_not_before_published_at(
    published_at_delta_h, registration_opens_at_delta_h
):
    # Should not raise an exception:
    EventFactory.create(
        published_at=now() + timedelta(seconds=published_at_delta_h),
        registration_opens_at=now() + timedelta(seconds=registration_opens_at_delta_h),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "published_at_delta_h, registration_opens_at_delta_h",
    [
        (-1, -2),
        (0, -1),
        (0, -100),
        (100, 99),
        (100, -200),
    ],
)
def test_event_save_rejects_registration_opens_at_before_published_at(
    published_at_delta_h, registration_opens_at_delta_h
):
    with pytest.raises(ValidationError) as e:
        EventFactory.create(
            published_at=now() + timedelta(hours=published_at_delta_h),
            registration_opens_at=now()
            + timedelta(hours=registration_opens_at_delta_h),
        )
    assert e.value.code == DATA_VALIDATION_ERROR
    assert (
        e.value.message
        == "Registration opening time must not be before publication time"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "events_registration_opens_at_deltas",
    [
        # no published event has registration open yet
        [timedelta(microseconds=1)],
        [timedelta(days=1), timedelta(days=2)],
    ],
)
def test_event_group_can_child_enroll_registration_opens_at_failure(
    events_registration_opens_at_deltas,
    child_with_random_guardian,
    future,
):
    """Event group is not enrollable if none of its published events has
    its registration open (null registration_opens_at means open)."""
    event_group = EventGroupFactory(published_at=now())
    for delta in events_registration_opens_at_deltas:
        OccurrenceFactory(
            time=future,
            event__published_at=now(),
            event__registration_opens_at=now() + delta,
            event__event_group=event_group,
        )

    assert (
        event_group.get_enrolment_denied_reason(child_with_random_guardian)
        == EnrolmentDeniedReason.REGISTRATION_NOT_OPEN
    )
    assert event_group.can_child_enroll(child_with_random_guardian) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "events_registration_opens_at_deltas",
    [
        # null registration_opens_at means there is no limitation
        [None],
        [None, timedelta(days=1)],
        # at least one event is open
        [timedelta(microseconds=0)],
        [timedelta(seconds=0), timedelta(days=1)],
    ],
)
def test_event_group_can_child_enroll_registration_opens_at_success(
    events_registration_opens_at_deltas,
    child_with_random_guardian,
    future,
):
    """Event group is enrollable if at least one of its published events has
    its registration open (null registration_opens_at means open)."""
    event_group = EventGroupFactory(published_at=now())
    for delta in events_registration_opens_at_deltas:
        OccurrenceFactory(
            time=future,
            event__published_at=now(),
            event__registration_opens_at=None if delta is None else now() + delta,
            event__event_group=event_group,
        )

    assert event_group.get_enrolment_denied_reason(child_with_random_guardian) is None
    assert event_group.can_child_enroll(child_with_random_guardian) is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "unpublished_registration_opens_at_delta,published_registration_opens_at_delta,"
    "expected_reason",
    [
        # unpublished event with no limit doesn't make the group open
        (None, timedelta(days=1), EnrolmentDeniedReason.REGISTRATION_NOT_OPEN),
        # unpublished event with a future opening time doesn't close the group
        (timedelta(days=1), timedelta(days=0), None),
    ],
)
def test_event_group_can_child_enroll_registration_opens_at_ignores_unpublished(
    unpublished_registration_opens_at_delta,
    published_registration_opens_at_delta,
    expected_reason,
    child_with_random_guardian,
    future,
):
    event_group = EventGroupFactory(published_at=now())
    OccurrenceFactory(
        time=future,
        event__published_at=None,
        event__registration_opens_at=(
            None
            if unpublished_registration_opens_at_delta is None
            else now() + unpublished_registration_opens_at_delta
        ),
        event__event_group=event_group,
    )
    OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__registration_opens_at=now() + published_registration_opens_at_delta,
        event__event_group=event_group,
    )

    assert (
        event_group.get_enrolment_denied_reason(child_with_random_guardian)
        == expected_reason
    )


@pytest.mark.django_db
def test_event_group_can_child_enroll_changes_when_event_registration_opens(
    child_with_random_guardian, future
):
    """
    Test that EventGroup's can_child_enroll and get_enrolment_denied_reason
    values change through the process, including when registration is not
    open, and after it has opened.
    """
    event_group = EventGroupFactory(published_at=now())
    assert event_group.can_child_enroll(child_with_random_guardian) is False
    assert (
        event_group.get_enrolment_denied_reason(child_with_random_guardian)
        == EnrolmentDeniedReason.EMPTY_EVENT_GROUP
    )

    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__registration_opens_at=future,
        event__event_group=event_group,
    )
    assert event_group.can_child_enroll(child_with_random_guardian) is False
    assert (
        event_group.get_enrolment_denied_reason(child_with_random_guardian)
        == EnrolmentDeniedReason.REGISTRATION_NOT_OPEN
    )

    occurrence.event.registration_opens_at = now()
    occurrence.event.save()
    assert event_group.can_child_enroll(child_with_random_guardian) is True
    assert event_group.get_enrolment_denied_reason(child_with_random_guardian) is None

    EnrolmentFactory(child=child_with_random_guardian, occurrence=occurrence)
    assert event_group.can_child_enroll(child_with_random_guardian) is False
    assert (
        event_group.get_enrolment_denied_reason(child_with_random_guardian)
        == EnrolmentDeniedReason.ALREADY_JOINED_EVENT_GROUP
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "registration_opens_at_delta,expected",
    [
        (None, True),
        (timedelta(days=-1), True),
        (timedelta(0), True),
        (timedelta(microseconds=1), False),
    ],
)
def test_event_is_registration_open(registration_opens_at_delta, expected):
    event = EventFactory.build(
        registration_opens_at=(
            None
            if registration_opens_at_delta is None
            else now() + registration_opens_at_delta
        )
    )

    assert event.is_registration_open() is expected


def test_validate_registration_opens_at_none_is_invalid():
    with pytest.raises(ValidationError) as e:
        validate_registration_opens_at(None)
    assert e.value.code == DATA_VALIDATION_ERROR


@pytest.mark.parametrize(
    "registration_opens_at_delta",
    [timedelta(microseconds=-1), timedelta(days=-1), timedelta(weeks=-100)],
)
def test_validate_registration_opens_at_past_is_invalid(registration_opens_at_delta):
    with pytest.raises(ValidationError) as e:
        validate_registration_opens_at(now() + registration_opens_at_delta)
    assert e.value.code == DATA_VALIDATION_ERROR


def test_validate_registration_opens_at_now_is_valid():
    # Should not raise an exception:
    validate_registration_opens_at(now())


@pytest.mark.parametrize(
    "registration_opens_at_delta",
    [timedelta(microseconds=1), timedelta(days=1), timedelta(weeks=100)],
)
def test_validate_registration_opens_at_future_is_valid(registration_opens_at_delta):
    # Should not raise an exception:
    validate_registration_opens_at(now() + registration_opens_at_delta)


def test_validate_registration_opens_at_naive_datetime_is_invalid():
    naive_future = (now() + timedelta(days=1)).replace(tzinfo=None)
    with pytest.raises(ValidationError) as e:
        validate_registration_opens_at(naive_future)
    assert e.value.code == DATA_VALIDATION_ERROR


@pytest.mark.django_db
def test_unpublished_event_publish_sets_registration_opens_at(future):
    """Test that publishing an unpublished event sets its registration_opens_at"""
    event = EventFactory(published_at=None, registration_opens_at=None)
    event.publish(registration_opens_at=future, send_notifications=False)

    event.refresh_from_db()
    assert event.published_at == now()
    assert event.registration_opens_at == future


@pytest.mark.django_db
def test_event_republish_sets_registration_opens_at(past, future):
    """Test that republishing a published event updates its registration_opens_at"""
    event = EventFactory(published_at=past, registration_opens_at=past)
    event.publish(registration_opens_at=future, send_notifications=False)

    event.refresh_from_db()
    assert event.published_at == now()
    assert event.registration_opens_at == future


@pytest.mark.django_db
def test_event_publish_invalid_registration_opens_at(past):
    event = EventFactory()

    with pytest.raises(ValidationError):
        event.publish(registration_opens_at=past, send_notifications=False)

    event.refresh_from_db()
    assert event.published_at is None
    assert event.registration_opens_at is None


@pytest.mark.django_db
def test_event_publish_uses_consistent_timestamp(monkeypatch):
    """Publishing with registration_opens_at == now succeeds even if clock advances."""
    base_time = now()
    event = EventFactory(published_at=None, registration_opens_at=None)

    call_count = 0

    def advancing_now():
        nonlocal call_count
        current = base_time + timedelta(seconds=call_count * 5)
        call_count += 1
        return current

    monkeypatch.setattr("events.models.timezone.now", advancing_now)

    event.publish(registration_opens_at=base_time, send_notifications=False)

    event.refresh_from_db()
    assert event.published_at == base_time
    assert event.registration_opens_at == base_time


@pytest.mark.django_db
def test_event_group_publish_uses_consistent_timestamp(monkeypatch):
    """Publishing an event group uses one timestamp for the group and all its events."""
    base_time = now()
    event_group = EventGroupFactory(published_at=None)
    event_1 = EventFactory(
        event_group=event_group, published_at=None, registration_opens_at=None
    )
    event_2 = EventFactory(
        event_group=event_group, published_at=None, registration_opens_at=None
    )

    call_count = 0

    def advancing_now():
        nonlocal call_count
        current = base_time + timedelta(seconds=call_count * 5)
        call_count += 1
        return current

    monkeypatch.setattr("events.models.timezone.now", advancing_now)

    event_group.publish(registration_opens_at=base_time, send_notifications=False)

    event_group.refresh_from_db()
    event_1.refresh_from_db()
    event_2.refresh_from_db()
    assert event_group.published_at == base_time
    assert event_1.published_at == base_time
    assert event_2.published_at == base_time
    assert event_1.registration_opens_at == base_time
    assert event_2.registration_opens_at == base_time


@pytest.mark.django_db
def test_event_group_initial_publish_sets_registration_opens_at_to_unpublished_events(
    past, future
):
    unpublished_event_group = EventGroupFactory(published_at=None)
    unpublished_event = EventFactory(
        event_group=unpublished_event_group,
        published_at=None,
        registration_opens_at=None,
    )
    published_event = EventFactory(
        event_group=unpublished_event_group,
        published_at=past,
        registration_opens_at=past,
    )
    other_event = EventFactory(published_at=None, registration_opens_at=past)

    unpublished_event_group.publish(
        registration_opens_at=future, send_notifications=False
    )

    for event in unpublished_event, published_event, other_event:
        event.refresh_from_db()
    assert unpublished_event_group.published_at == now()
    assert unpublished_event.published_at == now()
    assert unpublished_event.registration_opens_at == future
    # The already published event should remain unchanged:
    assert published_event.published_at == past
    assert published_event.registration_opens_at == past
    # The event not in the published event group should remain unchanged:
    assert other_event.published_at is None
    assert other_event.registration_opens_at == past


@pytest.mark.django_db
def test_event_group_initial_publish_without_unpublished_events(past, future):
    """An unpublished event group can be published even if it has no unpublished
    events. Then the registration opening time is not set to any event.
    """
    empty_event_group = EventGroupFactory(published_at=None)
    event_group_with_published_event = EventGroupFactory(published_at=None)
    published_event = EventFactory(
        event_group=event_group_with_published_event,
        published_at=past,
        registration_opens_at=past,
    )

    empty_event_group.publish(registration_opens_at=future, send_notifications=False)
    event_group_with_published_event.publish(
        registration_opens_at=future, send_notifications=False
    )

    published_event.refresh_from_db()
    assert empty_event_group.published_at == now()
    assert event_group_with_published_event.published_at == now()
    assert published_event.published_at == past
    assert published_event.registration_opens_at == past


@pytest.mark.django_db
def test_event_group_republish_sets_registration_opens_at_to_unpublished_events(
    past, future
):
    event_group = EventGroupFactory(published_at=past)
    published_event = EventFactory(
        event_group=event_group, published_at=past, registration_opens_at=past
    )
    new_event = EventFactory(
        event_group=event_group, published_at=None, registration_opens_at=None
    )

    event_group.publish(registration_opens_at=future, send_notifications=False)

    published_event.refresh_from_db()
    new_event.refresh_from_db()
    assert published_event.published_at == past
    assert published_event.registration_opens_at == past
    assert new_event.published_at == now()
    assert new_event.registration_opens_at == future


@pytest.mark.django_db
def test_event_group_republish_without_unpublished_events(past, future):
    event_group = EventGroupFactory(published_at=past)
    event = EventFactory(
        event_group=event_group, published_at=past, registration_opens_at=past
    )

    with pytest.raises(ValidationError) as e:
        event_group.publish(registration_opens_at=future, send_notifications=False)

    assert e.value.code == EVENT_GROUP_ALREADY_PUBLISHED_ERROR
    event_group.refresh_from_db()
    event.refresh_from_db()
    assert event_group.published_at == past
    assert event.registration_opens_at == past


@pytest.mark.django_db
def test_event_group_publish_failure_rolls_back_registration_opens_at(past, future):
    event_group = EventGroupFactory()
    unpublished_event = EventFactory(
        event_group=event_group, published_at=None, registration_opens_at=None
    )
    # Unpublished event with empty ticket system URL occurrence so it fails to publish:
    occurrence = OccurrenceFactory(
        event__event_group=event_group,
        event__published_at=None,
        event__registration_opens_at=None,
        event__ticket_system=Event.TICKETMASTER,
        ticket_system_url="",
    )

    with pytest.raises(ValidationError) as e:
        event_group.publish(registration_opens_at=future, send_notifications=False)

    assert e.value.code == TICKET_SYSTEM_URL_MISSING_ERROR

    event_group.refresh_from_db()
    unpublished_event.refresh_from_db()
    occurrence.refresh_from_db()
    occurrence.event.refresh_from_db()

    assert event_group.published_at is None
    assert unpublished_event.published_at is None
    assert occurrence.event.published_at is None
    assert unpublished_event.registration_opens_at is None
    assert occurrence.event.registration_opens_at is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "external_event_factory",
    [TicketmasterEventFactory, LippupisteEventFactory, TixlyEventFactory],
)
def test_external_event_factories(external_event_factory):
    assert Event.objects.count() == 0
    external_event_factory()
    assert Event.objects.count() == 1


@pytest.mark.django_db
def test_event_group_project_mismatch_raises_validation_error():
    """
    Test that an Event cannot be assigned to an EventGroup if they belong to different projects.
    Validates that both `clean()` and `save()` raise a ValidationError to prevent mismatched projects
    when creating or updating an Event.
    """
    project1 = ProjectFactory(year=3000)
    project2 = ProjectFactory(year=3001)
    event_group = EventGroupFactory(project=project1)

    event = EventFactory.build(project=project2, event_group=event_group)

    with pytest.raises(
        ValidationError,
        match="The event and the event group must belong to the same project.",
    ):
        event.save()

    with pytest.raises(
        ValidationError,
        match="The event and the event group must belong to the same project.",
    ):
        event.clean()


@pytest.mark.django_db
def test_event_group_events_project_mismatch_raises_validation_error():
    """
    Test that an EventGroup's project cannot be changed if it contains Events that would
    end up belonging to a different project than the new one assigned to the EventGroup.
    Validates that `save()` raises a ValidationError.
    """
    project1 = ProjectFactory(year=3002)
    project2 = ProjectFactory(year=3003)
    event_group = EventGroupFactory(project=project1)
    EventFactory(project=project1, event_group=event_group)

    # Change project of event_group to mismatch its events
    event_group.project = project2

    with pytest.raises(
        ValidationError,
        match="The event group and its events must belong to the same project.",
    ):
        event_group.save()

    with pytest.raises(
        ValidationError,
        match="The event group and its events must belong to the same project.",
    ):
        event_group.clean()


@pytest.mark.django_db
def test_occurrence_reserved_seats_without_extra_participants():
    """
    Verify an enrolment with omitted (NULL) extra participant counts reserves
    2 physical seats (1 child + 1 adult).
    """
    occurrence = OccurrenceFactory()
    enrolment = EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=None,
        extra_guardians_count=None,
    )
    assert enrolment.total_seats == 2
    assert occurrence.get_reserved_seats() == 2
    annotated = Occurrence.objects.with_reserved_seats().get(pk=occurrence.pk)
    assert annotated.reserved_seats == 2


@pytest.mark.django_db
def test_occurrence_reserved_seats_new():
    occurrence = OccurrenceFactory()
    enrolment = EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=0,
        extra_guardians_count=0,
    )
    assert enrolment.total_seats == 2
    assert occurrence.get_reserved_seats() == 2
    annotated = Occurrence.objects.with_reserved_seats().get(pk=occurrence.pk)
    assert annotated.reserved_seats == 2


@pytest.mark.django_db
def test_occurrence_reserved_seats_family():
    occurrence = OccurrenceFactory()
    enrolment = EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=2,
        extra_guardians_count=1,
    )
    assert enrolment.total_seats == 5
    assert occurrence.get_reserved_seats() == 5
    annotated = Occurrence.objects.with_reserved_seats().get(pk=occurrence.pk)
    assert annotated.reserved_seats == 5


@pytest.mark.django_db
def test_occurrence_with_reserved_seats_query_matches_method():
    from subscriptions.factories import FreeSpotNotificationSubscriptionFactory

    occ_empty = OccurrenceFactory()
    occ_mixed = OccurrenceFactory()

    # Standard enrolment without extra participants (2 seats: 1 child + 1 adult)
    EnrolmentFactory(
        occurrence=occ_mixed,
        extra_children_count=None,
        extra_guardians_count=None,
    )
    # Family enrolment (2 + 1 + 0 = 3 seats)
    EnrolmentFactory(
        occurrence=occ_mixed,
        extra_children_count=1,
        extra_guardians_count=0,
    )
    # Add subscriptions to ensure correlated subquery does not multiply or break
    FreeSpotNotificationSubscriptionFactory(occurrence=occ_mixed)
    FreeSpotNotificationSubscriptionFactory(occurrence=occ_mixed)

    qs = Occurrence.objects.with_reserved_seats()
    res_empty = qs.get(pk=occ_empty.pk)
    res_mixed = qs.get(pk=occ_mixed.pk)

    assert res_empty.reserved_seats == occ_empty.get_reserved_seats() == 0
    assert res_mixed.reserved_seats == occ_mixed.get_reserved_seats() == 5


@pytest.mark.django_db
def test_event_and_event_group_reserved_seats():
    event_group = EventGroupFactory()
    event_1 = EventFactory(event_group=event_group)
    event_2 = EventFactory(event_group=event_group)

    occ_1 = OccurrenceFactory(event=event_1)
    occ_2 = OccurrenceFactory(event=event_2)

    # Standard enrolment without extra participants (2 seats: 1 child + 1 adult)
    EnrolmentFactory(
        occurrence=occ_1, extra_children_count=None, extra_guardians_count=None
    )
    # Family enrolment (2 + 1 + 1 = 4 seats)
    EnrolmentFactory(occurrence=occ_2, extra_children_count=1, extra_guardians_count=1)

    assert occ_1.get_reserved_seats() == 2
    assert occ_2.get_reserved_seats() == 4
    assert event_1.get_reserved_seats() == 2
    assert event_2.get_reserved_seats() == 4
    assert event_group.get_reserved_seats() == 6


@pytest.mark.django_db
def test_enrolment_negative_extra_participants_check_constraint():
    occurrence = OccurrenceFactory()
    child = ChildFactory()

    with pytest.raises(IntegrityError):
        Enrolment.objects.create(
            occurrence=occurrence,
            child=child,
            extra_children_count=-1,
            extra_guardians_count=0,
        )

    with pytest.raises(IntegrityError):
        Enrolment.objects.create(
            occurrence=occurrence,
            child=child,
            extra_children_count=0,
            extra_guardians_count=-1,
        )


@pytest.mark.django_db
def test_occurrence_has_free_seats_threshold():
    occurrence = OccurrenceFactory(capacity_override=3)
    EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=0,
        extra_guardians_count=0,
    )  # 2 seats reserved -> remaining = 1
    assert occurrence.get_remaining_capacity() == 1
    assert occurrence.has_free_seats() is False

    occurrence.capacity_override = 4
    occurrence.save()
    assert occurrence.get_remaining_capacity() == 2
    assert occurrence.has_free_seats() is True


@pytest.mark.django_db
def test_enrolment_denied_reason_capacity_threshold(child_with_random_guardian, future):
    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__project=child_with_random_guardian.project,
        capacity_override=3,
    )
    EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=0,
        extra_guardians_count=0,
    )  # 2 seats reserved -> remaining = 1

    # Default requested_seats is 2 -> denied because remaining 1 < 2
    assert (
        occurrence.get_enrolment_denied_reason(child_with_random_guardian)
        == EnrolmentDeniedReason.OCCURRENCE_FULL
    )
    # Explicit requested_seats = 3 -> denied
    assert (
        occurrence.get_enrolment_denied_reason(
            child_with_random_guardian, requested_seats=3
        )
        == EnrolmentDeniedReason.OCCURRENCE_FULL
    )


@pytest.mark.django_db
def test_external_event_requires_ticket_system_end_time():
    event = TicketmasterEventFactory()
    assert event.ticket_system_end_time is not None
    event.clean()  # Should pass

    event.ticket_system_end_time = None
    with pytest.raises(ValidationError) as exc_info:
        event.clean()
    assert "ticket_system_end_time" in exc_info.value.message_dict


@pytest.mark.django_db
@pytest.mark.parametrize(
    "invalid_url",
    [
        "www.google.com",
        "http://example.com",
        "ftp://example.com",
        "javascript:alert(1)",
    ],
)
def test_external_event_rejects_invalid_ticket_system_url(invalid_url):
    event = TicketmasterEventFactory(ticket_system_url=invalid_url)
    with pytest.raises(ValidationError) as exc_info:
        event.clean()
    assert exc_info.value.code == "DATA_VALIDATION_ERROR"
    assert "https://" in exc_info.value.message


@pytest.mark.django_db
@pytest.mark.parametrize(
    "valid_url",
    ["https://example.com", "https://example.com/x?y=1"],
)
def test_external_event_accepts_valid_ticket_system_url(valid_url):
    event = TicketmasterEventFactory(ticket_system_url=valid_url)
    event.clean()


@pytest.mark.django_db
def test_internal_event_clean_ignores_ticket_system_url():
    event = EventFactory(ticket_system_url="www.google.com")
    event.clean()


@pytest.mark.django_db
@pytest.mark.parametrize("event_published", [False, True])
@pytest.mark.parametrize(
    "invalid_url",
    [
        "www.google.com",
        "http://example.com",
        "ftp://example.com",
        "javascript:alert(1)",
    ],
)
def test_occurrence_clean_rejects_invalid_ticket_system_url(
    event_published, invalid_url
):
    occurrence = OccurrenceFactory.build(
        event__ticket_system=Event.TICKETMASTER,
        event__published_at=now() if event_published else None,
        ticket_system_url=invalid_url,
    )
    with pytest.raises(ValidationError) as exc_info:
        occurrence.clean()
    assert exc_info.value.code == "DATA_VALIDATION_ERROR"
    assert "https://" in exc_info.value.message


@pytest.mark.django_db
@pytest.mark.parametrize(
    "valid_url",
    ["https://example.com", "https://example.com/x?y=1"],
)
def test_occurrence_clean_accepts_valid_ticket_system_url(valid_url):
    occurrence = OccurrenceFactory.build(
        event__ticket_system=Event.TICKETMASTER,
        event__published_at=now(),
        ticket_system_url=valid_url,
    )
    occurrence.clean()


@pytest.mark.django_db
def test_external_event_get_capacity_returns_zero():
    event = TicketmasterEventFactory()
    assert event.get_capacity() == 0


@pytest.mark.django_db
def test_external_event_occurrence_requires_system_venue():
    event = TicketmasterEventFactory(occurrence=False)
    regular_venue = VenueFactory(project=event.project)
    system_venue = SystemVenueFactory()

    # Regular venue raises ValidationError
    occ = Occurrence(
        event=event,
        venue=regular_venue,
        time=now(),
        ticket_system_url="https://example.com",
    )
    with pytest.raises(ValidationError) as exc_info:
        occ.clean()
    assert "venue" in exc_info.value.message_dict
    assert "External ticket system events must use the system venue" in str(
        exc_info.value
    )

    # System venue passes clean
    occ.venue = system_venue
    occ.clean()


@pytest.mark.django_db
def test_internal_event_occurrence_cannot_use_system_venue():
    event = EventFactory()
    system_venue = SystemVenueFactory()

    occ = Occurrence(event=event, venue=system_venue, time=now())
    with pytest.raises(ValidationError) as exc_info:
        occ.clean()
    assert "venue" in exc_info.value.message_dict
    assert "Internal events cannot use the system venue" in str(exc_info.value)


@pytest.mark.django_db
def test_external_event_max_one_occurrence():
    event = TicketmasterEventFactory(occurrence=False)
    system_venue = SystemVenueFactory()

    occ1 = Occurrence.objects.create(
        event=event,
        venue=system_venue,
        time=now(),
        ticket_system_url="https://example.com",
    )
    occ1.clean()  # Passes

    occ2 = Occurrence(
        event=event,
        venue=system_venue,
        time=now() + timedelta(days=1),
        ticket_system_url="https://example.com",
    )
    with pytest.raises(ValidationError, match="at most one occurrence"):
        occ2.clean()


@pytest.mark.django_db
def test_enrolled_and_attended_participant_counts():
    event_group = EventGroupFactory()
    event = EventFactory(event_group=event_group, capacity_per_occurrence=30)
    occ = OccurrenceFactory(event=event)
    occ_override = OccurrenceFactory(
        event=event,
        attended_children_count_override=5,
        attended_adults_count_override=4,
    )

    # 1) Explicit arrived counts: 2 children, 1 adult (booked: 3 children, 2 adults)
    EnrolmentFactory(
        occurrence=occ,
        extra_children_count=2,
        extra_guardians_count=1,
        attended=True,
        arrived_children_count=2,
        arrived_guardians_count=1,
    )
    # 2) Unedited attended=True row without arrived_* counts: falls back to booked
    #    (1 + 1 = 2 children, 1 + 0 = 1 adult)
    EnrolmentFactory(
        occurrence=occ,
        extra_children_count=1,
        extra_guardians_count=0,
        attended=True,
        arrived_children_count=None,
        arrived_guardians_count=None,
    )
    # 3) Absent / unhandled row: 0 arrived (booked: 1 child, 1 adult)
    EnrolmentFactory(occurrence=occ, attended=False)

    # Enrolment on overridden occurrence (booked: 1 child, 1 adult; arrived: 1, 1)
    EnrolmentFactory(
        occurrence=occ_override,
        attended=True,
        arrived_children_count=1,
        arrived_guardians_count=1,
    )

    assert occ.get_enrolled_children_count() == 6
    assert occ.get_enrolled_adults_count() == 4
    assert occ.get_attended_children_count() == 4
    assert occ.get_attended_adults_count() == 2

    assert occ_override.get_enrolled_children_count() == 1
    assert occ_override.get_enrolled_adults_count() == 1
    assert occ_override.get_attended_children_count() == 5
    assert occ_override.get_attended_adults_count() == 4

    annotated = (
        Occurrence.objects.with_enrolled_children_count()
        .with_enrolled_adults_count()
        .with_attended_children_count()
        .with_attended_adults_count()
    )
    ann_occ = annotated.get(pk=occ.pk)
    ann_occ_override = annotated.get(pk=occ_override.pk)
    assert ann_occ.enrolled_children_count == 6
    assert ann_occ.enrolled_adults_count == 4
    assert ann_occ.attended_children_count == 4
    assert ann_occ.attended_adults_count == 2
    assert ann_occ_override.attended_children_count == 5
    assert ann_occ_override.attended_adults_count == 4

    assert event.get_enrolled_children_count() == 7
    assert event.get_enrolled_adults_count() == 5
    assert event.get_attended_children_count() == 9
    assert event.get_attended_adults_count() == 6

    assert event_group.get_enrolled_children_count() == 7
    assert event_group.get_enrolled_adults_count() == 5
    assert event_group.get_attended_children_count() == 9
    assert event_group.get_attended_adults_count() == 6


@pytest.mark.django_db
def test_external_event_attended_participant_counts_return_zero():
    event = TicketmasterEventFactory()
    occ = event.occurrences.first()
    assert occ.get_attended_children_count() == 0
    assert occ.get_attended_adults_count() == 0
    assert event.get_attended_children_count() == 0
    assert event.get_attended_adults_count() == 0


@pytest.mark.django_db
def test_occurrence_save_invalidates_reserved_seats_annotation():
    occ = OccurrenceFactory(capacity_override=10)
    EnrolmentFactory(
        occurrence=occ,
        extra_children_count=0,
        extra_guardians_count=0,
    )

    annotated_occ = Occurrence.objects.with_reserved_seats().get(pk=occ.pk)
    assert annotated_occ.get_reserved_seats() == 2

    EnrolmentFactory(
        occurrence=occ,
        extra_children_count=1,
        extra_guardians_count=0,
    )
    # Pre-save annotation is still cached on the instance
    assert annotated_occ.get_reserved_seats() == 2

    annotated_occ.save()
    assert annotated_occ.get_reserved_seats() == 5
