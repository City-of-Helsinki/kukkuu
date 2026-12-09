import threading
from copy import deepcopy
from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail
from django.core.management import call_command
from django.db import Error, connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from django.utils.timezone import now
from freezegun import freeze_time
from graphql_relay import to_global_id

from children.factories import ChildWithGuardianFactory, ChildWithTwoGuardiansFactory
from common.tests.utils import (
    assert_mails_match_snapshot,
    create_notification_template_in_language,
)
from common.utils import get_global_id
from events.factories import (
    EnrolmentFactory,
    EventFactory,
    EventGroupFactory,
    OccurrenceFactory,
)
from events.models import Enrolment, Event, EventGroup, Occurrence
from events.notification_service import (
    send_enrolment_creation_notification,
    send_event_group_notifications_to_guardians,
    send_event_notifications_to_guardians,
    send_event_reminder_notification,
)
from events.notifications import NotificationType
from events.tests.mutations import (
    DELETE_OCCURRENCE_MUTATION,
    ENROL_OCCURRENCE_MUTATION,
    PUBLISH_EVENT_GROUP_MUTATION,
    PUBLISH_EVENT_MUTATION,
    UNENROL_OCCURRENCE_MUTATION,
)
from events.tests.test_api import (
    ENROL_OCCURRENCE_VARIABLES,
    PUBLISH_EVENT_GROUP_VARIABLES,
    PUBLISH_EVENT_VARIABLES,
)
from events.utils import get_event_group_ui_url
from notification_importers.notification_importer import NotificationFileImporter
from projects.factories import ProjectFactory
from tags.factories import ThemePathFactory
from users.factories import GuardianFactory


def _wait_until_thread_terminates(thread_name: str, ignore_errors=False):
    # The notifications are sent in another thread
    # and the mailer outbox is not seeable here.
    try:
        event_notification_sender_thread = next(
            (thread for thread in threading.enumerate() if thread.name == thread_name),
        )
        event_notification_sender_thread.join()
    except StopIteration:
        if not ignore_errors:
            raise


@pytest.fixture(autouse=True)
def setup(settings):
    settings.KUKKUU_FEEDBACK_NOTIFICATION_DELAY = 15


