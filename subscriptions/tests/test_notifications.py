from datetime import timedelta

import pytest
from django.core import mail
from django.utils.timezone import now

from children.factories import ChildWithGuardianFactory
from common.tests.utils import (
    assert_mails_match_snapshot,
    create_notification_template_in_language,
)
from events.factories import EnrolmentFactory, EventFactory, OccurrenceFactory
from subscriptions.factories import FreeSpotNotificationSubscriptionFactory
from subscriptions.notifications import NotificationType
from subscriptions.tests.utils import assert_child_has_subscriptions


@pytest.mark.django_db
@pytest.mark.parametrize("final_occurrence_capacity", (8, None))
def test_free_spot_notification_occurrence_capacity_changes(
    snapshot,
    notification_template_free_spot,
    mock_user_create_subscriptions_management_auth_token,
    child,
    final_occurrence_capacity,
):
    occurrence = OccurrenceFactory(
        id=777,
        time=now() + timedelta(days=14),
        event__id=777,
        event__published_at=now(),
        event__capacity_per_occurrence=8,
        capacity_override=6,
    )
    EnrolmentFactory.create_batch(3, occurrence=occurrence)
    FreeSpotNotificationSubscriptionFactory(occurrence=occurrence, child=child)
    other_subscription = FreeSpotNotificationSubscriptionFactory(child=child)

    occurrence.capacity_override = 4
    occurrence.save()

    assert len(mail.outbox) == 0

    occurrence.capacity_override = 6
    occurrence.save()

    assert len(mail.outbox) == 0

    occurrence.capacity_override = final_occurrence_capacity
    occurrence.save()

    assert len(mail.outbox) == 1
    assert_mails_match_snapshot(snapshot)
    assert_child_has_subscriptions(child, other_subscription)


@pytest.mark.django_db
def test_free_spot_notification_event_capacity_changes(
    snapshot,
    notification_template_free_spot,
    mock_user_create_subscriptions_management_auth_token,
    child,
):
    occurrence = OccurrenceFactory(
        id=777,
        time=now() + timedelta(days=14),
        event__id=777,
        event__published_at=now(),
        event__capacity_per_occurrence=6,
    )
    EnrolmentFactory.create_batch(3, occurrence=occurrence)
    FreeSpotNotificationSubscriptionFactory(occurrence=occurrence, child=child)
    other_subscription = FreeSpotNotificationSubscriptionFactory(child=child)
    event = occurrence.event

    event.capacity_per_occurrence = 4
    event.save()

    assert len(mail.outbox) == 0

    event.capacity_per_occurrence = 6
    event.save()

    assert len(mail.outbox) == 0

    event.capacity_per_occurrence = 8
    event.save()

    assert len(mail.outbox) == 1
    assert_mails_match_snapshot(snapshot)
    assert_child_has_subscriptions(child, other_subscription)


@pytest.mark.django_db
def test_free_spot_notification_someone_unenrols(
    snapshot,
    notification_template_free_spot,
    mock_user_create_subscriptions_management_auth_token,
    child,
):
    occurrence = OccurrenceFactory(
        id=777,
        time=now() + timedelta(days=14),
        event__id=777,
        event__published_at=now(),
        event__capacity_per_occurrence=2,
        capacity_override=7,
    )
    enrolments = EnrolmentFactory.create_batch(4, occurrence=occurrence)
    FreeSpotNotificationSubscriptionFactory(occurrence=occurrence, child=child)
    other_subscription = FreeSpotNotificationSubscriptionFactory(child=child)

    enrolments[0].delete()

    assert len(mail.outbox) == 0

    enrolments[1].delete()

    assert len(mail.outbox) == 1
    assert_mails_match_snapshot(snapshot)
    assert_child_has_subscriptions(child, other_subscription)


@pytest.mark.django_db
def test_free_spot_notification_relations_are_in_guardians_language(
    mock_user_create_subscriptions_management_auth_token,
    project,
):
    create_notification_template_in_language(
        NotificationType.FREE_SPOT,
        "sv",
        subject="Free spot",
        body_text="{{ subscription.occurrence.event.name }}",
    )
    event = EventFactory(
        project=project,
        name="Event fi",
        published_at=now(),
        capacity_per_occurrence=8,
    )
    event.create_translation("sv", name="Event sv")
    occurrence = OccurrenceFactory(
        event=event, time=now() + timedelta(days=14), capacity_override=6
    )
    EnrolmentFactory.create_batch(3, occurrence=occurrence)
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language="sv",
        relationship__guardian__has_accepted_communication=True,
    )
    FreeSpotNotificationSubscriptionFactory(occurrence=occurrence, child=child)

    occurrence.capacity_override = None
    occurrence.save()

    assert len(mail.outbox) == 1
    assert mail.outbox[0].body == "Event sv"