@pytest.fixture
def notification_template_event_published_fi():
    return create_notification_template_in_language(
        NotificationType.EVENT_PUBLISHED,
        "fi",
        subject="Event published FI",
        body_text="""
        Event FI: {{ event.name }}
        Registration opens: {{ localtime(event.registration_opens_at) }}
        Guardian FI: {{ guardian }}
        Event URL: {{ event_url }}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.fixture
def notification_template_event_group_published_fi():
    return create_notification_template_in_language(
        NotificationType.EVENT_GROUP_PUBLISHED,
        "fi",
        subject="Event group published FI",
        body_text="""
        Event group FI: {{ event_group.name }}
        Guardian FI: {{ guardian }}
        Url: {{ event_group_url }}
        Group registration opens: {{ localtime(registration_opens_at) }}
        Events:
        {% for event in events %}
            {{ event.obj.name}} {{ event.obj.published_at }} Registration opens: {{ localtime(event.registration_opens_at) }} {{ event.event_url }}
        {% endfor %}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.fixture
def notification_template_occurrence_enrolment_fi():
    return create_notification_template_in_language(
        NotificationType.OCCURRENCE_ENROLMENT,
        "fi",
        subject="Occurrence enrolment FI",
        body_text="""
        Event FI: {{ occurrence.event.name }}
        Guardian FI: {{ guardian }}
        Occurrence: {{ occurrence.time }}
        Child: {{ child }}
        Occurrence URL: {{ occurrence_url }}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.fixture
def notification_template_occurrence_unenrolment_fi():
    return create_notification_template_in_language(
        NotificationType.OCCURRENCE_UNENROLMENT,
        "fi",
        subject="Occurrence unenrolment FI",
        body_text="""
        Event FI: {{ occurrence.event.name }}
        Guardian FI: {{ guardian }}
        Occurrence: {{ occurrence.time }}
        Child: {{ child }}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.fixture
def notification_template_occurrence_cancelled_fi():
    return create_notification_template_in_language(
        NotificationType.OCCURRENCE_CANCELLED,
        "fi",
        subject="Occurrence cancelled FI",
        body_text="""
        Event FI: {{ occurrence.event.name }}
        Guardian FI: {{ guardian }}
        Occurrence: {{ occurrence.time }}
        Child: {{ child }}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.fixture
def notification_template_occurrence_reminder_fi():
    return create_notification_template_in_language(
        NotificationType.OCCURRENCE_REMINDER,
        "fi",
        subject="Occurrence reminder FI",
        body_text="""
        Event FI: {{ occurrence.event.name }}
        Guardian FI: {{ guardian }}
        Occurrence: {{ occurrence.time }}
        Child: {{ child }}
        Enrolment: {{ enrolment.occurrence.time }}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.fixture
def notification_template_occurrence_feedback_fi():
    return create_notification_template_in_language(
        NotificationType.OCCURRENCE_FEEDBACK,
        "fi",
        subject="Feedback FI",
        body_text="""
        Event FI: {{ occurrence.event.name }}
        Guardian FI: {{ guardian }}
        Occurrence: {{ occurrence.time }}
        Child: {{ child }}
        Enrolment: {{ enrolment.occurrence.time }}
        Unsubscribe: {{unsubscribe_url}}
""",
    )


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_publish_notification(
    snapshot,
    publisher_api_client,
    notification_template_event_published_fi,
    unpublished_event,
    project,
    another_project,
    mock_user_create_subscriptions_management_auth_token,
):
    GuardianFactory(language="fi", has_accepted_communication=True)
    children = ChildWithGuardianFactory.create_batch(
        3, project=project, relationship__guardian__has_accepted_communication=True
    )
    children[1].guardians.set(
        GuardianFactory.create_batch(3, language="fi", has_accepted_communication=True)
    )
    # children in another project
    ChildWithGuardianFactory.create_batch(
        2,
        project=another_project,
        relationship__guardian__has_accepted_communication=True,
    )
    # Children whose guardians have not accepted communication
    ChildWithGuardianFactory.create_batch(
        10,
        project=project,
        relationship__guardian__has_accepted_communication=False,
    )

    event_variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    event_variables["input"]["id"] = to_global_id("EventNode", unpublished_event.id)

    publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=event_variables)

    _wait_until_thread_terminates("event-notification-sender")

    assert len(mail.outbox) == 5  # 3 children of which one has 3 guardians
    unpublished_event.refresh_from_db()
    registration_opens_at = unpublished_event.registration_opens_at
    assert registration_opens_at is not None
    expected_opening_time = str(timezone.localtime(registration_opens_at))
    assert all(
        f"Registration opens: {expected_opening_time}" in message.body
        for message in mail.outbox
    )


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_publish_is_committed_when_sender_thread_is_started(
    publisher_api_client,
    unpublished_event,
):
    """
    The sender thread has its own database connection and reads the event from
    the database, so the publication must be committed before the thread is
    started. This fails if the publish mutation is run in an outer transaction.
    The thread is not started here, so the check does not depend on timing.
    """
    seen_published_at = []

    def read_published_at_with_another_connection(event, *args, **kwargs):
        def read():
            try:
                seen_published_at.append(
                    Event.objects.get(pk=event.pk).published_at,
                )
            finally:
                connections.close_all()

        reader = threading.Thread(target=read)
        reader.start()
        reader.join()

    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = to_global_id("EventNode", unpublished_event.id)

    with mock.patch.object(
        Event,
        "_send_event_notifications_to_guardians_in_background",
        autospec=True,
        side_effect=read_published_at_with_another_connection,
    ):
        executed = publisher_api_client.execute(
            PUBLISH_EVENT_MUTATION, variables=variables
        )

    assert "errors" not in executed
    assert len(seen_published_at) == 1
    assert seen_published_at[0] is not None


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_publish_notification_not_sent_when_publication_fails(
    snapshot,
    publisher_api_client,
    notification_template_event_published_fi,
    mock_user_create_subscriptions_management_auth_token,
    unpublished_event,
    project,
):
    GuardianFactory(language="fi", has_accepted_communication=True)
    children = ChildWithGuardianFactory.create_batch(3, project=project)
    children[1].guardians.set(
        GuardianFactory.create_batch(3, language="fi", has_accepted_communication=True)
    )
    ChildWithGuardianFactory.create_batch(2, project=ProjectFactory(year=2019))

    event_variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    event_variables["input"]["id"] = to_global_id("EventNode", unpublished_event.id)

    with mock.patch(
        "events.models.Event.save",
        side_effect=Error("Some error occured"),
    ):
        publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=event_variables)

        # Even if it would try to send,
        # then the notification sender thread needs to be joined.
        _wait_until_thread_terminates(
            "eventgroup-notification-sender", ignore_errors=True
        )

        # No mails sent because publication failed
        assert len(mail.outbox) == 0


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_group_publish_notification(
    snapshot,
    notification_template_event_published_fi,
    notification_template_event_group_published_fi,
    mock_user_create_subscriptions_management_auth_token,
    project,
    another_project,
):
    ChildWithGuardianFactory(
        id=777, project=project, relationship__guardian__has_accepted_communication=True
    )
    ChildWithGuardianFactory(
        project=project,
        relationship__guardian__has_accepted_communication=False,
    )
    ChildWithGuardianFactory(
        project=another_project, relationship__guardian__has_accepted_communication=True
    )
    event = EventFactory(id=777, event_group=EventGroupFactory(id=777))
    registration_opens_at = now() + timedelta(days=1)
    expected_opening_time = str(timezone.localtime(registration_opens_at))

    event.event_group.publish(registration_opens_at=registration_opens_at)

    _wait_until_thread_terminates("eventgroup-notification-sender")

    assert len(mail.outbox) == 1
    assert f"Group registration opens: {expected_opening_time}" in mail.outbox[0].body
    assert f"Registration opens: {expected_opening_time}" in mail.outbox[0].body
    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_group_republish_notification(
    snapshot,
    notification_template_event_published_fi,
    notification_template_event_group_published_fi,
    mock_user_create_subscriptions_management_auth_token,
    project,
    another_project,
    past,
):
    ChildWithGuardianFactory(
        id=777, project=project, relationship__guardian__has_accepted_communication=True
    )
    ChildWithGuardianFactory(
        project=another_project, relationship__guardian__has_accepted_communication=True
    )
    event_group = EventGroupFactory(id=777, published_at=past)
    existing_event_registration_opens_at = past + timedelta(minutes=15)
    assert past < existing_event_registration_opens_at < now()
    EventFactory(
        id=777,
        event_group=event_group,
        ready_for_event_group_publishing=True,
        published_at=past,
        registration_opens_at=existing_event_registration_opens_at,
    )
    EventFactory(
        id=778,
        event_group=event_group,
        ready_for_event_group_publishing=True,
    )
    registration_opens_at = now() + timedelta(days=1)
    expected_opening_time = str(timezone.localtime(registration_opens_at))
    expected_existing_event_opening_time = str(
        timezone.localtime(existing_event_registration_opens_at)
    )

    event_group.publish(registration_opens_at=registration_opens_at)

    _wait_until_thread_terminates("eventgroup-notification-sender")
    assert len(mail.outbox) == 1
    assert f"Group registration opens: {expected_opening_time}" in mail.outbox[0].body
    assert (
        f"Registration opens: {expected_existing_event_opening_time}"
        in mail.outbox[0].body
    )
    assert f"Registration opens: {expected_opening_time}" in mail.outbox[0].body
    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ticket_verification_url_setting",
    [None, "http://kultus-ui.test.kuva.hel.ninja/verify-ticket-endpoint/"],
)
def test_occurrence_enrolment_notifications_on_model_level(
    ticket_verification_url_setting,
    settings,
    snapshot,
    user_api_client,
    notification_template_occurrence_unenrolment_fi,
    notification_template_occurrence_enrolment_fi,
    mock_user_create_subscriptions_management_auth_token,
    project,
):
    settings.KUKKUU_TICKET_VERIFICATION_URL = ticket_verification_url_setting
    occurrence = OccurrenceFactory(id=74, time=now())
    child = ChildWithGuardianFactory(
        pk="545c5fe5-235b-46fd-aa2a-cd5de6fdd0fc",
        relationship__guardian__user=user_api_client.user,
        project=project,
    )
    enrolment = Enrolment.objects.create(child=child, occurrence=occurrence)
    # unenrolling on model level should NOT trigger a notification
    occurrence.children.remove(child)
    assert len(mail.outbox) == 1
    if ticket_verification_url_setting:
        # qrcode should be attached
        assert len(mail.outbox[0].attachments) == 1
        # verify the name of the file
        assert (
            mail.outbox[0].attachments[0][0] == "KuKu-ticket-"
            f"{str(enrolment.occurrence.time.date())}-{enrolment.reference_id}.png"
        )
    else:
        assert len(mail.outbox[0].attachments) == 0
    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db
def test_unenrol_occurrence_notification(
    guardian_api_client,
    snapshot,
    project,
    occurrence,
    notification_template_occurrence_unenrolment_fi,
    mock_user_create_subscriptions_management_auth_token,
    settings,
):
    settings.KUKKUU_ENROLMENT_UNENROL_HOURS_BEFORE = 0
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian,
        project=project,
    )
    EnrolmentFactory(occurrence=occurrence, child=child)
    unenrolment_variables = {
        "input": {
            "occurrenceId": get_global_id(occurrence),
            "childId": get_global_id(child),
        },
    }

    guardian_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=unenrolment_variables
    )

    assert len(mail.outbox) == 1
    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db
@pytest.mark.parametrize("is_queryset", (True, False))
def test_occurrence_cancelled_notification(
    snapshot,
    user_api_client,
    notification_template_occurrence_cancelled_fi,
    mock_user_create_subscriptions_management_auth_token,
    project,
    is_queryset,
):
    child = ChildWithGuardianFactory(
        relationship__guardian__user=user_api_client.user,
        relationship__guardian__first_name="I Should Receive A Notification",
        project=project,
    )
    other_child = ChildWithGuardianFactory(
        relationship__guardian__first_name="I Should NOT Receive A Notification",
        project=project,
    )

    occurrence = OccurrenceFactory(
        time=now() + timedelta(hours=1), event__project=project
    )
    past_occurrence = OccurrenceFactory(
        time=now() - timedelta(hours=1), event=occurrence.event
    )
    other_event_occurrence = OccurrenceFactory(
        time=now() + timedelta(hours=1), event__project=project
    )

    Enrolment.objects.create(child=child, occurrence=occurrence)
    Enrolment.objects.create(child=child, occurrence=past_occurrence)
    Enrolment.objects.create(child=other_child, occurrence=other_event_occurrence)

    if is_queryset:
        Occurrence.objects.filter(id=occurrence.id).delete()
    else:
        occurrence.delete()

    assert len(mail.outbox) == 1
    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "ticket_verification_url_setting",
    [None, "http://kultus-ui.test.kuva.hel.ninja/verify-ticket-endpoint/"],
)
def test_occurrence_reminder_notification(
    ticket_verification_url_setting,
    settings,
    snapshot,
    notification_template_occurrence_reminder_fi,
    mock_user_create_subscriptions_management_auth_token,
    project,
):
    settings.KUKKUU_TICKET_VERIFICATION_URL = ticket_verification_url_setting
    actual_now = now()
    notifiable_enrolments = []

    # time frozen so that the Enrolments will get created_at in the past
    with freeze_time(actual_now - timedelta(days=8)):
        # occurrences 7 and 1 days away (and reminder not sent already),
        # both should create a reminder notification
        for delta in (timedelta(days=7), timedelta(days=1)):
            child = ChildWithGuardianFactory(
                relationship__guardian__first_name="I Should",
                relationship__guardian__last_name="Receive A Notification",
                project=project,
            )
            notifiable_enrolments.append(
                EnrolmentFactory(
                    child=child,
                    occurrence__time=actual_now + delta,
                    occurrence__event__project=project,
                )
            )

        # these should not create a reminder notification
        for delta in (
            timedelta(days=8),  # too far in the future
            timedelta(hours=12),  # too close
            timedelta(days=-1),  # in the past
        ):
            child = ChildWithGuardianFactory(
                relationship__guardian__first_name="I Should NOT",
                relationship__guardian__last_name="Receive A Notification",
                project=project,
            )
            EnrolmentFactory(
                child=child,
                occurrence__time=actual_now + delta,
                occurrence__event__project=project,
            )

    # otherwise a fine reminder creator but the Enrolment hasn't been created enough in
    # the past
    child = ChildWithGuardianFactory(
        relationship__guardian__first_name="I Should NOT",
        relationship__guardian__last_name="Receive A Notification",
        project=project,
    )
    EnrolmentFactory(
        child=child,
        occurrence__time=actual_now + timedelta(days=7),
        occurrence__event__project=project,
    )

    call_command("send_reminder_notifications")

    assert len(mail.outbox) == 2
    # Test the mail QR-code-ticket attachment
    if ticket_verification_url_setting:
        for index, enrolment in enumerate(notifiable_enrolments):
            # qrcode should be attached
            assert len(mail.outbox[index].attachments) == 1
            # verify the name of the file
            assert (
                mail.outbox[index].attachments[0][0] == "KuKu-ticket-"
                f"{str(enrolment.occurrence.time.date())}-{enrolment.reference_id}.png"
            )
    else:
        assert len(mail.outbox[0].attachments) == 0

    assert_mails_match_snapshot(snapshot)

    enrolments = Enrolment.objects.order_by("id")
    assert all(e.reminder_sent_at == now() for e in enrolments[0:2])
    assert all(e.reminder_sent_at is None for e in enrolments[2:6])

    # second call should not change anything
    call_command("send_reminder_notifications")

    assert len(mail.outbox) == 2
    enrolments = Enrolment.objects.order_by("id")
    assert all(e.reminder_sent_at == now() for e in enrolments[0:2])
    assert all(e.reminder_sent_at is None for e in enrolments[2:6])


@pytest.mark.django_db
@pytest.mark.parametrize("force", (False, True))
def test_feedback_notification_instance_checks(
    snapshot,
    notification_template_occurrence_feedback_fi,
    mock_user_create_subscriptions_management_auth_token,
    force,
):
    enrolment_already_in_past = EnrolmentFactory(
        occurrence__time=now() - timedelta(days=1), child=ChildWithGuardianFactory()
    )
    already_sent_enrolment = EnrolmentFactory(
        occurrence__time=now() + timedelta(days=5),
        feedback_notification_sent_at=now(),
        child=ChildWithGuardianFactory(),
    )

    enrolment_already_in_past.send_feedback_notification(force)
    already_sent_enrolment.send_feedback_notification(force)

    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db
def test_feedback_notification(
    snapshot,
    notification_template_occurrence_feedback_fi,
    mock_user_create_subscriptions_management_auth_token,
):
    seven_days_in_minutes = 60 * 24 * 7

    suitable_start_time_deltas_and_durations = [
        (60, 15),  # occurrence started 60min ago, duration 15min
        (30, 15),  # ended 15min ago, should be the last suitable (delay is 15min)
        (135, None),  # should be the last suitable for the default duration 120min
        (seven_days_in_minutes, 15),  # the last minute that is not too old
    ]
    suitable_enrolments = [
        EnrolmentFactory(
            child=ChildWithGuardianFactory(
                relationship__guardian__first_name=f"{d[0], d[1]}",
                relationship__guardian__last_name="I Should Receive A Notification",
            ),
            occurrence__time=now() - timedelta(minutes=d[0]),
            occurrence__event__duration=d[1],
        )
        for d in suitable_start_time_deltas_and_durations
    ]

    not_suitable_start_time_deltas_and_durations = [
        (-60, 15),  # occurrence starts in 60min
        (-5, 15),
        (29, 15),  # should be the first not suitable (delay is 15min)
        (134, None),  # should be the first not suitable for the default duration 120min
        (seven_days_in_minutes + 1, 15),  # the first minute that is too old
    ]
    not_suitable_enrolments = [
        EnrolmentFactory(
            child=ChildWithGuardianFactory(
                relationship__guardian__first_name=f"{d[0], d[1]}",
                relationship__guardian__last_name="I Should NOT Receive A Notification",
            ),
            occurrence__time=now() - timedelta(minutes=d[0]),
            occurrence__event__duration=d[1],
        )
        for d in not_suitable_start_time_deltas_and_durations
    ]

    call_command("send_feedback_notifications")

    assert_mails_match_snapshot(snapshot)

    for enrolment in suitable_enrolments:
        enrolment.refresh_from_db()
        assert enrolment.feedback_notification_sent_at == now()

    for enrolment in not_suitable_enrolments:
        enrolment.refresh_from_db()
        assert enrolment.feedback_notification_sent_at is None


@pytest.mark.django_db
@pytest.mark.parametrize("force", (False, True))
def test_reminder_notification_instance_checks(
    snapshot,
    notification_template_occurrence_reminder_fi,
    mock_user_create_subscriptions_management_auth_token,
    force,
):
    too_old_enrolment = EnrolmentFactory(
        occurrence__time=now() - timedelta(days=8), child=ChildWithGuardianFactory()
    )
    already_sent_enrolment = EnrolmentFactory(
        occurrence__time=now() - timedelta(days=1),
        feedback_notification_sent_at=now(),
        child=ChildWithGuardianFactory(),
    )

    too_old_enrolment.send_reminder_notification(force)
    already_sent_enrolment.send_reminder_notification(force)

    assert_mails_match_snapshot(snapshot)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "language,expected_unsubscribe",
    [
        ("fi", "Peruuta viestien tilaus"),
        ("sv", "Avsluta prenumerationen"),
        ("en", "Unsubscribe"),
    ],
)
def test_send_event_published_notification_includes_email_footer(
    mock_user_create_subscriptions_management_auth_token,
    language,
    expected_unsubscribe,
):
    NotificationFileImporter().create_missing_notifications()

    project = ProjectFactory()
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language=language,
        relationship__guardian__has_accepted_communication=True,
    )
    event = EventFactory(project=project, published_at=now())

    send_event_notifications_to_guardians(
        event, NotificationType.EVENT_PUBLISHED, [child]
    )

    assert len(mail.outbox) == 1
    sent_mail = mail.outbox[0]
    assert "kulttuurilapset.hel.fi" in sent_mail.body
    assert "kulttuurilapset@hel.fi" in sent_mail.body
    assert expected_unsubscribe in sent_mail.body


@pytest.mark.django_db
@pytest.mark.parametrize(
    "language,expected_unsubscribe",
    [
        ("fi", "Peruuta viestien tilaus"),
        ("sv", "Avsluta prenumerationen"),
        ("en", "Unsubscribe"),
    ],
)
def test_send_event_group_published_notification_includes_email_footer(
    mock_user_create_subscriptions_management_auth_token,
    language,
    expected_unsubscribe,
):
    NotificationFileImporter().create_missing_notifications()

    project = ProjectFactory()
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language=language,
        relationship__guardian__has_accepted_communication=True,
    )
    event_group = EventGroupFactory(project=project, published_at=now())

    send_event_group_notifications_to_guardians(
        event_group, NotificationType.EVENT_GROUP_PUBLISHED, [child]
    )

    assert len(mail.outbox) == 1
    sent_mail = mail.outbox[0]
    assert "kulttuurilapset.hel.fi" in sent_mail.body
    assert "kulttuurilapset@hel.fi" in sent_mail.body
    assert expected_unsubscribe in sent_mail.body
    expected_url = get_event_group_ui_url(event_group, child, language)
    assert any(expected_url in content for content, _ in sent_mail.alternatives)


@pytest.mark.django_db
@pytest.mark.parametrize("active_language", ["fi", "en"])
@pytest.mark.parametrize("guardian_language", ["fi", "sv", "en"])
def test_event_notification_event_texts_are_in_guardians_language(
    mock_user_create_subscriptions_management_auth_token,
    project,
    active_language,
    guardian_language,
):
    create_notification_template_in_language(
        NotificationType.EVENT_PUBLISHED,
        guardian_language,
        subject="Event published",
        body_text="{{ event.name }} | {{ event.short_description }}",
    )
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language=guardian_language,
        relationship__guardian__has_accepted_communication=True,
    )
    event = EventFactory(project=project, name="Name fi", short_description="Short fi")
    event.create_translation("sv", name="Name sv", short_description="Short sv")
    event.create_translation("en", name="Name en", short_description="Short en")

    with translation.override(active_language):
        # the event is loaded in the active language, like it is in a request
        event = Event.objects.get(pk=event.pk)
        send_event_notifications_to_guardians(
            event, NotificationType.EVENT_PUBLISHED, [child]
        )

    assert len(mail.outbox) == 1
    assert (
        mail.outbox[0].body == f"Name {guardian_language} | Short {guardian_language}"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("active_language", ["fi", "en"])
@pytest.mark.parametrize("guardian_language", ["fi", "sv", "en"])
def test_event_group_notification_texts_are_in_guardians_language(
    mock_user_create_subscriptions_management_auth_token,
    project,
    active_language,
    guardian_language,
):
    create_notification_template_in_language(
        NotificationType.EVENT_GROUP_PUBLISHED,
        guardian_language,
        subject="Event group published",
        body_text="{{ event_group.name }} | {{ events[0].obj.name }}",
    )
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language=guardian_language,
        relationship__guardian__has_accepted_communication=True,
    )
    event_group = EventGroupFactory(project=project, name="Group fi")
    event = EventFactory(project=project, event_group=event_group, name="Name fi")
    for language in ["sv", "en"]:
        event_group.create_translation(language, name=f"Group {language}")
        event.create_translation(language, name=f"Name {language}")

    with translation.override(active_language):
        event_group = EventGroup.objects.get(pk=event_group.pk)
        send_event_group_notifications_to_guardians(
            event_group, NotificationType.EVENT_GROUP_PUBLISHED, [child]
        )

    assert len(mail.outbox) == 1
    assert (
        mail.outbox[0].body == f"Group {guardian_language} | Name {guardian_language}"
    )


@pytest.mark.django_db
def test_event_group_notification_model_kwargs_are_in_guardians_language(
    mock_user_create_subscriptions_management_auth_token,
    project,
):
    child = _create_child_with_swedish_and_english_guardians(
        project, NotificationType.EVENT_GROUP_PUBLISHED, "{{ project.name }}"
    )
    _create_translations(project, "Project")
    event_group = EventGroupFactory(project=project, name="Group fi")

    with translation.override("fi"):
        project_fi = type(project).objects.get(pk=project.pk)
        send_event_group_notifications_to_guardians(
            event_group,
            NotificationType.EVENT_GROUP_PUBLISHED,
            [child],
            project=project_fi,
        )

    assert {message.to[0]: message.body for message in mail.outbox} == {
        "sv@example.com": "Project sv",
        "en@example.com": "Project en",
    }


def _create_translations(instance, name_prefix):
    for language in ("sv", "en"):
        instance.create_translation(language, name=f"{name_prefix} {language}")


def _create_swedish_child(project):
    return ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language="sv",
        relationship__guardian__has_accepted_communication=True,
    )


def _create_swedish_child_for_api_user(api_client, project):
    guardian = api_client.user.guardian
    guardian.language = "sv"
    guardian.has_accepted_communication = True
    guardian.save()
    return ChildWithGuardianFactory(project=project, relationship__guardian=guardian)


def _create_translated_project_and_event(project):
    _create_translations(project, "Project")
    event = EventFactory(project=project, name="Event fi", published_at=now())
    _create_translations(event, "Event")
    return event


def _create_swedish_and_english_guardians(project, notification_type, body_text):
    """Create a template and a child with a guardian for both languages."""
    for language in ("sv", "en"):
        create_notification_template_in_language(
            notification_type, language, subject="Subject", body_text=body_text
        )
        ChildWithGuardianFactory(
            project=project,
            relationship__guardian__language=language,
            relationship__guardian__email=f"{language}@example.com",
            relationship__guardian__has_accepted_communication=True,
        )


def _create_child_with_swedish_and_english_guardians(
    project, notification_type, body_text
):
    """Create a template for both languages and a child with a guardian for each."""
    for language in ("sv", "en"):
        create_notification_template_in_language(
            notification_type, language, subject="Subject", body_text=body_text
        )
    return ChildWithTwoGuardiansFactory(
        project=project,
        relationship__guardian__language="sv",
        relationship__guardian__email="sv@example.com",
        relationship__guardian__has_accepted_communication=True,
        relationship2__guardian__language="en",
        relationship2__guardian__email="en@example.com",
        relationship2__guardian__has_accepted_communication=True,
    )


@pytest.mark.django_db
def test_enrolment_notification_relations_are_in_guardians_language(
    guardian_api_client,
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    create_notification_template_in_language(
        NotificationType.OCCURRENCE_ENROLMENT,
        "sv",
        subject="Enrolled",
        body_text=(
            "{{ event.event_group.name }} | {{ event.project.name }} "
            "| {{ child.project.name }}"
        ),
    )
    _create_translations(project, "Project")
    event_group = EventGroupFactory(
        project=project, name="Group fi", published_at=now()
    )
    _create_translations(event_group, "Group")
    event = EventFactory(
        project=project,
        event_group=event_group,
        published_at=now(),
        capacity_per_occurrence=10,
    )
    occurrence = OccurrenceFactory(event=event, time=now() + timedelta(days=14))
    child = _create_swedish_child_for_api_user(guardian_api_client, project)
    variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    variables["input"]["occurrenceId"] = get_global_id(occurrence)
    variables["input"]["childId"] = get_global_id(child)

    guardian_api_client.execute(ENROL_OCCURRENCE_MUTATION, variables=variables)

    assert len(mail.outbox) == 1
    assert mail.outbox[0].body == "Group sv | Project sv | Project sv"


@pytest.mark.django_db
def test_occurrence_cancelled_notification_relations_are_in_guardians_language(
    project_user_api_client,
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    create_notification_template_in_language(
        NotificationType.OCCURRENCE_CANCELLED,
        "sv",
        subject="Cancelled",
        body_text="{{ event.project.name }} | {{ occurrence.event.name }}",
    )
    event = _create_translated_project_and_event(project)
    occurrence = OccurrenceFactory(event=event, time=now() + timedelta(days=14))
    child = _create_swedish_child(project)
    EnrolmentFactory(occurrence=occurrence, child=child)
    variables = {"input": {"id": get_global_id(occurrence)}}

    project_user_api_client.execute(DELETE_OCCURRENCE_MUTATION, variables=variables)

    assert len(mail.outbox) == 1
    assert mail.outbox[0].body == "Project sv | Event sv"


@pytest.mark.django_db
def test_occurrence_reminder_notification_relations_are_in_guardians_language(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    create_notification_template_in_language(
        NotificationType.OCCURRENCE_REMINDER,
        "sv",
        subject="Reminder",
        body_text="{{ enrolment.occurrence.event.name }} | {{ child.project.name }}",
    )
    event = _create_translated_project_and_event(project)
    actual_now = now()
    # time frozen so that the Enrolment will get created_at in the past
    with freeze_time(actual_now - timedelta(days=8)):
        child = _create_swedish_child(project)
        EnrolmentFactory(
            child=child,
            occurrence__event=event,
            occurrence__time=actual_now + timedelta(days=3),
        )

    call_command("send_reminder_notifications")

    assert len(mail.outbox) == 1
    assert mail.outbox[0].body == "Event sv | Project sv"


@pytest.mark.django_db
def test_unenrolment_notification_relations_are_in_guardians_language(
    guardian_api_client,
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    create_notification_template_in_language(
        NotificationType.OCCURRENCE_UNENROLMENT,
        "sv",
        subject="Unenrolled",
        body_text="{{ occurrence.event.name }} | {{ child.project.name }}",
    )
    event = _create_translated_project_and_event(project)
    occurrence = OccurrenceFactory(event=event, time=now() + timedelta(days=14))
    child = _create_swedish_child_for_api_user(guardian_api_client, project)
    EnrolmentFactory(occurrence=occurrence, child=child)
    variables = {
        "input": {
            "occurrenceId": get_global_id(occurrence),
            "childId": get_global_id(child),
        }
    }

    guardian_api_client.execute(UNENROL_OCCURRENCE_MUTATION, variables=variables)

    assert len(mail.outbox) == 1
    assert mail.outbox[0].body == "Event sv | Project sv"


@pytest.mark.django_db
def test_occurrence_feedback_notification_relations_are_in_guardians_language(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    create_notification_template_in_language(
        NotificationType.OCCURRENCE_FEEDBACK,
        "sv",
        subject="Feedback",
        body_text="{{ enrolment.occurrence.event.name }} | {{ child.project.name }}",
    )
    event = _create_translated_project_and_event(project)
    enrolment = EnrolmentFactory(
        child=_create_swedish_child(project), occurrence__event=event
    )

    enrolment.send_feedback_notification(force=True)

    assert len(mail.outbox) == 1
    assert mail.outbox[0].body == "Event sv | Project sv"


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_publish_notification_relations_are_in_guardians_language(
    publisher_api_client,
    project,
    unpublished_event,
    mock_user_create_subscriptions_management_auth_token,
):
    _create_swedish_and_english_guardians(
        project,
        NotificationType.EVENT_PUBLISHED,
        body_text=(
            "{{ event.event_group.name }} | {{ event.project.name }} "
            "| {{ child.project.name }} "
            "| {{ event.theme_paths.all()|map(attribute='name')|join(',') }}"
        ),
    )
    _create_translations(project, "Project")
    event_group = EventGroupFactory(project=project, name="Group fi")
    _create_translations(event_group, "Group")
    unpublished_event.event_group = event_group
    unpublished_event.save()
    unpublished_event.theme_paths.set(
        [
            ThemePathFactory(
                translations={
                    language: {"name": f"Theme {language}"}
                    for language in ("fi", "sv", "en")
                }
            )
        ]
    )
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = to_global_id("EventNode", unpublished_event.id)

    publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=variables)

    # The thread may already be finished. The mailbox assertion detects missing mails.
    _wait_until_thread_terminates("event-notification-sender", ignore_errors=True)

    assert {message.to[0]: message.body for message in mail.outbox} == {
        f"{language}@example.com": (
            f"Group {language} | Project {language} | Project {language} "
            f"| Theme {language}"
        )
        for language in ("sv", "en")
    }


@pytest.mark.django_db(transaction=True)  # transaction=True for threading
def test_event_group_publish_notification_relations_are_in_guardians_language(
    publisher_api_client,
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    _create_swedish_and_english_guardians(
        project,
        NotificationType.EVENT_GROUP_PUBLISHED,
        body_text=(
            "{{ event_group.name }} | {{ event_group.project.name }} "
            "| {{ child.project.name }}"
        ),
    )
    _create_translations(project, "Project")
    event_group = EventGroupFactory(project=project, name="Group fi")
    _create_translations(event_group, "Group")
    EventFactory(project=project, event_group=event_group)
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event_group)

    publisher_api_client.execute(PUBLISH_EVENT_GROUP_MUTATION, variables=variables)

    # The thread may already be finished. The mailbox assertion detects missing mails.
    _wait_until_thread_terminates("eventgroup-notification-sender", ignore_errors=True)

    assert {message.to[0]: message.body for message in mail.outbox} == {
        f"{language}@example.com": (
            f"Group {language} | Project {language} | Project {language}"
        )
        for language in ("sv", "en")
    }


@pytest.mark.django_db
def test_occurrence_cancelled_notification_venue_is_in_guardians_language(
    project_user_api_client,
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    child = _create_child_with_swedish_and_english_guardians(
        project,
        NotificationType.OCCURRENCE_CANCELLED,
        "{{ occurrence.venue.name }} | {{ occurrence.event.name }}",
    )
    event = _create_translated_project_and_event(project)
    occurrence = OccurrenceFactory(event=event, time=now() + timedelta(days=14))
    _create_translations(occurrence.venue, "Venue")
    EnrolmentFactory(occurrence=occurrence, child=child)
    variables = {"input": {"id": get_global_id(occurrence)}}

    project_user_api_client.execute(DELETE_OCCURRENCE_MUTATION, variables=variables)

    assert {message.to[0]: message.body for message in mail.outbox} == {
        "sv@example.com": "Venue sv | Event sv",
        "en@example.com": "Venue en | Event en",
    }


@pytest.mark.django_db
def test_event_notification_does_not_refetch_child_per_guardian(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    for language in ("sv", "en"):
        create_notification_template_in_language(
            NotificationType.EVENT_PUBLISHED,
            language,
            subject="Subject",
            body_text="{{ event.name }} | {{ child.project.name }}",
        )
    event = _create_translated_project_and_event(project)
    children = [
        ChildWithGuardianFactory(
            project=project,
            relationship__guardian__language=language,
            relationship__guardian__has_accepted_communication=True,
        )
        for language in ("sv", "sv", "en", "en")
    ]

    with CaptureQueriesContext(connection) as queries:
        send_event_notifications_to_guardians(
            event, NotificationType.EVENT_PUBLISHED, children
        )

    assert len(mail.outbox) == 4
    child_selects = [q["sql"] for q in queries if 'FROM "children_child"' in q["sql"]]
    event_selects = [q["sql"] for q in queries if 'FROM "events_event"' in q["sql"]]
    guardian_selects = [
        q["sql"] for q in queries if 'FROM "users_guardian"' in q["sql"]
    ]
    # One bulk Child query and one Event query per recipient language (sv, en),
    # plus a single prefetched Guardian query across all children.
    assert len(child_selects) == 2
    assert len(event_selects) == 2
    assert len(guardian_selects) == 1


@pytest.mark.django_db
def test_event_group_notification_does_not_refetch_per_guardian(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    for language in ("sv", "en"):
        create_notification_template_in_language(
            NotificationType.EVENT_GROUP_PUBLISHED,
            language,
            subject="Subject",
            body_text="{{ event_group.name }} | {{ events[0].obj.name }}",
        )
    event_group = EventGroupFactory(project=project, name="Group fi")
    event = EventFactory(project=project, event_group=event_group, name="Event fi")
    _create_translations(event_group, "Group")
    _create_translations(event, "Event")
    children = [
        ChildWithGuardianFactory(
            project=project,
            relationship__guardian__language=language,
            relationship__guardian__has_accepted_communication=True,
        )
        for language in ("sv", "sv", "en", "en")
    ]

    with CaptureQueriesContext(connection) as queries:
        send_event_group_notifications_to_guardians(
            event_group, NotificationType.EVENT_GROUP_PUBLISHED, children
        )

    assert len(mail.outbox) == 4
    child_selects = [q["sql"] for q in queries if 'FROM "children_child"' in q["sql"]]
    event_selects = [q["sql"] for q in queries if 'FROM "events_event"' in q["sql"]]
    guardian_selects = [
        q["sql"] for q in queries if 'FROM "users_guardian"' in q["sql"]
    ]
    # One bulk Child query and one query for the events of the group per
    # recipient language (sv, en), plus a single prefetched Guardian query
    # across all children.
    assert len(child_selects) == 2
    assert len(event_selects) == 2
    assert len(guardian_selects) == 1


@pytest.mark.django_db
def test_notification_guardians_are_not_reused_for_another_notification_type(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    for notification_type, subject in (
        (NotificationType.OCCURRENCE_CANCELLED, "Cancelled"),
        (NotificationType.EVENT_PUBLISHED, "Published"),
    ):
        create_notification_template_in_language(
            notification_type, "fi", subject=subject, body_text="Body"
        )
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language="fi",
        relationship__guardian__has_accepted_communication=False,
    )
    event = EventFactory(project=project)

    # OCCURRENCE_CANCELLED does not need accepted communication, but
    # EVENT_PUBLISHED does, so the same child must not get the second mail.
    send_event_notifications_to_guardians(
        event, NotificationType.OCCURRENCE_CANCELLED, [child]
    )
    send_event_notifications_to_guardians(
        event, NotificationType.EVENT_PUBLISHED, [child]
    )

    assert [message.subject for message in mail.outbox] == ["Cancelled"]


@pytest.mark.django_db
def test_notification_child_relations_are_in_each_guardians_language(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    child = _create_child_with_swedish_and_english_guardians(
        project, NotificationType.EVENT_PUBLISHED, "{{ child.project.name }}"
    )
    _create_translations(project, "Project")
    event = EventFactory(project=project)

    send_event_notifications_to_guardians(
        event, NotificationType.EVENT_PUBLISHED, [child]
    )

    assert {message.to[0]: message.body for message in mail.outbox} == {
        "sv@example.com": "Project sv",
        "en@example.com": "Project en",
    }


@pytest.mark.django_db
def test_event_notification_is_sent_when_event_is_deleted_during_sending(
    project,
    mock_user_create_subscriptions_management_auth_token,
):
    create_notification_template_in_language(
        NotificationType.EVENT_PUBLISHED, "fi", subject="Subject", body_text="Body"
    )
    child = ChildWithGuardianFactory(
        project=project,
        relationship__guardian__language="fi",
        relationship__guardian__has_accepted_communication=True,
    )
    event = EventFactory(project=project)
    # Unlike Event.delete(), a queryset delete leaves the pk in the instance.
    Event.objects.filter(pk=event.pk).delete()

    send_event_notifications_to_guardians(
        event, NotificationType.EVENT_PUBLISHED, [child]
    )

    assert len(mail.outbox) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "language,expected_cancellation_deadline",
    [
        ("fi", "24 tuntia"),
        ("sv", "24 timmar"),
        ("en", "24 hours"),
    ],
)
@pytest.mark.parametrize(
    "sender_fn",
    [
        send_enrolment_creation_notification,
        send_event_reminder_notification,
    ],
)
def test_enrolment_and_reminder_templates_include_child_seats_and_description(
    project,
    mock_user_create_subscriptions_management_auth_token,
    language,
    expected_cancellation_deadline,
    sender_fn,
):
    NotificationFileImporter().create_missing_notifications()

    event = EventFactory(
        project=project,
        participants_per_invite=Event.FAMILY,
        published_at=now(),
    )
    with translation.override(language):
        event.set_current_language(language)
        event.description = f"Event description in {language}"
        event.save()

    occurrence = OccurrenceFactory(event=event, time=now() + timedelta(days=7))
    child = ChildWithGuardianFactory(
        name="Aino Kulttuurilapsi",
        project=project,
        relationship__guardian__language=language,
        relationship__guardian__has_accepted_communication=True,
    )
    enrolment = EnrolmentFactory(
        child=child,
        occurrence=occurrence,
        extra_children_count=1,
        extra_guardians_count=1,
    )

    mail.outbox.clear()
    sender_fn(enrolment)

    assert len(mail.outbox) == 1
    sent_mail = mail.outbox[0]
    assert "Aino Kulttuurilapsi" in sent_mail.body
    assert str(enrolment.total_seats) in sent_mail.body
    assert f"Event description in {language}" in sent_mail.body
    assert expected_cancellation_deadline in sent_mail.body
    assert "kulttuurilapset.hel.fi" in sent_mail.body
    assert "kulttuurilapset@hel.fi" in sent_mail.body
