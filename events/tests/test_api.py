import itertools
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Dict
from unittest.mock import MagicMock

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory
from django.utils import timezone, translation
from django.utils.timezone import now
from django_ilmoitin.dummy_context import dummy_context
from django_ilmoitin.models import NotificationTemplate
from django_ilmoitin.utils import render_notification_template
from freezegun import freeze_time
from graphql_relay import to_global_id
from guardian.shortcuts import assign_perm
from parler.utils.context import switch_language

from children.cache import ChildRequestCache
from children.factories import ChildWithGuardianFactory
from children.models import Child
from common.tests.utils import assert_match_error_code, assert_permission_denied
from common.utils import get_global_id
from events.consts import NotificationType
from events.factories import (
    EnrolmentFactory,
    EventFactory,
    EventGroupFactory,
    LippupisteEventFactory,
    OccurrenceFactory,
    TicketmasterEventFactory,
    TicketSystemPasswordFactory,
    TixlyEventFactory,
)
from events.models import Enrolment, Event, EventGroup, Occurrence, TicketSystemPassword
from events.schema import EventNode, OccurrenceNode
from events.tests.mutations import (
    ADD_EVENT_GROUP_MUTATION,
    ADD_EVENT_MUTATION,
    ADD_OCCURRENCE_MUTATION,
    ADD_TICKETMASTER_EVENT_MUTATION,
    ASSIGN_TICKET_SYSTEM_PASSWORD_MUTATION,
    DELETE_EVENT_GROUP_MUTATION,
    DELETE_EVENT_MUTATION,
    DELETE_OCCURRENCE_MUTATION,
    ENROL_OCCURRENCE_MUTATION,
    IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
    PUBLISH_EVENT_GROUP_MUTATION,
    PUBLISH_EVENT_MUTATION,
    SET_ENROLMENT_ATTENDANCE_MUTATION,
    UNENROL_OCCURRENCE_MUTATION,
    UPDATE_EVENT_GROUP_MUTATION,
    UPDATE_EVENT_MUTATION,
    UPDATE_OCCURRENCE_MUTATION,
    UPDATE_TICKET_ATTENDED_MUTATION,
    UPDATE_TICKETMASTER_EVENT_MUTATION,
)
from events.tests.queries import (
    CAN_CHILD_ENROLL_EVENT_GROUP_QUERY,
    CAN_CHILD_ENROLL_EVENT_QUERY,
    CHILD_UPCOMING_EVENT_GROUP_INVITATION_MESSAGE_QUERY,
    EVENT_GROUP_INVITATION_MESSAGE_QUERY,
    EVENT_GROUP_INVITATION_MESSAGE_WITH_FORMAT_QUERY,
    EVENT_GROUP_QUERY,
    EVENT_OCCURRENCES_ACCESSIBILITIES_QUERY,
    EVENT_QUERY,
    EVENT_TICKET_SYSTEM_HAS_ANY_FREE_PASSWORDS_QUERY,
    EVENT_TICKET_SYSTEM_PASSWORD_COUNTS_QUERY,
    EVENT_TICKET_SYSTEM_PASSWORD_QUERY,
    EVENT_TICKET_SYSTEM_URL_QUERY,
    EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY,
    EVENTS_FILTER_QUERY,
    EVENTS_QUERY,
    EVENTS_THEME_PATHS_QUERY,
    GET_ENROLMENT_REFERENCE_ID_QUERY,
    OCCURRENCE_ACCESSIBILITIES_QUERY,
    OCCURRENCE_QUERY,
    OCCURRENCE_TICKET_SYSTEM_QUERY,
    OCCURRENCES_ACCESSIBILITIES_QUERY,
    OCCURRENCES_COUNTS_QUERY_TEMPLATE,
    OCCURRENCES_FILTER_QUERY,
    OCCURRENCES_QUERY,
    VERIFY_TICKET_QUERY,
)
from events.ticket_service import check_ticket_validity
from kukkuu.consts import (
    API_USAGE_ERROR,
    CHILD_ALREADY_JOINED_EVENT_ERROR,
    DATA_VALIDATION_ERROR,
    EVENT_ALREADY_PUBLISHED_ERROR,
    EVENT_GROUP_ALREADY_PUBLISHED_ERROR,
    EVENT_GROUP_NOT_READY_FOR_PUBLISHING_ERROR,
    EVENT_NOT_PUBLISHED_ERROR,
    GENERAL_ERROR,
    INELIGIBLE_OCCURRENCE_ENROLMENT,
    MISSING_DEFAULT_TRANSLATION_ERROR,
    NO_FREE_TICKET_SYSTEM_PASSWORDS_ERROR,
    OBJECT_DOES_NOT_EXIST_ERROR,
    OCCURRENCE_IS_FULL_ERROR,
    OCCURRENCE_MISMATCH_ERROR,
    PAST_ENROLMENT_ERROR,
    PAST_OCCURRENCE_ERROR,
    PERMISSION_DENIED_ERROR,
    REGISTRATION_NOT_OPEN_ERROR,
    SINGLE_EVENTS_DISALLOWED_ERROR,
    TICKET_SYSTEM_PASSWORD_ALREADY_ASSIGNED_ERROR,
    TICKET_SYSTEM_PASSWORD_NOTHING_TO_IMPORT_ERROR,
    TICKET_SYSTEM_URL_MISSING_ERROR,
)
from kukkuu.exceptions import EnrolmentReferenceIdDoesNotExist
from kukkuu.views import SentryGraphQLView
from languages.models import Language
from languages.services import LanguageService
from notification_importers.notification_importer import NotificationFileImporter
from organisations.factories import OrganisationFactory
from projects.factories import ProjectFactory
from projects.models import Project, ProjectPermission
from subscriptions.factories import FreeSpotNotificationSubscriptionFactory
from tags.factories import AccessibilityFactory, ThemePathFactory
from users.factories import GuardianFactory
from venues.factories import SystemVenueFactory, VenueFactory


@pytest.fixture(autouse=True)
def autouse_db(db):
    pass


@pytest.fixture(autouse=True)
def rhythm_theme_path(autouse_db):
    # Rows seeded by the migration are flushed by transaction=True tests, so
    # set the translations to get the same data regardless of test order.
    return ThemePathFactory(
        slug="rhythm",
        name="Rytmi",
        description="",
        translations={
            "fi": {"name": "Rytmi"},
            "sv": {"name": "Rytm"},
            "en": {"name": "Rhythm"},
        },
    )


RHYTHM_THEME_PATH_ID = to_global_id("ThemePathNode", "rhythm")

ADD_EVENT_VARIABLES = {
    "input": {
        "translations": [
            {
                "name": "Event test",
                "shortDescription": "Short desc",
                "description": "desc",
                "imageAltText": "Image alt text",
                "languageCode": "FI",
            }
        ],
        "duration": 1000,
        "participantsPerInvite": "FAMILY",
        "capacityPerOccurrence": 30,
        "projectId": "",
        "themePathIds": [RHYTHM_THEME_PATH_ID],
    }
}


UPDATE_EVENT_VARIABLES = {
    "input": {
        "id": "",
        "translations": [
            {
                "name": "Event test in suomi",
                "shortDescription": "Short desc",
                "description": "desc",
                "imageAltText": "Image alt text",
                "languageCode": "FI",
            },
            {
                "name": "Event test in swedish",
                "shortDescription": "Short desc",
                "description": "desc",
                "imageAltText": "Image alt text",
                "languageCode": "SV",
            },
        ],
        "duration": 1000,
        "participantsPerInvite": "FAMILY",
        "capacityPerOccurrence": 30,
    }
}


# Later than the frozen test time, see common.tests.conftest.setup_test_environment
REGISTRATION_OPENS_AT = "2020-12-24T12:00:00+00:00"

PUBLISH_EVENT_VARIABLES = {
    "input": {"id": "", "registrationOpensAt": REGISTRATION_OPENS_AT}
}

PUBLISH_EVENT_GROUP_VARIABLES = {
    "input": {"id": "", "registrationOpensAt": REGISTRATION_OPENS_AT}
}

ADD_OCCURRENCE_VARIABLES = {
    "input": {"eventId": "", "venueId": "", "time": "1986-12-12T16:40:48+00:00"}
}


def get_language_ids(*alpha_3_codes):
    return [
        get_global_id(Language.objects.get(alpha_3_code=code)) for code in alpha_3_codes
    ]


UPDATE_OCCURRENCE_VARIABLES = {
    "input": {
        "id": "",
        "eventId": "",
        "venueId": "",
        "time": "1986-12-12T16:40:48+00:00",
        "capacityOverride": 5,
    }
}


ENROL_OCCURRENCE_VARIABLES = {"input": {"occurrenceId": "", "childId": ""}}


UNENROL_OCCURRENCE_VARIABLES = {"input": {"occurrenceId": "", "childId": ""}}


def test_events_query_unauthenticated(api_client):
    executed = api_client.execute(EVENTS_QUERY)

    assert_permission_denied(executed)


def test_events_query_normal_user(snapshot, user_api_client, event, venue):
    OccurrenceFactory(event=event, venue=venue)
    executed = user_api_client.execute(EVENTS_QUERY)

    snapshot.assert_match(executed)


def test_events_query_project_user(
    snapshot, project_user_api_client, event, unpublished_event, venue, another_project
):
    OccurrenceFactory(event=event, venue=venue)
    OccurrenceFactory(event=unpublished_event, venue=venue)
    # unpublished event from another project, should not be returned
    OccurrenceFactory(event=EventFactory(project=another_project), venue=venue)

    executed = project_user_api_client.execute(EVENTS_QUERY)

    snapshot.assert_match(executed)


def test_event_query_unauthenticated(api_client, event):
    variables = {"id": to_global_id("EventNode", event.id)}
    executed = api_client.execute(EVENT_QUERY, variables=variables)

    assert_permission_denied(executed)


def test_event_query_normal_user(snapshot, user_api_client, event, venue):
    OccurrenceFactory(event=event, venue=venue)
    variables = {"id": to_global_id("EventNode", event.id)}
    executed = user_api_client.execute(EVENT_QUERY, variables=variables)

    snapshot.assert_match(executed)


@pytest.mark.parametrize("enrolment_in_future", [True, False])
def test_event_query_can_child_enroll(
    guardian_api_client,
    child_with_user_guardian,
    future,
    past,
    enrolment_in_future,
):
    """Enrolment shouldn't be allowed since child has enrolled to a different event
    in the same event group.
    """
    event_group = EventGroupFactory(
        name="Event group with one of two events enrolled", published_at=now()
    )
    unenrolled_occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__event_group=event_group,
    )
    enrolled_occurrence = OccurrenceFactory(
        time=future if enrolment_in_future else past,
        event__published_at=now() if enrolment_in_future else past,
        event__event_group=event_group,
    )
    EnrolmentFactory(child=child_with_user_guardian, occurrence=enrolled_occurrence)

    variables = {
        "id": to_global_id("EventNode", unenrolled_occurrence.event.id),
        "childId": get_global_id(child_with_user_guardian),
    }

    executed = guardian_api_client.execute(
        CAN_CHILD_ENROLL_EVENT_QUERY, variables=variables
    )

    assert executed["data"]["event"]["canChildEnroll"] is False
    assert executed["data"]["event"]["enrolmentDeniedReason"] == (
        "ALREADY_JOINED_EVENT_GROUP"
    )


@pytest.mark.parametrize("registration_open", [True, False])
def test_event_query_registration_opens_at(
    guardian_api_client, child_with_user_guardian, future, registration_open
):
    """A published event is visible before its registration opens, but children
    can enrol only after that.
    """
    registration_opens_at = now() if registration_open else future
    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__registration_opens_at=registration_opens_at,
    )

    executed = guardian_api_client.execute(
        CAN_CHILD_ENROLL_EVENT_QUERY,
        variables={
            "id": get_global_id(occurrence.event),
            "childId": get_global_id(child_with_user_guardian),
        },
    )

    assert executed["data"]["event"]["registrationOpensAt"] == (
        registration_opens_at.isoformat()
    )
    assert executed["data"]["event"]["canChildEnroll"] is registration_open
    assert executed["data"]["event"]["enrolmentDeniedReason"] == (
        None if registration_open else "REGISTRATION_NOT_OPEN"
    )


@pytest.mark.parametrize("registration_open", [True, False])
def test_event_group_query_can_child_enroll_registration_opens_at(
    guardian_api_client, child_with_user_guardian, future, registration_open
):
    """An event group can be enrolled to only when registration is open for at
    least one of its published events.
    """
    event_group = EventGroupFactory(published_at=now())
    OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__registration_opens_at=now() if registration_open else future,
        event__event_group=event_group,
    )

    executed = guardian_api_client.execute(
        CAN_CHILD_ENROLL_EVENT_GROUP_QUERY,
        variables={
            "id": get_global_id(event_group),
            "childId": get_global_id(child_with_user_guardian),
        },
    )

    assert executed["data"]["eventGroup"]["canChildEnroll"] is registration_open
    assert executed["data"]["eventGroup"]["enrolmentDeniedReason"] == (
        None if registration_open else "REGISTRATION_NOT_OPEN"
    )


def test_add_event_cannot_set_registration_opens_at(
    project_user_api_client, project, future
):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["registrationOpensAt"] = future.isoformat()

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert "registrationOpensAt" in executed["errors"][0]["message"]
    assert not Event.objects.filter(registration_opens_at__isnull=False).exists()


def test_update_event_cannot_set_registration_opens_at(
    project_user_api_client, unpublished_event, future
):
    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event)
    variables["input"]["registrationOpensAt"] = future.isoformat()

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert "registrationOpensAt" in executed["errors"][0]["message"]
    assert not Event.objects.filter(registration_opens_at__isnull=False).exists()


def test_occurrences_query_unauthenticated(api_client):
    executed = api_client.execute(OCCURRENCES_QUERY)

    assert_permission_denied(executed)


def test_occurrences_query_normal_user(
    snapshot, user_api_client, occurrence, unpublished_occurrence
):
    executed = user_api_client.execute(OCCURRENCES_QUERY)

    snapshot.assert_match(executed)


def test_occurrences_query_project_user(
    snapshot, project_user_api_client, occurrence, unpublished_occurrence
):
    executed = project_user_api_client.execute(OCCURRENCES_QUERY)

    snapshot.assert_match(executed)


NON_PUBLIC_COUNTS = [
    "attendedEnrolmentCount",
    "freeSpotNotificationSubscriptionCount",
]


@pytest.mark.parametrize("count_field", NON_PUBLIC_COUNTS)
def test_occurrences_query_counts_normal_user(user_api_client, occurrence, count_field):
    FreeSpotNotificationSubscriptionFactory(occurrence=occurrence)
    EnrolmentFactory(occurrence=occurrence)
    EnrolmentFactory(occurrence=occurrence, attended=True)

    executed = user_api_client.execute(
        OCCURRENCES_COUNTS_QUERY_TEMPLATE % {"occurrence_fields": count_field}
    )

    assert_permission_denied(executed)


def test_occurrences_query_counts_project_user(project_user_api_client, occurrence):
    FreeSpotNotificationSubscriptionFactory(occurrence=occurrence)
    EnrolmentFactory(occurrence=occurrence)
    EnrolmentFactory(occurrence=occurrence, attended=True)

    executed = project_user_api_client.execute(
        OCCURRENCES_COUNTS_QUERY_TEMPLATE
        % {"occurrence_fields": "\n".join(NON_PUBLIC_COUNTS)}
    )

    data = executed["data"]["occurrences"]["edges"][0]["node"]
    assert data["enrolmentCount"] == 2
    assert data["attendedEnrolmentCount"] == 1
    assert data["freeSpotNotificationSubscriptionCount"] == 1


def test_occurrence_query_unauthenticated(api_client, occurrence):
    variables = {"id": to_global_id("OccurrenceNode", occurrence.id)}
    executed = api_client.execute(OCCURRENCE_QUERY, variables=variables)

    assert_permission_denied(executed)


def test_occurrence_query_normal_user(snapshot, user_api_client, occurrence):
    variables = {"id": to_global_id("OccurrenceNode", occurrence.id)}
    executed = user_api_client.execute(OCCURRENCE_QUERY, variables=variables)

    snapshot.assert_match(executed)


def test_add_event_permission_denied(api_client, user_api_client):
    executed = api_client.execute(ADD_EVENT_MUTATION, variables=ADD_EVENT_VARIABLES)
    assert_permission_denied(executed)

    executed = user_api_client.execute(
        ADD_EVENT_MUTATION, variables=ADD_EVENT_VARIABLES
    )
    assert_permission_denied(executed)


@pytest.mark.django_db(reset_sequences=True)
def test_add_event_project_user(
    snapshot, project_user_api_client, project, event_group
):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = to_global_id("ProjectNode", project.id)
    variables["input"]["eventGroupId"] = to_global_id("EventGroupNode", event_group.id)
    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)
    snapshot.assert_match(executed)


def test_add_internal_ticket_system_event_capacity_required(
    project_user_api_client, project
):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = to_global_id("ProjectNode", project.id)
    variables["input"].pop("capacityPerOccurrence")

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "Capacity" in str(executed)


def test_add_event_theme_paths(project_user_api_client, project):
    story = ThemePathFactory(slug="story", name="Tarina")
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["themePathIds"] = [
        RHYTHM_THEME_PATH_ID,
        get_global_id(story),
    ]

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert "errors" not in executed, executed["errors"]
    assert set(Event.objects.get().theme_paths.values_list("slug", flat=True)) == {
        "rhythm",
        "story",
    }


@pytest.mark.parametrize("theme_path_input", [{}, {"themePathIds": None}])
def test_add_event_requires_theme_path_ids(
    project_user_api_client, project, theme_path_input
):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    del variables["input"]["themePathIds"]
    variables["input"].update(theme_path_input)

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert "themePathIds" in str(executed["errors"])
    assert not Event.objects.exists()


@pytest.mark.parametrize(
    ("theme_path_ids", "error_code"),
    [
        ([], DATA_VALIDATION_ERROR),
        (
            [to_global_id("ThemePathNode", "no_such_theme_path")],
            OBJECT_DOES_NOT_EXIST_ERROR,
        ),
    ],
)
def test_add_event_rejects_invalid_theme_paths(
    project_user_api_client, project, theme_path_ids, error_code
):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["themePathIds"] = theme_path_ids

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert_match_error_code(executed, error_code)
    assert not Event.objects.exists()


def test_add_ticketmaster_event(snapshot, project_user_api_client, project):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["ticketSystem"] = {
        "type": "TICKETMASTER",
        "url": "https://example.com",
        "endTime": "2020-02-02T02:02:02Z",
    }
    variables["input"].pop("capacityPerOccurrence")

    executed = project_user_api_client.execute(
        ADD_TICKETMASTER_EVENT_MUTATION, variables=variables
    )

    snapshot.assert_match(executed)


def test_add_occurrence_permission_denied(unauthorized_user_api_client, event, venue):
    occurrence_variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    occurrence_variables["input"]["languageIds"] = get_language_ids("fin")
    occurrence_variables["input"]["eventId"] = to_global_id("EventNode", event.id)
    occurrence_variables["input"]["venueId"] = to_global_id("VenueNode", venue.id)

    executed = unauthorized_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=occurrence_variables
    )
    assert_permission_denied(executed)


def test_add_occurrence_project_user(snapshot, project_user_api_client, event, venue):
    occurrence_variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    occurrence_variables["input"]["languageIds"] = get_language_ids("swe", "fin")
    occurrence_variables["input"]["eventId"] = to_global_id("EventNode", event.id)
    occurrence_variables["input"]["venueId"] = to_global_id("VenueNode", venue.id)
    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=occurrence_variables
    )
    snapshot.assert_match(executed)


def test_add_occurrence_different_year(project_user_api_client, event, venue):
    """All occurrences have to be within the same calendar year."""
    OccurrenceFactory(time=timezone.now(), venue=venue, event=event)
    occurrence_variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    occurrence_variables["input"]["languageIds"] = get_language_ids("fin")
    occurrence_variables["input"]["eventId"] = to_global_id("EventNode", event.id)
    occurrence_variables["input"]["venueId"] = to_global_id("VenueNode", venue.id)
    occurrence_variables["input"]["time"] = (
        timezone.now() + timedelta(days=365)
    ).isoformat()

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=occurrence_variables
    )

    assert_match_error_code(executed, OCCURRENCE_MISMATCH_ERROR)


@pytest.mark.parametrize("single_occurrence", [True, False])
def test_update_occurrence_different_year(
    project_user_api_client, occurrence, single_occurrence, snapshot
):
    """All occurrences have to be within the same calendar year."""
    if not single_occurrence:
        OccurrenceFactory(
            time=timezone.now(), venue=occurrence.venue, event=occurrence.event
        )
    occurrence_variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    occurrence_variables["input"]["id"] = to_global_id("OccurrenceNode", occurrence.id)
    occurrence_variables["input"]["eventId"] = to_global_id(
        "EventNode", occurrence.event.id
    )
    occurrence_variables["input"]["venueId"] = to_global_id(
        "VenueNode", occurrence.venue.id
    )
    occurrence_variables["input"]["time"] = (
        timezone.now() + timedelta(days=365)
    ).isoformat()

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=occurrence_variables
    )

    if single_occurrence:
        snapshot.assert_match(executed)
    else:
        assert_match_error_code(executed, OCCURRENCE_MISMATCH_ERROR)


def test_add_occurrence_ticket_system_url(project_user_api_client, venue):
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["languageIds"] = get_language_ids("fin")
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"]["ticketSystem"] = {"url": "https://example.com"}

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    assert executed.get("errors") is not None
    assert "Cannot add occurrences to an external ticket system event" in str(
        executed["errors"]
    )


def test_add_occurrence_accessibilities(project_user_api_client, event, venue):
    first = AccessibilityFactory(slug="first")
    second = AccessibilityFactory(slug="second")
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["languageIds"] = get_language_ids("fin")
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"]["accessibilityIds"] = [
        get_global_id(first),
        get_global_id(second),
    ]

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    occurrence = executed["data"]["addOccurrence"]["occurrence"]
    assert occurrence["accessibilities"] == [{"slug": "first"}, {"slug": "second"}]


def test_add_occurrence_unknown_accessibility(project_user_api_client, event, venue):
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["languageIds"] = get_language_ids("fin")
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"]["accessibilityIds"] = [
        to_global_id("AccessibilityNode", "unknown")
    ]

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


@pytest.mark.parametrize(
    "accessibility_input",
    [{}, {"accessibilityIds": None}],
    ids=["omitted", "null"],
)
def test_update_occurrence_keeps_accessibilities(
    project_user_api_client, accessibility_input
):
    a = AccessibilityFactory(slug="a")
    b = AccessibilityFactory(slug="b")
    occurrence = OccurrenceFactory(accessibilities=[a, b])
    variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    variables["input"]["id"] = get_global_id(occurrence)
    variables["input"]["eventId"] = get_global_id(occurrence.event)
    variables["input"]["venueId"] = get_global_id(occurrence.venue)
    variables["input"].update(accessibility_input)
    assert variables["input"].get("accessibilityIds", None) is None

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=variables
    )

    updated = executed["data"]["updateOccurrence"]["occurrence"]
    assert updated["accessibilities"] == [{"slug": "a"}, {"slug": "b"}]


@pytest.mark.parametrize(
    ("initial_slugs", "sent_slugs", "expected_slugs"),
    [
        pytest.param(["a", "b"], [], [], id="empty-list-removes-all"),
        pytest.param(["a", "b"], ["c"], ["c"], id="replaces-with-less"),
        pytest.param(["a"], ["a", "b"], ["a", "b"], id="replaces-with-more"),
    ],
)
def test_update_occurrence_sets_accessibilities(
    project_user_api_client, initial_slugs, sent_slugs, expected_slugs
):
    accessibilities = {
        slug: AccessibilityFactory(slug=slug) for slug in {*initial_slugs, *sent_slugs}
    }
    occurrence = OccurrenceFactory(
        accessibilities=[accessibilities[slug] for slug in initial_slugs]
    )
    variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    variables["input"]["id"] = get_global_id(occurrence)
    variables["input"]["eventId"] = get_global_id(occurrence.event)
    variables["input"]["venueId"] = get_global_id(occurrence.venue)
    variables["input"]["accessibilityIds"] = [
        to_global_id("AccessibilityNode", slug) for slug in sent_slugs
    ]

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=variables
    )

    updated = executed["data"]["updateOccurrence"]["occurrence"]
    assert [a["slug"] for a in updated["accessibilities"]] == expected_slugs


@pytest.mark.parametrize(
    "alpha_3_codes",
    [("fin",), ("swe", "fin"), ("fin", "swe", "eng")],
    ids=["one_lang", "two_langs", "three_langs"],
)
def test_add_occurrence_languages(project_user_api_client, event, venue, alpha_3_codes):
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"]["languageIds"] = get_language_ids(*alpha_3_codes)

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    occurrence = executed["data"]["addOccurrence"]["occurrence"]
    assert {language["alpha3Code"] for language in occurrence["languages"]} == set(
        alpha_3_codes
    )


@pytest.mark.parametrize(
    "language_input",
    [{}, {"languageIds": None}],
    ids=["omitted", "null"],
)
def test_add_occurrence_language_ids_is_required_by_the_schema(
    project_user_api_client, event, venue, language_input
):
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"].update(language_input)

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    assert "languageIds" in str(executed["errors"])
    assert not Occurrence.objects.exists()


def test_add_occurrence_requires_at_least_one_language(
    project_user_api_client, event, venue
):
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"]["languageIds"] = []

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "An occurrence needs at least one language." in str(executed["errors"])
    assert not Occurrence.objects.exists()


def test_add_occurrence_rejects_language_that_can_not_be_occurrence_language(
    project_user_api_client, event, venue
):
    language = LanguageService.create_from_language_code("deu").language
    language.can_be_occurrence_language = False
    language.save()
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(venue)
    variables["input"]["languageIds"] = [get_global_id(language)]

    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert 'Language "deu" can not be chosen as an occurrence language.' in str(
        executed["errors"]
    )
    assert not Occurrence.objects.exists()


@pytest.mark.parametrize(
    "language_input",
    [{}, {"languageIds": None}],
    ids=["omitted", "null"],
)
def test_update_occurrence_keeps_languages(project_user_api_client, language_input):
    swe = Language.objects.get(alpha_3_code="swe")
    eng = Language.objects.get(alpha_3_code="eng")
    occurrence = OccurrenceFactory(languages=[swe, eng])
    variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    variables["input"]["id"] = get_global_id(occurrence)
    variables["input"]["eventId"] = get_global_id(occurrence.event)
    variables["input"]["venueId"] = get_global_id(occurrence.venue)
    variables["input"].update(language_input)

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=variables
    )

    updated = executed["data"]["updateOccurrence"]["occurrence"]
    assert {language["alpha3Code"] for language in updated["languages"]} == {
        "swe",
        "eng",
    }


def test_update_occurrence_replaces_languages(project_user_api_client):
    occurrence = OccurrenceFactory(languages=[Language.objects.get(alpha_3_code="fin")])
    variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    variables["input"]["id"] = get_global_id(occurrence)
    variables["input"]["eventId"] = get_global_id(occurrence.event)
    variables["input"]["venueId"] = get_global_id(occurrence.venue)
    variables["input"]["languageIds"] = get_language_ids("swe", "eng")

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=variables
    )

    updated = executed["data"]["updateOccurrence"]["occurrence"]
    assert {language["alpha3Code"] for language in updated["languages"]} == {
        "swe",
        "eng",
    }


def test_update_occurrence_requires_at_least_one_language(project_user_api_client):
    occurrence = OccurrenceFactory()
    variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    variables["input"]["id"] = get_global_id(occurrence)
    variables["input"]["eventId"] = get_global_id(occurrence.event)
    variables["input"]["venueId"] = get_global_id(occurrence.venue)
    variables["input"]["languageIds"] = []

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "An occurrence needs at least one language." in str(executed["errors"])
    assert [language.alpha_3_code for language in occurrence.languages.all()] == ["fin"]


def test_occurrences_query_returns_accessibilities(project_user_api_client):
    first = AccessibilityFactory(slug="first", name="Ensimmäinen")
    second = AccessibilityFactory(slug="second", name="Toinen")
    OccurrenceFactory(accessibilities=[first, second])

    executed = project_user_api_client.execute(OCCURRENCES_ACCESSIBILITIES_QUERY)

    occurrence = executed["data"]["occurrences"]["edges"][0]["node"]
    assert occurrence["accessibilities"] == [
        {"slug": "first", "name": "Ensimmäinen"},
        {"slug": "second", "name": "Toinen"},
    ]


def test_occurrence_query_returns_accessibilities(project_user_api_client):
    first = AccessibilityFactory(slug="first", name="Ensimmäinen")
    second = AccessibilityFactory(slug="second", name="Toinen")
    occurrence = OccurrenceFactory(accessibilities=[first, second])

    executed = project_user_api_client.execute(
        OCCURRENCE_ACCESSIBILITIES_QUERY,
        variables={"id": get_global_id(occurrence)},
    )

    assert executed["data"]["occurrence"]["accessibilities"] == [
        {"slug": "first", "name": "Ensimmäinen"},
        {"slug": "second", "name": "Toinen"},
    ]


def test_event_occurrences_query_returns_accessibilities(project_user_api_client):
    first = AccessibilityFactory(slug="first", name="Ensimmäinen")
    second = AccessibilityFactory(slug="second", name="Toinen")
    occurrence = OccurrenceFactory(accessibilities=[first, second])

    executed = project_user_api_client.execute(
        EVENT_OCCURRENCES_ACCESSIBILITIES_QUERY,
        variables={"id": get_global_id(occurrence.event)},
    )

    node = executed["data"]["event"]["occurrences"]["edges"][0]["node"]
    assert node["accessibilities"] == [
        {"slug": "first", "name": "Ensimmäinen"},
        {"slug": "second", "name": "Toinen"},
    ]


def test_occurrence_accessibilities_resolver_does_not_query_per_accessibility(
    django_assert_num_queries,
):
    """The accessibilities and all their translations are loaded in 2 queries.

    Not 1 query for the accessibilities plus 1 per accessibility for its
    translations, which is what happens when the occurrence has no prefetch.
    """
    translations = {
        "fi": {"name": "Nimi", "description": "Kuvaus"},
        "sv": {"name": "Namn", "description": "Beskrivning"},
        "en": {"name": "Name", "description": "Description"},
    }
    occurrence = OccurrenceFactory(
        accessibilities=[
            AccessibilityFactory(slug=slug, translations=translations)
            for slug in ["a", "b", "c"]
        ]
    )
    occurrence = Occurrence.objects.get(pk=occurrence.pk)

    with django_assert_num_queries(2):
        accessibilities = OccurrenceNode.resolve_accessibilities(occurrence, None)
        for accessibility in accessibilities:
            list(accessibility.translations.all())


def test_update_occurrence_permission_denied(api_client, user_api_client):
    executed = api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=UPDATE_OCCURRENCE_VARIABLES
    )
    assert_permission_denied(executed)

    executed = user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=UPDATE_OCCURRENCE_VARIABLES
    )
    assert_permission_denied(executed)


def test_update_occurrence_project_user(snapshot, project_user_api_client, occurrence):
    occurrence_variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    occurrence_variables["input"]["id"] = to_global_id("OccurrenceNode", occurrence.id)
    occurrence_variables["input"]["eventId"] = to_global_id(
        "EventNode", occurrence.event.id
    )
    occurrence_variables["input"]["venueId"] = to_global_id(
        "VenueNode", occurrence.venue.id
    )
    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=occurrence_variables
    )
    snapshot.assert_match(executed)


@pytest.mark.parametrize("nullify_url", (False, True))
@pytest.mark.parametrize("published", (False, True))
def test_update_occurrence_ticket_system_url(
    snapshot, project_user_api_client, nullify_url, published
):
    occurrence = OccurrenceFactory(
        event__ticket_system=Event.TICKETMASTER,
        event__published_at=now() if published else None,
        ticket_system_url="https://original.example.com",
    )
    if occurrence.venue.created_at != now():
        occurrence.venue.created_at = now()
        occurrence.venue.save(update_fields=["created_at"])
    variables = deepcopy(UPDATE_OCCURRENCE_VARIABLES)
    variables["input"].pop("capacityOverride", None)
    variables["input"]["id"] = get_global_id(occurrence)
    variables["input"]["eventId"] = get_global_id(occurrence.event)
    variables["input"]["venueId"] = get_global_id(occurrence.venue)
    variables["input"]["ticketSystem"] = (
        {"url": "https://updated.example.com"} if not nullify_url else {"url": ""}
    )

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION, variables=variables
    )

    if nullify_url and published:
        assert_match_error_code(executed, TICKET_SYSTEM_URL_MISSING_ERROR)
    else:
        snapshot.assert_match(executed)


def test_delete_occurrence_permission_denied(api_client, user_api_client):
    executed = api_client.execute(
        DELETE_OCCURRENCE_MUTATION, variables={"input": {"id": ""}}
    )
    assert_permission_denied(executed)

    executed = user_api_client.execute(
        DELETE_OCCURRENCE_MUTATION, variables={"input": {"id": ""}}
    )
    assert_permission_denied(executed)


def test_delete_occurrence_project_user(project_user_api_client, occurrence):
    child = ChildWithGuardianFactory(project=occurrence.event.project)
    EnrolmentFactory(occurrence=occurrence, child=child)
    context = project_user_api_client.context
    ChildRequestCache.set(context, child)
    assert ChildRequestCache.get(context, child.id) == child

    project_user_api_client.execute(
        DELETE_OCCURRENCE_MUTATION,
        variables={"input": {"id": to_global_id("OccurrenceNode", occurrence.id)}},
    )
    assert Occurrence.objects.count() == 0
    assert ChildRequestCache.get(context, child.id) is None


def test_update_event_permission_denied(api_client, user_api_client):
    executed = api_client.execute(
        UPDATE_EVENT_MUTATION, variables=UPDATE_EVENT_VARIABLES
    )
    assert_permission_denied(executed)

    executed = user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=UPDATE_EVENT_VARIABLES
    )
    assert_permission_denied(executed)


@pytest.mark.django_db(reset_sequences=True)
def test_update_event_project_user(
    snapshot, project_user_api_client, event, event_group
):
    event_variables = deepcopy(UPDATE_EVENT_VARIABLES)
    event_node_id = to_global_id("EventNode", event.id)
    event_group_node_id = to_global_id("EventGroupNode", event_group.id)
    event_variables["input"]["id"] = event_node_id
    event_variables["input"]["eventGroupId"] = event_group_node_id
    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=event_variables
    )
    assert "errors" not in executed, executed["errors"]
    assert executed["data"]["updateEvent"]["event"]["id"] == event_node_id
    assert executed["data"]["updateEvent"]["event"]["eventGroup"]["id"] == (
        event_group_node_id
    )
    snapshot.assert_match(executed)


@pytest.mark.django_db(reset_sequences=True)
def test_update_event_ready_for_event_group_publishing(
    snapshot, project_user_api_client, event, event_group
):
    event.event_group = event_group
    event.save()
    assert event.event_group.id == event_group.id

    variables = {
        "input": {"id": get_global_id(event), "readyForEventGroupPublishing": True},
    }
    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )
    assert executed["data"]["updateEvent"]["event"]["readyForEventGroupPublishing"]
    snapshot.assert_match(executed)
    # the event group id should be still set
    event.refresh_from_db()
    assert event.event_group.id == event_group.id


def test_update_event_replaces_theme_paths(project_user_api_client, project):
    rhythm = ThemePathFactory(slug="rhythm", name="Rytmi")
    story = ThemePathFactory(slug="story", name="Tarina")
    event = EventFactory(project=project, theme_paths=[rhythm])
    variables = {
        "input": {"id": get_global_id(event), "themePathIds": [get_global_id(story)]}
    }

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert "errors" not in executed, executed["errors"]
    assert list(event.theme_paths.values_list("slug", flat=True)) == ["story"]


@pytest.mark.parametrize("source_slugs", [[], ["rhythm", "story"]])
def test_update_event_without_theme_paths_keeps_them(
    project_user_api_client, project, source_slugs
):
    event = EventFactory(
        project=project,
        ready_for_event_group_publishing=False,
        theme_paths=[ThemePathFactory(slug=slug) for slug in source_slugs],
    )
    variables = {
        "input": {"id": get_global_id(event), "readyForEventGroupPublishing": True}
    }

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert "errors" not in executed, executed["errors"]
    assert set(event.theme_paths.values_list("slug", flat=True)) == set(source_slugs)


def test_update_event_rejects_empty_theme_paths(project_user_api_client, project):
    rhythm = ThemePathFactory(slug="rhythm", name="Rytmi")
    event = EventFactory(project=project, theme_paths=[rhythm])
    variables = {"input": {"id": get_global_id(event), "themePathIds": []}}

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "At least one theme path is required." in str(executed["errors"])
    assert list(event.theme_paths.values_list("slug", flat=True)) == ["rhythm"]


def test_update_ticketmaster_event(snapshot, project_user_api_client):
    event = EventFactory(
        published_at=now(),
        ticket_system=Event.TICKETMASTER,
        ticket_system_url="https://original.example.com",
    )
    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)
    variables["input"]["ticketSystem"] = {
        "url": "https://updated.example.com",
        "endTime": "2020-02-02T02:02:02Z",
    }
    variables["input"].pop("capacityPerOccurrence")

    executed = project_user_api_client.execute(
        UPDATE_TICKETMASTER_EVENT_MUTATION, variables=variables
    )

    snapshot.assert_match(executed)


def test_update_ticketmaster_event_cannot_change_ticket_system(project_user_api_client):
    event = EventFactory(
        published_at=now(),
        ticket_system=Event.TICKETMASTER,
        ticket_system_url="https://original.example.com",
    )
    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)
    variables["input"]["ticketSystem"] = Event.INTERNAL
    variables["input"].pop("capacityPerOccurrence")

    project_user_api_client.execute(
        UPDATE_TICKETMASTER_EVENT_MUTATION, variables=variables
    )

    event.refresh_from_db()
    assert event.ticket_system == Event.TICKETMASTER


def test_update_ticketmaster_event_cannot_remove_url(project_user_api_client):
    event = EventFactory(
        published_at=now(),
        ticket_system=Event.TICKETMASTER,
        ticket_system_url="https://original.example.com",
    )
    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)
    variables["input"]["ticketSystem"] = {"url": ""}
    variables["input"].pop("capacityPerOccurrence")

    executed = project_user_api_client.execute(
        UPDATE_TICKETMASTER_EVENT_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)


def test_delete_event_permission_denied(api_client, user_api_client):
    executed = api_client.execute(
        DELETE_EVENT_MUTATION, variables={"input": {"id": ""}}
    )
    assert_permission_denied(executed)

    executed = user_api_client.execute(
        DELETE_EVENT_MUTATION, variables={"input": {"id": ""}}
    )
    assert_permission_denied(executed)


def test_delete_event_project_user(project_user_api_client, event):
    project_user_api_client.execute(
        DELETE_EVENT_MUTATION,
        variables={"input": {"id": to_global_id("EventNode", event.id)}},
    )
    assert Event.objects.count() == 0


def test_update_event_translations(project_user_api_client, event):
    assert event.translations.count() == 1
    event_variables = deepcopy(UPDATE_EVENT_VARIABLES)
    event_variables["input"]["id"] = to_global_id("EventNode", event.id)

    # Test add translation
    new_translation: Dict[str, (list, str)] = {
        "name": "Event name",
        "description": "Event description",
        "shortDescription": "Event short description",
        "languageCode": "EN",
    }
    event_variables["input"]["translations"].append(new_translation)
    project_user_api_client.execute(UPDATE_EVENT_MUTATION, variables=event_variables)
    assert event.has_translation(new_translation["languageCode"].lower())

    # Test invalid translation
    new_translation["languageCode"] = "foo"
    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=event_variables
    )

    # GraphQL input error for missing/invalid required fields
    assert_match_error_code(executed, GENERAL_ERROR)
    assert "languageCode" in str(executed["errors"])


def test_upload_image_to_event(project_user_api_client, snapshot, project):
    add_event_variables = deepcopy(ADD_EVENT_VARIABLES)
    add_event_variables["input"]["projectId"] = to_global_id("ProjectNode", project.id)
    # noinspection PyTypeChecker
    add_event_variables["input"]["image"] = SimpleUploadedFile(
        "sample.jpg", content=None, content_type="image/jpeg"
    )

    project_user_api_client.execute(ADD_EVENT_MUTATION, variables=add_event_variables)
    assert Event.objects.count() == 1
    event = Event.objects.first()
    assert event.image


def test_publish_event_no_publish_permission(project_user_api_client):
    event = EventFactory()
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)

    executed = project_user_api_client.execute(
        PUBLISH_EVENT_MUTATION, variables=variables
    )

    assert_permission_denied(executed)


def test_publish_event_not_own_project(publisher_api_client, another_project):
    event = EventFactory(project=another_project)
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)

    executed = publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=variables)

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


def test_publish_event(snapshot, publisher_api_client, unpublished_event):
    assert not unpublished_event.is_published()
    event_variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    event_variables["input"]["id"] = to_global_id("EventNode", unpublished_event.id)
    executed = publisher_api_client.execute(
        PUBLISH_EVENT_MUTATION, variables=event_variables
    )
    snapshot.assert_match(executed)

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_MUTATION, variables=event_variables
    )

    assert_match_error_code(executed, EVENT_ALREADY_PUBLISHED_ERROR)


def test_publish_event_registration_opens_at_past_is_rejected(
    publisher_api_client, unpublished_event
):
    registration_opens_at = now() - timedelta(microseconds=1)
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event)
    variables["input"]["registrationOpensAt"] = registration_opens_at.isoformat()

    executed = publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=variables)

    unpublished_event.refresh_from_db()
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert not unpublished_event.is_published()
    assert unpublished_event.registration_opens_at is None


def test_publish_event_registration_opens_at_now_is_accepted(
    publisher_api_client, unpublished_event
):
    registration_opens_at = now()
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event)
    variables["input"]["registrationOpensAt"] = registration_opens_at.isoformat()

    executed = publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=variables)

    unpublished_event.refresh_from_db()
    assert "errors" not in executed
    assert unpublished_event.is_published()
    assert unpublished_event.registration_opens_at == registration_opens_at


def test_publish_event_registration_opens_at_without_timezone_is_rejected(
    publisher_api_client, unpublished_event
):
    registration_opens_at = (now() + timedelta(days=1)).replace(tzinfo=None)
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event)
    variables["input"]["registrationOpensAt"] = registration_opens_at.isoformat()

    executed = publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=variables)

    unpublished_event.refresh_from_db()
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert not unpublished_event.is_published()
    assert unpublished_event.registration_opens_at is None


def test_publish_event_registration_opens_at_required(
    publisher_api_client, unpublished_event
):
    variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event)
    variables["input"].pop("registrationOpensAt")

    executed = publisher_api_client.execute(PUBLISH_EVENT_MUTATION, variables=variables)

    unpublished_event.refresh_from_db()
    assert "registrationOpensAt" in executed["errors"][0]["message"]
    assert not unpublished_event.is_published()


@pytest.mark.parametrize("url_missing", (True, False))
def test_publish_ticketmaster_event(snapshot, publisher_api_client, url_missing):
    occurrence = OccurrenceFactory(
        ticket_system_url="" if url_missing else "https://example.com",
        event__ticket_system=Event.TICKETMASTER,
    )

    event_variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    event_variables["input"]["id"] = get_global_id(occurrence.event)
    executed = publisher_api_client.execute(
        PUBLISH_EVENT_MUTATION, variables=event_variables
    )

    if url_missing:
        assert_match_error_code(executed, TICKET_SYSTEM_URL_MISSING_ERROR)
    else:
        snapshot.assert_match(executed)


def test_event_filter_by_project(
    two_project_user_api_client, project, another_project, snapshot
):
    EventFactory(name="Should be visible", project=project)
    EventFactory(name="Should NOT be visible", project=another_project)
    variables = {"projectId": get_global_id(project)}

    executed = two_project_user_api_client.execute(
        EVENTS_FILTER_QUERY, variables=variables
    )

    snapshot.assert_match(executed)


def test_event_theme_paths(project_user_api_client, project):
    rhythm = ThemePathFactory(slug="rhythm", name="Rytmi", sort_order=1)
    story = ThemePathFactory(slug="story", name="Tarina", sort_order=2)
    EventFactory(name="Both", project=project, theme_paths=[story, rhythm])

    executed = project_user_api_client.execute(EVENTS_THEME_PATHS_QUERY)

    assert executed == {
        "data": {
            "events": {
                "edges": [
                    {
                        "node": {
                            "name": "Both",
                            "themePaths": [
                                {"slug": "rhythm", "name": "Rytmi"},
                                {"slug": "story", "name": "Tarina"},
                            ],
                        }
                    }
                ]
            }
        }
    }


def test_event_theme_paths_resolver_does_not_query_per_theme_path(
    django_assert_num_queries, project
):
    """The theme paths and all their translations are loaded in 2 queries.

    Not 1 query for the theme paths plus 1 per theme path for its
    translations, which is what happens when the event has no prefetch.
    """
    translations = {
        "fi": {"name": "Nimi", "description": "Kuvaus"},
        "sv": {"name": "Namn", "description": "Beskrivning"},
        "en": {"name": "Name", "description": "Description"},
    }
    event = EventFactory(
        project=project,
        theme_paths=[
            ThemePathFactory(slug=slug, translations=translations)
            for slug in ["a", "b", "c"]
        ],
    )
    event = Event.objects.get(pk=event.pk)

    with django_assert_num_queries(2):
        theme_paths = EventNode.resolve_theme_paths(event, None)
        for theme_path in theme_paths:
            list(theme_path.translations.all())


def test_event_filter_by_theme_path(project_user_api_client, project):
    rhythm = ThemePathFactory(slug="rhythm", name="Rytmi")
    story = ThemePathFactory(slug="story", name="Tarina")
    EventFactory(name="Rhythm", project=project, theme_paths=[rhythm])
    EventFactory(name="Story", project=project, theme_paths=[story])
    EventFactory(name="Both", project=project, theme_paths=[rhythm, story])

    executed = project_user_api_client.execute(
        EVENTS_THEME_PATHS_QUERY, variables={"themePath": "rhythm"}
    )

    assert executed == {
        "data": {
            "events": {
                "edges": [
                    {
                        "node": {
                            "name": "Rhythm",
                            "themePaths": [{"slug": "rhythm", "name": "Rytmi"}],
                        }
                    },
                    {
                        "node": {
                            "name": "Both",
                            "themePaths": [
                                {"slug": "rhythm", "name": "Rytmi"},
                                {"slug": "story", "name": "Tarina"},
                            ],
                        }
                    },
                ]
            }
        }
    }


@pytest.mark.parametrize(
    "language,expected_name", [("fi", "Rytmi"), ("sv", "Rytm"), ("en", "Rhythm")]
)
def test_event_theme_paths_are_in_active_language(
    project_user_api_client, project, rhythm_theme_path, language, expected_name
):
    EventFactory(project=project, theme_paths=[rhythm_theme_path])
    translation.activate(language)

    executed = project_user_api_client.execute(EVENTS_THEME_PATHS_QUERY)

    [edge] = executed["data"]["events"]["edges"]
    assert edge["node"]["themePaths"] == [{"slug": "rhythm", "name": expected_name}]


def test_event_theme_paths_fall_back_to_finnish_without_translation(
    project_user_api_client, project
):
    dance = ThemePathFactory(slug="dance", name="Tanssi")
    EventFactory(project=project, theme_paths=[dance])
    translation.activate("en")

    executed = project_user_api_client.execute(EVENTS_THEME_PATHS_QUERY)

    [edge] = executed["data"]["events"]["edges"]
    assert edge["node"]["themePaths"] == [{"slug": "dance", "name": "Tanssi"}]


@pytest.mark.parametrize(
    "accept_language,expected_name",
    [
        (None, "Rytmi"),
        ("sv", "Rytm"),
        ("en", "Rhythm"),
        ("de,en;q=0.5", "Rhythm"),
        ("de", "Rytmi"),
    ],
)
def test_event_theme_paths_follow_accept_language_header(
    client,
    project_user_api_client,
    project,
    rhythm_theme_path,
    accept_language,
    expected_name,
):
    EventFactory(project=project, theme_paths=[rhythm_theme_path])
    client.force_login(project_user_api_client.user)
    headers = {"Accept-Language": accept_language} if accept_language else {}

    response = client.post(
        "/graphql",
        {"query": EVENTS_THEME_PATHS_QUERY},
        content_type="application/json",
        headers=headers,
    )

    [edge] = response.json()["data"]["events"]["edges"]
    assert edge["node"]["themePaths"] == [{"slug": "rhythm", "name": expected_name}]


def test_event_filter_by_upcoming_events(
    guardian_api_client,
    child_with_user_guardian,
    settings,
):
    not_visible = timezone.now() - timedelta(minutes=5)
    future = timezone.now() + timedelta(days=1)
    # No occurrences
    EventFactory(published_at=now())
    OccurrenceFactory.create(
        time=not_visible, event__name="Not visible", event__published_at=not_visible
    )
    OccurrenceFactory.create(
        time=future, event__name="In the future", event__published_at=now()
    )

    executed = guardian_api_client.execute(
        EVENTS_FILTER_QUERY, variables={"upcoming": True}
    )
    events = [event["node"]["name"] for event in executed["data"]["events"]["edges"]]

    assert set(events) == {"In the future"}


def test_enrol_occurrence(
    api_client, guardian_api_client, snapshot, occurrence, child_with_user_guardian
):
    non_authen_executed = api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=ENROL_OCCURRENCE_VARIABLES
    )
    assert_permission_denied(non_authen_executed)

    # old enrollment to another event that should not matter
    EnrolmentFactory(child=child_with_user_guardian)

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )
    snapshot.assert_match(executed)


def test_already_enroled_occurrence(
    guardian_api_client, occurrence, child_with_user_guardian
):
    EnrolmentFactory(child=child_with_user_guardian, occurrence=occurrence)

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, CHILD_ALREADY_JOINED_EVENT_ERROR)


def test_enrol_event_not_published(guardian_api_client, child_with_user_guardian):
    event = EventFactory()
    occurrence = OccurrenceFactory(event=event, time=timezone.now() + timedelta(days=1))

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = get_global_id(occurrence)
    enrolment_variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, EVENT_NOT_PUBLISHED_ERROR)


def test_enrol_occurrence_registration_not_open(
    guardian_api_client, child_with_user_guardian, future
):
    occurrence = OccurrenceFactory(
        time=future,
        event__published_at=now(),
        event__registration_opens_at=future,
        event__capacity_per_occurrence=10,
    )

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = get_global_id(occurrence)
    enrolment_variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, REGISTRATION_NOT_OPEN_ERROR)
    assert not Enrolment.objects.exists()


def test_already_enrolled_same_event(
    guardian_api_client, occurrence, child_with_user_guardian
):
    another_occurrence = OccurrenceFactory(
        event=occurrence.event, time=timezone.now() + timedelta(days=1)
    )
    EnrolmentFactory(child=child_with_user_guardian, occurrence=another_occurrence)

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = get_global_id(occurrence)
    enrolment_variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, CHILD_ALREADY_JOINED_EVENT_ERROR)


def test_already_enrolled_same_event_group(
    guardian_api_client, child_with_user_guardian, event_group
):
    event_1 = EventFactory(event_group=event_group, published_at=timezone.now())
    event_2 = EventFactory(event_group=event_group, published_at=timezone.now())
    occurrence_1 = OccurrenceFactory(
        event=event_1, time=timezone.now() + timedelta(days=1)
    )
    occurrence_2 = OccurrenceFactory(
        event=event_2, time=timezone.now() + timedelta(days=2)
    )

    EnrolmentFactory(child=child_with_user_guardian, occurrence=occurrence_1)

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = get_global_id(occurrence_2)
    enrolment_variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, CHILD_ALREADY_JOINED_EVENT_ERROR)


def test_enrol_occurrence_not_allowed(
    guardian_api_client, occurrence, child_with_random_guardian
):
    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_random_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )
    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


@freeze_time("2020-11-11")
@pytest.mark.parametrize(
    "enrolled_amount,should_raise", [(0, False), (1, False), (2, True), (3, True)]
)
@pytest.mark.parametrize("use_ticket_system_passwords", [True, False])
def test_enrol_limit_reached(
    enrolled_amount,
    should_raise,
    guardian_api_client,
    child_with_user_guardian,
    snapshot,
    use_ticket_system_passwords,
):
    if use_ticket_system_passwords:
        previous_events = TicketmasterEventFactory.create_batch(
            enrolled_amount,
            published_at=timezone.now(),
            project=child_with_user_guardian.project,
        )
        for ev in previous_events:
            TicketSystemPasswordFactory(child=child_with_user_guardian, event=ev)
        occurrence = OccurrenceFactory(
            time=timezone.now(),
            event__published_at=timezone.now(),
            event__project=child_with_user_guardian.project,
            event__ticket_system=Event.INTERNAL,
        )
    else:
        occurrences = OccurrenceFactory.create_batch(
            enrolled_amount + 1,
            time=timezone.now(),
            event__published_at=timezone.now(),
            event__project=child_with_user_guardian.project,
            event__ticket_system=Event.INTERNAL,
        )
        for i in range(enrolled_amount):
            EnrolmentFactory(child=child_with_user_guardian, occurrence=occurrences[i])
        occurrence = occurrences[-1]

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    if should_raise:
        assert_match_error_code(executed, INELIGIBLE_OCCURRENCE_ENROLMENT)
    else:
        snapshot.assert_match(executed)


def test_unenrol_occurrence(
    api_client,
    user_api_client,
    snapshot,
    occurrence,
    project,
    child_with_random_guardian,
    settings,
):
    settings.KUKKUU_ENROLMENT_UNENROL_HOURS_BEFORE = 0
    non_authen_executed = api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=ENROL_OCCURRENCE_VARIABLES
    )
    assert_permission_denied(non_authen_executed)

    child = ChildWithGuardianFactory(
        relationship__guardian__user=user_api_client.user, project=project
    )
    EnrolmentFactory(occurrence=occurrence, child=child)

    EnrolmentFactory(occurrence=occurrence, child=child_with_random_guardian)
    assert Enrolment.objects.count() == 2
    assert child.occurrences.count() == 1
    assert child_with_random_guardian.occurrences.count() == 1

    unenrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    unenrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    unenrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_random_guardian.id
    )

    executed = user_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=unenrolment_variables
    )
    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)
    assert Enrolment.objects.count() == 2
    assert child.occurrences.count() == 1
    assert child_with_random_guardian.occurrences.count() == 1

    unenrolment_variables["input"]["childId"] = to_global_id("ChildNode", child.id)
    executed = user_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=unenrolment_variables
    )
    assert Enrolment.objects.count() == 1
    assert child.occurrences.count() == 0
    assert child_with_random_guardian.occurrences.count() == 1
    snapshot.assert_match(executed)


def test_ticket_not_valid_after_unenrol(user_api_client, occurrence, project, settings):
    settings.KUKKUU_ENROLMENT_UNENROL_HOURS_BEFORE = 0
    child = ChildWithGuardianFactory(
        relationship__guardian__user=user_api_client.user, project=project
    )
    enrolment = EnrolmentFactory(occurrence=occurrence, child=child)
    assert Enrolment.objects.count() == 1
    to_be_invalid_reference_id = enrolment.reference_id

    unenrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    unenrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    unenrolment_variables["input"]["childId"] = to_global_id("ChildNode", child.id)
    user_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=unenrolment_variables
    )
    assert Enrolment.objects.count() == 0

    with pytest.raises(EnrolmentReferenceIdDoesNotExist):
        check_ticket_validity(to_be_invalid_reference_id)


def test_cannot_unenrol_from_occurrence_in_past(
    guardian_api_client, child_with_user_guardian, past
):
    enrolment = EnrolmentFactory(occurrence__time=past, child=child_with_user_guardian)

    variables = deepcopy(UNENROL_OCCURRENCE_VARIABLES)
    variables["input"]["occurrenceId"] = get_global_id(enrolment.occurrence)
    variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, PAST_ENROLMENT_ERROR)


@freeze_time("2024-01-01 12:00:00")
def test_cannot_unenrol_within_48_hours(
    guardian_api_client, child_with_user_guardian, settings
):
    settings.KUKKUU_ENROLMENT_UNENROL_HOURS_BEFORE = 48
    # Create occurrence 47 hours in future (within 48 hour limit)
    future_time = timezone.now() + timedelta(hours=47)
    enrolment = EnrolmentFactory(
        occurrence__time=future_time, child=child_with_user_guardian
    )

    variables = deepcopy(UNENROL_OCCURRENCE_VARIABLES)
    variables["input"]["occurrenceId"] = get_global_id(enrolment.occurrence)
    variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, "TOO_LATE_TO_UNENROL_ERROR")


@freeze_time("2024-01-01 12:00:00")
def test_can_unenrol_outside_48_hours(
    guardian_api_client, child_with_user_guardian, settings
):
    settings.KUKKUU_ENROLMENT_UNENROL_HOURS_BEFORE = 48
    # Create occurrence 49 hours in future (outside 48 hour limit)
    future_time = timezone.now() + timedelta(hours=49)
    enrolment = EnrolmentFactory(
        occurrence__time=future_time, child=child_with_user_guardian
    )

    variables = deepcopy(UNENROL_OCCURRENCE_VARIABLES)
    variables["input"]["occurrenceId"] = get_global_id(enrolment.occurrence)
    variables["input"]["childId"] = get_global_id(child_with_user_guardian)

    executed = guardian_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION, variables=variables
    )

    assert "errors" not in executed


def test_maximum_enrolment(
    guardian_api_client, occurrence, project, child_with_user_guardian
):
    max_capacity = occurrence.event.capacity_per_occurrence
    children = ChildWithGuardianFactory.create_batch(max_capacity, project=project)
    for child in children:
        EnrolmentFactory(occurrence=occurrence, child=child)

    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, OCCURRENCE_IS_FULL_ERROR)


def test_invalid_occurrence_enrolment(
    guardian_api_client, event, venue, child_with_user_guardian
):
    occurrence = OccurrenceFactory(
        time=datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.now().tzinfo),
        venue=venue,
        event=event,
    )
    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )
    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )

    assert_match_error_code(executed, PAST_OCCURRENCE_ERROR)


def test_normal_translation_fields(snapshot, user_api_client, event):
    variables = {"id": to_global_id("EventNode", event.id)}
    for code in settings.PARLER_SUPPORTED_LANGUAGE_CODES:
        new_translation = "{} Translation".format(code)
        with switch_language(event, code):
            event.name = new_translation
            event.save()
        translation.activate(code)
        executed = user_api_client.execute(EVENT_QUERY, variables=variables)
        translated_name = [
            trans
            for trans in executed["data"]["event"]["translations"]
            if trans["languageCode"] == code.upper()
        ][0]["name"]
        assert executed["data"]["event"]["name"] == translated_name


def test_occurrences_filter_by_date(user_api_client, snapshot, event, venue):
    OccurrenceFactory(
        time=datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.now().tzinfo),
        event=event,
        venue=venue,
    )
    OccurrenceFactory(
        time=datetime(1970, 1, 2, 0, 0, 0, tzinfo=timezone.now().tzinfo),
        event=event,
        venue=venue,
    )
    variables = {"date": "1970-01-02"}
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)

    assert len(executed["data"]["occurrences"]["edges"]) == 1
    OccurrenceFactory(
        time=datetime(1970, 1, 2, 0, 0, 0, tzinfo=timezone.now().tzinfo),
        event=event,
        venue=venue,
    )
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)
    assert len(executed["data"]["occurrences"]["edges"]) == 2
    snapshot.assert_match(executed)


def test_occurrences_filter_by_time(user_api_client, snapshot, event, venue):
    for i in range(10, 12):
        OccurrenceFactory(
            time=datetime(1970, 1, 1, i, 0, 0, tzinfo=timezone.now().tzinfo),
            event=event,
            venue=venue,
        )
        OccurrenceFactory(
            time=datetime(1970, 1, 2, i + 1, 0, 0, tzinfo=timezone.now().tzinfo),
            event=event,
            venue=venue,
        )
    OccurrenceFactory(
        time=datetime(1970, 1, 1, 13, 0, 0, tzinfo=timezone.now().tzinfo),
        event=event,
        venue=venue,
    )
    variables_1 = {"time": "12:00:00"}
    variables_2 = {"time": "14:00:00+02:00"}
    variables_3 = {"time": "11:00:00+00:00"}

    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables_1)
    assert len(executed["data"]["occurrences"]["edges"]) == 1
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables_2)
    assert len(executed["data"]["occurrences"]["edges"]) == 1
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables_3)
    assert len(executed["data"]["occurrences"]["edges"]) == 2
    snapshot.assert_match(executed)


def test_occurrences_filter_by_upcoming(user_api_client, snapshot, event, venue):
    OccurrenceFactory(
        time=datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.now().tzinfo),
        event=event,
        venue=venue,
    )
    OccurrenceFactory(time=timezone.now(), event=event, venue=venue)
    variables = {"upcoming": True}

    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)
    assert len(executed["data"]["occurrences"]["edges"]) == 1
    variables = {"upcoming": False}
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)
    assert len(executed["data"]["occurrences"]["edges"]) == 2

    snapshot.assert_match(executed)


@pytest.mark.parametrize("filter_value", (True, False))
def test_occurrences_filter_by_upcoming_with_leeway(
    user_api_client, snapshot, event, venue, filter_value
):
    OccurrenceFactory(
        time=timezone.now()
        - timedelta(minutes=settings.KUKKUU_ENROLLED_OCCURRENCE_IN_PAST_LEEWAY + 1),
        event=event,
        venue=venue,
    )
    OccurrenceFactory(
        time=timezone.now()
        - timedelta(minutes=settings.KUKKUU_ENROLLED_OCCURRENCE_IN_PAST_LEEWAY - 1),
        event=event,
        venue=venue,
    )

    executed = user_api_client.execute(
        OCCURRENCES_FILTER_QUERY, variables={"upcomingWithLeeway": filter_value}
    )
    snapshot.assert_match(executed)


@pytest.mark.parametrize("filter_value", (True, False))
def test_occurrences_filter_by_upcoming_with_ongoing(
    user_api_client, snapshot, event, venue, filter_value
):
    event.duration = 60
    event.save()
    OccurrenceFactory(
        time=timezone.now()
        - timedelta(minutes=event.duration)
        - timedelta(minutes=settings.KUKKUU_ENROLLED_OCCURRENCE_IN_PAST_LEEWAY + 1),
        event=event,
        venue=venue,
    )
    OccurrenceFactory(
        time=timezone.now()
        - timedelta(minutes=event.duration)
        - timedelta(minutes=settings.KUKKUU_ENROLLED_OCCURRENCE_IN_PAST_LEEWAY - 1),
        event=event,
        venue=venue,
    )

    executed = user_api_client.execute(
        OCCURRENCES_FILTER_QUERY, variables={"upcomingWithOngoing": filter_value}
    )
    snapshot.assert_match(executed)


def test_occurrences_filter_by_venue(user_api_client, snapshot, event, venue, project):
    occurrences = OccurrenceFactory.create_batch(
        2, venue=VenueFactory(project=project), event=event
    )
    another_occurrences = OccurrenceFactory.create_batch(3, venue=venue, event=event)

    variables = {"venueId": to_global_id("VenueNode", occurrences[0].venue.id)}
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)
    assert len(executed["data"]["occurrences"]["edges"]) == len(occurrences)

    variables = {"venueId": to_global_id("VenueNode", another_occurrences[0].venue.id)}
    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)
    assert len(executed["data"]["occurrences"]["edges"]) == len(another_occurrences)

    snapshot.assert_match(executed)


def test_occurrences_filter_by_event(user_api_client, snapshot, event, project):
    OccurrenceFactory.create_batch(
        2, event=event, time=datetime(1970, 1, 1, 12, tzinfo=timezone.now().tzinfo)
    )
    OccurrenceFactory.create_batch(
        3,
        event__project=project,
        time=datetime(1981, 2, 18, 12, tzinfo=timezone.now().tzinfo),
    )
    variables = {"eventId": to_global_id("EventNode", event.id)}

    executed = user_api_client.execute(OCCURRENCES_FILTER_QUERY, variables=variables)

    snapshot.assert_match(executed)


@pytest.mark.parametrize(
    ("language_codes", "expected_count"),
    [
        pytest.param(["fin"], 3, id="one-language"),
        pytest.param(["swe"], 2, id="another-language"),
        pytest.param(["FIN"], 3, id="uppercase-code"),
        pytest.param(["swe", "eng"], 3, id="any-of-languages"),
        pytest.param(["fin", "eng"], 3, id="no-duplicates-when-several-match"),
        pytest.param(["fin", "swe", "eng"], 5, id="all-languages"),
        pytest.param(["xxx"], 0, id="unknown-code"),
        pytest.param([], 5, id="empty-list-applies-no-filter"),
    ],
)
def test_occurrences_filter_by_languages(
    user_api_client, event, venue, language_codes, expected_count
):
    fin, swe, eng = (
        Language.objects.get(alpha_3_code=code) for code in ("fin", "swe", "eng")
    )
    OccurrenceFactory.create_batch(2, venue=venue, event=event, languages=[fin])
    OccurrenceFactory.create_batch(2, venue=venue, event=event, languages=[swe])
    OccurrenceFactory(venue=venue, event=event, languages=[fin, eng])

    executed = user_api_client.execute(
        OCCURRENCES_FILTER_QUERY, variables={"languages": language_codes}
    )

    assert len(executed["data"]["occurrences"]["edges"]) == expected_count


@pytest.mark.parametrize(
    ("accessibility_slugs", "expected_count"),
    [
        pytest.param(["sensory_test"], 3, id="single-slug"),
        pytest.param(["SENSORY_TEST"], 3, id="case-insensitive"),
        pytest.param(["hearing_test"], 2, id="another-single-slug"),
        pytest.param(
            ["sensory_test", "vision_test"], 3, id="no-duplicates-when-several-match"
        ),
        pytest.param(
            ["sensory_test", "hearing_test", "vision_test"], 5, id="all-accessibilities"
        ),
        pytest.param(["unknown_slug"], 0, id="unknown-slug"),
        pytest.param([], 5, id="empty-list-applies-no-filter"),
        pytest.param(["  "], 5, id="whitespace-only-applies-no-filter"),
    ],
)
def test_occurrences_filter_by_accessibilities(
    user_api_client, event, venue, accessibility_slugs, expected_count
):
    sensory = AccessibilityFactory(slug="sensory_test")
    hearing = AccessibilityFactory(slug="hearing_test")
    vision = AccessibilityFactory(slug="vision_test")
    OccurrenceFactory.create_batch(
        2, venue=venue, event=event, accessibilities=[sensory]
    )
    OccurrenceFactory.create_batch(
        2, venue=venue, event=event, accessibilities=[hearing]
    )
    OccurrenceFactory(venue=venue, event=event, accessibilities=[sensory, vision])

    executed = user_api_client.execute(
        OCCURRENCES_FILTER_QUERY, variables={"accessibilities": accessibility_slugs}
    )

    assert executed.get("errors") is None
    assert len(executed["data"]["occurrences"]["edges"]) == expected_count


def test_occurrences_filter_by_project(
    two_project_user_api_client, snapshot, project, another_project
):
    OccurrenceFactory(
        event__project=project,
        event__published_at=now(),
        time=datetime(1970, 1, 1, 12, tzinfo=timezone.now().tzinfo),
    )
    OccurrenceFactory(
        event__project=another_project,
        event__published_at=now(),
        time=datetime(1981, 2, 18, 12, tzinfo=timezone.now().tzinfo),
    )
    variables = {"projectId": get_global_id(project)}

    executed = two_project_user_api_client.execute(
        OCCURRENCES_FILTER_QUERY, variables=variables
    )

    snapshot.assert_match(executed)


def test_occurrence_available_capacity_and_enrolment_count(
    user_api_client, snapshot, occurrence, project
):
    occurrence.event.capacity_per_occurrence = 48
    occurrence.event.save(update_fields=["capacity_per_occurrence"])
    max_capacity = occurrence.event.capacity_per_occurrence
    # Each enrolment reserves 2 physical seats (1 child + 1 adult).
    EnrolmentFactory.create_batch(3, occurrence=occurrence, child__project=project)
    variables = {"id": to_global_id("OccurrenceNode", occurrence.id)}
    executed = user_api_client.execute(OCCURRENCE_QUERY, variables=variables)
    assert executed["data"]["occurrence"]["remainingCapacity"] == max_capacity - 6
    assert executed["data"]["occurrence"]["enrolmentCount"] == 3
    e = EnrolmentFactory(occurrence=occurrence, child__project=project)
    executed = user_api_client.execute(OCCURRENCE_QUERY, variables=variables)
    assert executed["data"]["occurrence"]["remainingCapacity"] == max_capacity - 8
    assert executed["data"]["occurrence"]["enrolmentCount"] == 4
    e.delete()
    executed = user_api_client.execute(OCCURRENCE_QUERY, variables=variables)
    assert executed["data"]["occurrence"]["remainingCapacity"] == max_capacity - 6
    assert executed["data"]["occurrence"]["enrolmentCount"] == 3
    snapshot.assert_match(executed)


def test_enrolment_visibility(
    guardian_api_client, snapshot, occurrence, project, child_with_user_guardian
):
    EnrolmentFactory.create_batch(3, occurrence=occurrence, child__project=project)
    EnrolmentFactory(child=child_with_user_guardian, occurrence=occurrence)
    variables = {"id": to_global_id("OccurrenceNode", occurrence.id)}
    executed = guardian_api_client.execute(OCCURRENCE_QUERY, variables=variables)
    assert len(executed["data"]["occurrence"]["enrolments"]["edges"]) == 1
    snapshot.assert_match(executed)


def test_enrolment_visibility_project_user(
    project_user_api_client, snapshot, project, another_project
):
    enrolment = EnrolmentFactory(
        child__name="ME ME ME",
        child__project=project,
        occurrence__event__project=project,
    )
    EnrolmentFactory(
        child__name="NOT me",
        child__project=another_project,
        occurrence__event__project=another_project,
    )
    variables = {"id": get_global_id(enrolment.occurrence)}

    executed = project_user_api_client.execute(
        """
        query Occurrence($id: ID!) {
          occurrence(id: $id){
            enrolments {
              edges {
                node {
                  child {
                    name
                  }
                }
              }
            }
          }
        }
        """,
        variables=variables,
    )

    snapshot.assert_match(executed)


@pytest.mark.django_db(reset_sequences=True)
def test_required_translation(project_user_api_client, snapshot, project):
    # Finnish translation required when creating event
    variable = deepcopy(ADD_EVENT_VARIABLES)
    variable["input"]["projectId"] = to_global_id("ProjectNode", project.id)
    variable["input"]["translations"][0]["languageCode"] = "SV"
    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variable)
    assert_match_error_code(executed, MISSING_DEFAULT_TRANSLATION_ERROR)
    variable["input"]["translations"][0]["languageCode"] = "FI"
    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variable)
    snapshot.assert_match(executed)

    # Test delete default translation
    event = EventFactory(project=project)
    if not event.has_translation("fi"):
        event.create_translation(language_code="fi", name="Finnish translation")
    event_variables = {
        "input": {
            "id": "",
            "translations": [
                {
                    "name": "Event test in swedish",
                    "shortDescription": "Short desc",
                    "description": "desc",
                    "imageAltText": "Image alt text",
                    "languageCode": "SV",
                }
            ],
            "duration": 1000,
            "participantsPerInvite": "FAMILY",
            "capacityPerOccurrence": 30,
        }
    }
    event_variables["input"]["id"] = to_global_id("EventNode", event.id)
    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=event_variables
    )
    assert_match_error_code(executed, MISSING_DEFAULT_TRANSLATION_ERROR)


def test_update_field_with_null_value(project_user_api_client, project):
    event = EventFactory(project=project)
    # To make sure event has Finnish translation and bypass the language validation
    if not event.has_translation("fi"):
        event.create_translation(language_code="fi", name="Finnish translation")
    event_variables = deepcopy(UPDATE_EVENT_VARIABLES)
    event_variables["input"]["id"] = to_global_id("EventNode", event.id)
    # Null value for not-nullable field
    event_variables["input"]["participantsPerInvite"] = None
    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=event_variables
    )
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "cannot be null" in str(executed["errors"])


def test_child_enrol_occurrence_from_different_project(
    snapshot, guardian_api_client, child_with_user_guardian, occurrence, another_project
):
    another_occurrence = OccurrenceFactory(
        event__project=another_project,
        event__published_at=timezone.now(),
        venue__project=another_project,
    )
    assert Occurrence.objects.count() == 2
    enrolment_variables = deepcopy(ENROL_OCCURRENCE_VARIABLES)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )
    snapshot.assert_match(executed)
    enrolment_variables["input"]["occurrenceId"] = to_global_id(
        "OccurrenceNode", another_occurrence.id
    )
    enrolment_variables["input"]["childId"] = to_global_id(
        "ChildNode", child_with_user_guardian.id
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION, variables=enrolment_variables
    )
    assert_match_error_code(executed, INELIGIBLE_OCCURRENCE_ENROLMENT)


@pytest.mark.parametrize(
    "max_query_depth,expected_error_message",
    [
        (3, "'Events' exceeds maximum operation depth of 3."),
        (4, None),
    ],
)
def test_api_query_depth(settings, event, max_query_depth, expected_error_message):
    settings.KUKKUU_QUERY_MAX_DEPTH = max_query_depth
    user = GuardianFactory().user
    request = RequestFactory().post("/graphql")
    request.user = user

    query = """
    query Events {
      events {
        edges {
          node {
            project {
              name
            }
          }
        }
      }
    }
    """

    view = SentryGraphQLView()
    result = view.execute_graphql_request(
        request=request,
        data=None,
        variables=None,
        operation_name="Events",
        query=query,
    )

    assert (result.errors is None) == (expected_error_message is None)
    assert str(expected_error_message) in str(result.errors)


@pytest.mark.parametrize("expected_attended", [True, None])
def test_set_enrolment_attendance(
    snapshot,
    project_user_api_client,
    occurrence,
    child_with_user_guardian,
    expected_attended,
):
    enrolment = EnrolmentFactory(
        occurrence=occurrence,
        child=child_with_user_guardian,
        attended=None if expected_attended else True,
    )
    variables = {
        "input": {
            "enrolmentId": get_global_id(enrolment),
            "attended": expected_attended,
        }
    }

    executed = project_user_api_client.execute(
        SET_ENROLMENT_ATTENDANCE_MUTATION, variables=variables
    )

    snapshot.assert_match(executed)
    enrolment.refresh_from_db()
    assert enrolment.attended == expected_attended


def test_set_enrolment_attendance_another_project_child(
    project_user_api_client,
    occurrence,
    another_project,
):
    another_project_child = ChildWithGuardianFactory(project=another_project)
    enrolment = EnrolmentFactory(
        occurrence=occurrence, child=another_project_child, attended=None
    )
    variables = {"input": {"enrolmentId": get_global_id(enrolment), "attended": True}}

    executed = project_user_api_client.execute(
        SET_ENROLMENT_ATTENDANCE_MUTATION, variables=variables
    )

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


@pytest.mark.parametrize(
    "capacity_override, enrolment_count, expected_capacity, expected_remaining_capacity",
    (
        (5, 0, 5, 5),
        (5, 2, 5, 1),
        (5, 3, 5, 0),
        (None, 0, 10, 10),
        (None, 4, 10, 2),
        (None, 5, 10, 0),
        (None, 6, 10, 0),
        (0, 0, 0, 0),
    ),
)
def test_occurrence_capacity(
    guardian_api_client,
    project,
    django_assert_num_queries,
    capacity_override,
    enrolment_count,
    expected_capacity,
    expected_remaining_capacity,
):
    """
    Test OccurrenceNode capacity and remainingCapacity across default event
    capacity (10) and capacityOverride values. Each enrolment reserves 2
    physical seats (1 child + 1 adult), and remainingCapacity is clamped at 0.
    """
    default_capacity = 10
    occurrence = OccurrenceFactory(
        event__project=project,
        venue__project=project,
        event__published_at=now(),
        event__capacity_per_occurrence=default_capacity,
        capacity_override=capacity_override,
    )
    EnrolmentFactory.create_batch(
        enrolment_count, occurrence=occurrence, child__project=project
    )

    # Prime the user's cached `administered_projects` property so we measure the
    # GraphQL occurrence query count deterministically across all 8 parametrized runs.
    _ = guardian_api_client.user.administered_projects

    # Constant 5 queries regardless of enrolment_count (0..6):
    # 1. Fetch Occurrence with annotated reserved_seats and remaining_capacity
    # 2. Prefetch venue translations
    # 3. Prefetch accessibilities
    # 4. Prefetch languages
    # 5. Prefetch language translations
    with django_assert_num_queries(5):
        executed = guardian_api_client.execute(
            """
                query OccurrenceCapacity($id: ID!) {
                  occurrence(id: $id){
                    capacity
                    capacityOverride
                    enrolmentCount
                    remainingCapacity
                  }
                }
            """,
            variables={"id": get_global_id(occurrence)},
        )

    assert executed == {
        "data": {
            "occurrence": {
                "capacity": expected_capacity,
                "capacityOverride": capacity_override,
                "enrolmentCount": enrolment_count,
                "remainingCapacity": expected_remaining_capacity,
            }
        }
    }


@pytest.mark.parametrize("published", (False, True))
def test_event_group_query_normal_user_and_project_user(
    snapshot, user_api_client, project_user_api_client, published
):
    event_group = EventGroupFactory(published_at=now() if published else None)
    variables = {"id": get_global_id(event_group)}

    executed = user_api_client.execute(EVENT_GROUP_QUERY, variables=variables)
    snapshot.assert_match(executed)

    executed = project_user_api_client.execute(EVENT_GROUP_QUERY, variables=variables)
    snapshot.assert_match(executed)


def test_event_group_query_wrong_project(
    snapshot, project_user_api_client, another_project
):
    event_group = EventGroupFactory(project=another_project)

    executed = project_user_api_client.execute(
        EVENT_GROUP_QUERY, variables={"id": get_global_id(event_group)}
    )

    snapshot.assert_match(executed)


def test_events_and_event_groups_query_normal_user(snapshot, guardian_api_client):
    EventFactory(name="I'M UNPUBLISHED AND SHOULDN'T BE VISIBLE")
    EventFactory(name="Published internal Event", published_at=now())
    TicketmasterEventFactory(name="Ticket master event", published_at=now())
    LippupisteEventFactory(name="Lippupiste event", published_at=now())
    TixlyEventFactory(name="Tixly event", published_at=now())
    EventGroupFactory(name="I'M UNPUBLISHED AND SHOULD NOT BE VISIBLE")
    EventGroupFactory(name="Published EventGroup", published_at=now())

    executed = guardian_api_client.execute(EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY)

    snapshot.assert_match(executed)


def test_events_and_event_groups_query_project_user(snapshot, project_user_api_client):
    first_event = EventFactory(name="I should be the first")
    EventFactory(event_group=EventGroupFactory(name="I should be the in the middle"))
    last_event = EventFactory(name="I should be the last")
    Event.objects.filter(pk=first_event.pk).update(
        created_at=now() + timedelta(minutes=1)
    )
    Event.objects.filter(pk=last_event.pk).update(
        created_at=now() - timedelta(minutes=1)
    )

    executed = project_user_api_client.execute(EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY)

    snapshot.assert_match(executed)


def test_events_and_event_groups_query_project_filtering(
    snapshot,
    project_user_api_client,
    two_project_user_api_client,
    project,
    another_project,
):
    EventGroupFactory(name="The project's EventGroup", project=project)
    EventFactory(name="The project's Event", project=project)
    EventGroupFactory(name="Another project's EventGroup", project=another_project)
    EventFactory(name="Another project's Event", project=another_project)

    executed = project_user_api_client.execute(EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY)
    snapshot.assert_match(executed)

    executed = two_project_user_api_client.execute(EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY)
    snapshot.assert_match(executed)

    executed = two_project_user_api_client.execute(
        EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY,
        variables={"projectId": get_global_id(project)},
    )
    snapshot.assert_match(executed)


@pytest.mark.parametrize("has_event_group", [True, False])
def test_events_and_event_groups_query_upcoming_filter(
    guardian_api_client,
    child_with_user_guardian,
    settings,
    snapshot,
    has_event_group,
):
    not_visible = timezone.now() - timedelta(minutes=5)
    future = timezone.now() + timedelta(days=1)

    # No occurrences
    EventFactory(
        published_at=now(),
        event_group=EventGroupFactory(published_at=now()) if has_event_group else None,
    )
    OccurrenceFactory.create(
        time=not_visible,
        event__name="Not visible",
        event__published_at=not_visible,
        event__event_group=(
            EventGroupFactory(name="Not visible", published_at=not_visible)
            if has_event_group
            else None
        ),
    )
    OccurrenceFactory.create(
        time=future,
        event__name="In the future",
        event__published_at=now(),
        event__event_group=(
            EventGroupFactory(name="In the future", published_at=now())
            if has_event_group
            else None
        ),
    )

    executed = guardian_api_client.execute(
        EVENTS_AND_EVENT_GROUPS_SIMPLE_QUERY, variables={"upcoming": True}
    )

    snapshot.assert_match(executed)


ADD_EVENT_GROUP_VARIABLES = {
    "input": {
        "translations": [
            {
                "name": "Event group test",
                "shortDescription": "Short desc",
                "description": "desc",
                "imageAltText": "Image alt text",
                "languageCode": "FI",
            }
        ],
        "projectId": "",
    }
}


def test_add_event_group_permission_denied(
    api_client, user_api_client, project_user_api_client, project
):
    variables = deepcopy(ADD_EVENT_GROUP_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)

    executed = api_client.execute(ADD_EVENT_GROUP_MUTATION, variables=variables)
    assert_permission_denied(executed)

    executed = user_api_client.execute(ADD_EVENT_GROUP_MUTATION, variables=variables)
    assert_permission_denied(executed)

    executed = project_user_api_client.execute(
        ADD_EVENT_GROUP_MUTATION, variables=variables
    )
    assert_permission_denied(executed)


def test_add_event_group(snapshot, event_group_manager_api_client, project):
    variables = deepcopy(ADD_EVENT_GROUP_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)

    executed = event_group_manager_api_client.execute(
        ADD_EVENT_GROUP_MUTATION, variables=variables
    )
    snapshot.assert_match(executed)


UPDATE_EVENT_GROUP_VARIABLES = {
    "input": {
        "id": "",
        "translations": [
            {
                "name": "Event group test in suomi",
                "shortDescription": "Short desc",
                "description": "desc",
                "imageAltText": "Image alt text",
                "languageCode": "FI",
            },
            {
                "name": "Event group test in swedish",
                "shortDescription": "Short desc",
                "description": "desc",
                "imageAltText": "Image alt text",
                "languageCode": "SV",
            },
        ],
    }
}


def test_update_event_group_permission_denied(
    api_client, user_api_client, project_user_api_client, event_group
):
    variables = deepcopy(UPDATE_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event_group)

    executed = api_client.execute(UPDATE_EVENT_GROUP_MUTATION, variables=variables)
    assert_permission_denied(executed)

    executed = user_api_client.execute(UPDATE_EVENT_GROUP_MUTATION, variables=variables)
    assert_permission_denied(executed)

    executed = project_user_api_client.execute(
        UPDATE_EVENT_GROUP_MUTATION, variables=variables
    )
    assert_permission_denied(executed)


def test_update_event_group(snapshot, event_group_manager_api_client, event_group):
    variables = deepcopy(UPDATE_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event_group)
    executed = event_group_manager_api_client.execute(
        UPDATE_EVENT_GROUP_MUTATION, variables=variables
    )
    snapshot.assert_match(executed)


def test_delete_event_group_permission_denied(
    api_client, user_api_client, project_user_api_client, event_group
):
    variables = {"input": {"id": get_global_id(event_group)}}
    executed = api_client.execute(DELETE_EVENT_GROUP_MUTATION, variables=variables)
    assert_permission_denied(executed)

    executed = user_api_client.execute(DELETE_EVENT_GROUP_MUTATION, variables=variables)
    assert_permission_denied(executed)

    executed = project_user_api_client.execute(
        DELETE_EVENT_GROUP_MUTATION, variables=variables
    )
    assert_permission_denied(executed)


def test_delete_event_group(snapshot, event_group_manager_api_client, event_group):
    executed = event_group_manager_api_client.execute(
        DELETE_EVENT_GROUP_MUTATION,
        variables={"input": {"id": get_global_id(event_group)}},
    )

    snapshot.assert_match(executed)
    assert EventGroup.objects.count() == 0


def test_publish_event_group_no_publish_permission(project_user_api_client):
    event = EventFactory(event_group=EventGroupFactory())
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event.event_group)

    executed = project_user_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    assert_permission_denied(executed)


def test_publish_event_group_not_own_project(publisher_api_client, another_project):
    event = EventFactory(
        project=another_project, event_group=EventGroupFactory(project=another_project)
    )
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event.event_group)

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


def test_publish_event_group_events_not_ready(publisher_api_client):
    event = EventFactory(event_group=EventGroupFactory())
    EventFactory(event_group=event.event_group, ready_for_event_group_publishing=False)
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event.event_group)

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    assert_match_error_code(executed, EVENT_GROUP_NOT_READY_FOR_PUBLISHING_ERROR)


def test_publish_event_group(snapshot, publisher_api_client):
    event = EventFactory(
        event_group=EventGroupFactory(), ready_for_event_group_publishing=True
    )
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event.event_group)

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    snapshot.assert_match(executed)

    event.refresh_from_db()
    assert event.event_group.published_at
    assert event.published_at

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    assert_match_error_code(executed, EVENT_GROUP_ALREADY_PUBLISHED_ERROR)


@pytest.fixture
def unpublished_event_group(project):
    """An unpublished event group with one event ready for publishing"""
    event_group = EventGroupFactory(project=project)
    EventFactory(project=project, event_group=event_group)
    return event_group


def test_publish_event_group_registration_opens_at_past_is_rejected(
    publisher_api_client, unpublished_event_group
):
    registration_opens_at = now() - timedelta(microseconds=1)
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event_group)
    variables["input"]["registrationOpensAt"] = registration_opens_at.isoformat()

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    unpublished_event_group.refresh_from_db()
    event = unpublished_event_group.events.get()
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert not unpublished_event_group.is_published()
    assert not event.is_published()
    assert event.registration_opens_at is None


def test_publish_event_group_registration_opens_at_now_is_accepted(
    publisher_api_client, unpublished_event_group
):
    registration_opens_at = now()
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event_group)
    variables["input"]["registrationOpensAt"] = registration_opens_at.isoformat()

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    unpublished_event_group.refresh_from_db()
    event = unpublished_event_group.events.get()
    assert "errors" not in executed
    assert unpublished_event_group.is_published()
    assert event.is_published()
    assert event.registration_opens_at == registration_opens_at


def test_publish_event_group_registration_opens_at_without_timezone_is_rejected(
    publisher_api_client, unpublished_event_group
):
    registration_opens_at = (now() + timedelta(days=1)).replace(tzinfo=None)
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event_group)
    variables["input"]["registrationOpensAt"] = registration_opens_at.isoformat()

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    unpublished_event_group.refresh_from_db()
    event = unpublished_event_group.events.get()
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert not unpublished_event_group.is_published()
    assert not event.is_published()
    assert event.registration_opens_at is None


def test_publish_event_group_registration_opens_at_required(
    publisher_api_client, unpublished_event_group
):
    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(unpublished_event_group)
    variables["input"].pop("registrationOpensAt")

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    unpublished_event_group.refresh_from_db()
    assert "registrationOpensAt" in executed["errors"][0]["message"]
    assert not unpublished_event_group.is_published()
    assert not unpublished_event_group.events.get().is_published()


@pytest.mark.parametrize("event_ready", [True, False])
def test_republish_event_group(snapshot, publisher_api_client, event_ready, past):
    """Event group can be republished if it contains unpublished events which
    are ready for publishing.
    """
    event_group = EventGroupFactory(published_at=past)
    published_event = EventFactory(
        event_group=event_group,
        ready_for_event_group_publishing=True,
        published_at=past,
        registration_opens_at=past,
    )
    new_event = EventFactory(
        event_group=event_group,
        ready_for_event_group_publishing=event_ready,
    )

    variables = deepcopy(PUBLISH_EVENT_GROUP_VARIABLES)
    variables["input"]["id"] = get_global_id(event_group)

    executed = publisher_api_client.execute(
        PUBLISH_EVENT_GROUP_MUTATION, variables=variables
    )

    new_event.refresh_from_db()
    published_event.refresh_from_db()

    assert published_event.published_at == past
    assert published_event.registration_opens_at == past
    if event_ready:
        snapshot.assert_match(executed)
        assert new_event.published_at
        assert new_event.registration_opens_at.isoformat() == REGISTRATION_OPENS_AT
    else:
        assert_match_error_code(executed, EVENT_GROUP_NOT_READY_FOR_PUBLISHING_ERROR)
        assert not new_event.published_at
        assert new_event.registration_opens_at is None


def test_add_single_event_when_single_events_disallowed(
    project_user_api_client, project
):
    Project.objects.filter(id=project.id).update(single_events_allowed=False)

    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = to_global_id("ProjectNode", project.id)
    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert_match_error_code(executed, SINGLE_EVENTS_DISALLOWED_ERROR)


def test_occurrence_ticket_system(snapshot, guardian_api_client):
    occurrence = OccurrenceFactory(
        ticket_system_url="https://example.com",
        event__ticket_system=Event.TICKETMASTER,
        event__published_at=now(),
    )

    executed = guardian_api_client.execute(
        OCCURRENCE_TICKET_SYSTEM_QUERY, variables={"id": get_global_id(occurrence)}
    )

    snapshot.assert_match(executed)


@pytest.mark.parametrize("registration_open", [True, False])
@pytest.mark.parametrize("is_project_admin", [True, False])
def test_ticket_system_urls_before_registration_opens(
    guardian_api_client,
    project_user_api_client,
    project,
    future,
    registration_open,
    is_project_admin,
):
    """External ticket system URLs are hidden before the event's registration
    opens, except from the project admins.
    """
    client = project_user_api_client if is_project_admin else guardian_api_client
    occurrence = OccurrenceFactory(
        ticket_system_url="https://example.com/occurrence",
        event=TicketmasterEventFactory(
            project=project,
            ticket_system_url="https://example.com/event",
            registration_opens_at=now() if registration_open else future,
        ),
    )
    is_visible = registration_open or is_project_admin

    event_executed = client.execute(
        EVENT_TICKET_SYSTEM_URL_QUERY, variables={"id": get_global_id(occurrence.event)}
    )
    occurrence_executed = client.execute(
        OCCURRENCE_TICKET_SYSTEM_QUERY, variables={"id": get_global_id(occurrence)}
    )

    assert event_executed["data"]["event"]["ticketSystem"]["url"] == (
        "https://example.com/event" if is_visible else None
    )
    assert occurrence_executed["data"]["occurrence"]["ticketSystem"]["url"] == (
        "https://example.com/occurrence" if is_visible else None
    )


def test_event_ticket_system_password_own_child_password_exists(
    snapshot, guardian_api_client
):
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )
    existing_password = TicketSystemPasswordFactory(
        event=event, child=child, value="the correct password"
    )

    variables = {"eventId": get_global_id(event), "childId": get_global_id(child)}

    executed = guardian_api_client.execute(
        EVENT_TICKET_SYSTEM_PASSWORD_QUERY,
        variables=variables,
    )

    snapshot.assert_match(executed)
    assert child.ticket_system_passwords.get(event=event) == existing_password


def test_event_ticket_system_password_own_child_no_password(guardian_api_client):
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )

    variables = {"eventId": get_global_id(event), "childId": get_global_id(child)}

    executed = guardian_api_client.execute(
        EVENT_TICKET_SYSTEM_PASSWORD_QUERY,
        variables=variables,
    )

    assert executed["data"]["event"]["ticketSystem"]["childPassword"] is None
    assert not child.ticket_system_passwords.filter(event=event).exists()


def test_event_ticket_system_password_not_own_child(guardian_api_client):
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    another_child = ChildWithGuardianFactory()
    another_childs_password = TicketSystemPasswordFactory(  # noqa: F841
        event=event, child=another_child, value="FATAL LEAK"
    )
    some_free_password = TicketSystemPasswordFactory(event=event)  # noqa: F841

    variables = {
        "eventId": get_global_id(event),
        "childId": get_global_id(another_child),
    }

    executed = guardian_api_client.execute(
        EVENT_TICKET_SYSTEM_PASSWORD_QUERY,
        variables=variables,
    )

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


def test_event_ticket_system_password_counts(snapshot, project_user_api_client):
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())

    # free passwords
    TicketSystemPasswordFactory.create_batch(3, event=event, child=None)

    # used passwords
    TicketSystemPasswordFactory.create_batch(2, event=event, assigned_at=now())

    # another event free passwords, should not affect anything
    TicketSystemPasswordFactory.create_batch(7, child=None)

    # another event used passwords, should not affect anything
    TicketSystemPasswordFactory.create_batch(6, assigned_at=now())

    variables = {"eventId": get_global_id(event)}

    executed = project_user_api_client.execute(
        EVENT_TICKET_SYSTEM_PASSWORD_COUNTS_QUERY,
        variables=variables,
    )

    # expect 3 free passwords and 2 used passwords
    snapshot.assert_match(executed)


def test_event_ticket_system_password_counts_no_permission(guardian_api_client):
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    TicketSystemPasswordFactory.create_batch(3, event=event, child=None)

    variables = {"eventId": get_global_id(event)}

    executed = guardian_api_client.execute(
        EVENT_TICKET_SYSTEM_PASSWORD_COUNTS_QUERY,
        variables=variables,
    )

    assert_match_error_code(executed, PERMISSION_DENIED_ERROR)


@pytest.mark.parametrize(
    "free_passwords_count, expected_result",
    [
        (0, False),
        (1, True),
        (123, True),
    ],
)
def test_event_ticket_system_has_any_free_passwords(
    free_passwords_count, expected_result, guardian_api_client
):
    """
    Test that a non-anonymous user without project permissions can
    check if an event has any free passwords.
    """
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())

    # free passwords
    TicketSystemPasswordFactory.create_batch(
        free_passwords_count, event=event, child=None
    )

    # used passwords
    TicketSystemPasswordFactory.create_batch(2, event=event, assigned_at=now())

    # another event free passwords, should not affect anything
    TicketSystemPasswordFactory.create_batch(7, child=None)

    # another event used passwords, should not affect anything
    TicketSystemPasswordFactory.create_batch(6, assigned_at=now())

    variables = {"eventId": get_global_id(event)}

    executed = guardian_api_client.execute(
        EVENT_TICKET_SYSTEM_HAS_ANY_FREE_PASSWORDS_QUERY,
        variables=variables,
    )

    assert executed == {
        "data": {"event": {"ticketSystem": {"hasAnyFreePasswords": expected_result}}}
    }


def test_event_ticket_system_has_any_free_passwords_no_permission(api_client):
    """
    Test that anonymous access to event's hasAnyFreePasswords is denied.
    """
    assert api_client.user.is_anonymous is True
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    TicketSystemPasswordFactory.create(event=event, child=None)

    variables = {"eventId": get_global_id(event)}

    executed = api_client.execute(
        EVENT_TICKET_SYSTEM_HAS_ANY_FREE_PASSWORDS_QUERY,
        variables=variables,
    )

    assert_match_error_code(executed, PERMISSION_DENIED_ERROR)


def test_import_ticket_system_passwords(snapshot, project_user_api_client):
    """project admins should be able to import a list passwords to an event."""
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    passwords = ["123", "asd", "xyz321"]

    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={"input": {"eventId": get_global_id(event), "passwords": passwords}},
    )
    snapshot.assert_match(executed)
    assert (
        executed["data"]["importTicketSystemPasswords"]["event"]["name"] == event.name
    )
    assert executed["data"]["importTicketSystemPasswords"]["passwords"] == passwords
    assert TicketSystemPassword.objects.count() == len(passwords)


def test_import_ticket_system_passwords_errors_with_integrity_errors(
    snapshot, project_user_api_client
):
    """
    When importing some non-unique passwords,
    the process should continue and
    the given unique passwords should be imported
    and the errors should be listed in the errors field.
    """
    existing_passwords = ["123", "asd", "xyz321"]
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    for password in existing_passwords:
        TicketSystemPasswordFactory(event=event, value=password)

    passwords_imported = (
        ["more", "passwords"] + existing_passwords + ["to", "test", "errors"]
    )

    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={
            "input": {"eventId": get_global_id(event), "passwords": passwords_imported}
        },
    )
    new_passwords = [p for p in passwords_imported if p not in existing_passwords]
    snapshot.assert_match(executed)
    assert (
        executed["data"]["importTicketSystemPasswords"]["event"]["name"] == event.name
    )
    # Passwords should contain only the added passwords
    assert executed["data"]["importTicketSystemPasswords"]["passwords"] == new_passwords
    error_values = [
        e["value"] for e in executed["data"]["importTicketSystemPasswords"]["errors"]
    ]
    assert all([p in error_values for p in existing_passwords])
    assert all([p not in error_values for p in new_passwords])
    assert TicketSystemPassword.objects.count() == len(
        new_passwords + existing_passwords
    )


def test_import_ticket_system_passwords_missing_required_params(
    project_user_api_client,
):
    """Some of the required params are missing"""
    # No passwords
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={"input": {"eventId": get_global_id(event), "passwords": None}},
    )
    assert_match_error_code(executed, GENERAL_ERROR)

    # No event id
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={"input": {"eventId": None, "passwords": ["secret-coupon"]}},
    )
    assert_match_error_code(executed, GENERAL_ERROR)

    # Empty list of passwords
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={"input": {"eventId": get_global_id(event), "passwords": []}},
    )
    assert_match_error_code(executed, TICKET_SYSTEM_PASSWORD_NOTHING_TO_IMPORT_ERROR)


def test_import_ticket_system_passwords_event_not_exist(project_user_api_client):
    """The event where the passwords are imported does not exist"""
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    event_id = get_global_id(event)
    event.delete()
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={"input": {"eventId": event_id, "passwords": ["secret-coupon"]}},
    )
    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


def test_import_ticket_system_passwords_invalid_permissions(guardian_api_client):
    """
    The user who is importing does not have enough permissions to do the operation.
    Only the project admins should have the permissions.
    """
    event = EventFactory(ticket_system=Event.TICKETMASTER)
    executed = guardian_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={
            "input": {"eventId": get_global_id(event), "passwords": ["secret-coupon"]}
        },
    )
    assert_match_error_code(executed, PERMISSION_DENIED_ERROR)


def test_import_ticket_system_passwords_other_organisation_denied(
    project_user_api_client,
):
    """
    A project user cannot import passwords into an event belonging to another
    organisation.
    """
    other_org = OrganisationFactory(name="Other Organisation")
    published_event = EventFactory(
        ticket_system=Event.TICKETMASTER,
        organisation=other_org,
        published_at=now(),
    )
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={
            "input": {
                "eventId": get_global_id(published_event),
                "passwords": ["secret-coupon"],
            }
        },
    )
    assert_match_error_code(executed, PERMISSION_DENIED_ERROR)
    assert TicketSystemPassword.objects.count() == 0

    unpublished_event = EventFactory(
        ticket_system=Event.TICKETMASTER,
        organisation=other_org,
        published_at=None,
    )
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={
            "input": {
                "eventId": get_global_id(unpublished_event),
                "passwords": ["secret-coupon"],
            }
        },
    )
    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)
    assert TicketSystemPassword.objects.count() == 0


def test_import_ticket_system_passwords_other_project_denied(
    project_user_api_client,
):
    """
    A project user cannot import passwords into a published event belonging to
    another project.
    """
    other_project = ProjectFactory(year=2030)
    published_event = EventFactory(
        ticket_system=Event.TICKETMASTER,
        project=other_project,
        published_at=now(),
    )
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={
            "input": {
                "eventId": get_global_id(published_event),
                "passwords": ["secret-coupon"],
            }
        },
    )
    assert_match_error_code(executed, PERMISSION_DENIED_ERROR)
    assert TicketSystemPassword.objects.count() == 0


def test_import_ticket_system_passwords_system_admin_other_organisation_allowed(
    project_user_api_client,
):
    """
    A system administrator with project admin permission can import passwords
    into an event belonging to another organisation.
    """
    project_user_api_client.user.is_staff = True
    project_user_api_client.user.save(update_fields=["is_staff"])

    other_org = OrganisationFactory(name="Other Organisation")
    event = EventFactory(
        ticket_system=Event.TICKETMASTER,
        organisation=other_org,
        published_at=now(),
    )
    executed = project_user_api_client.execute(
        IMPORT_TICKET_SYSTEM_PASSWORDS_MUTATION,
        variables={
            "input": {
                "eventId": get_global_id(event),
                "passwords": ["secret-coupon"],
            }
        },
    )
    assert executed["data"]["importTicketSystemPasswords"]["passwords"] == [
        "secret-coupon"
    ]
    assert TicketSystemPassword.objects.filter(event=event).count() == 1


def _assign_ticket_system_password(client, event, child) -> dict:
    variables = {
        "input": {
            "eventId": get_global_id(event),
            "childId": get_global_id(child),
        }
    }

    return client.execute(
        ASSIGN_TICKET_SYSTEM_PASSWORD_MUTATION,
        variables=variables,
    )


def test_assign_ticket_system_password_success(guardian_api_client):
    """
    Test that a free password can be assigned to a child.
    """
    event = EventFactory(
        name="Test event", ticket_system=Event.TICKETMASTER, published_at=now()
    )
    child = ChildWithGuardianFactory(
        name="Test child",
        relationship__guardian=guardian_api_client.user.guardian,
    )
    someone_elses_password = TicketSystemPasswordFactory(  # noqa: F841
        event=event, value="FATAL LEAK", assigned_at=now()
    )
    free_password = TicketSystemPasswordFactory(
        event=event, child=None, value="The correct password"
    )
    another_free_password = TicketSystemPasswordFactory(  # noqa: F841
        event=event, child=None, value="Wrong password"
    )

    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert executed == {
        "data": {
            "assignTicketSystemPassword": {
                "child": {"name": "Test child"},
                "event": {"name": "Test event"},
                "password": "The correct password",
            }
        }
    }

    assert child.ticket_system_passwords.get(event=event) == free_password


def test_assign_ticket_system_password_already_assigned(guardian_api_client):
    """
    Test that a password can not be assigned to a child who already has it.
    """
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )
    used_password = TicketSystemPasswordFactory(
        event=event, child=child, value="Used password"
    )
    free_password = TicketSystemPasswordFactory(
        event=event, child=None, value="Free password"
    )
    assert set(TicketSystemPassword.objects.all()) == {used_password, free_password}

    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert_match_error_code(executed, TICKET_SYSTEM_PASSWORD_ALREADY_ASSIGNED_ERROR)


def test_assign_ticket_system_password_no_free_passwords(
    guardian_api_client,
):
    """
    Test that if there are no free passwords available, then a password can not be
    assigned because of this.
    """
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )
    TicketSystemPasswordFactory(
        event=event, value="Someone else's password", assigned_at=now()
    )

    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert_match_error_code(executed, NO_FREE_TICKET_SYSTEM_PASSWORDS_ERROR)


def test_assign_ticket_system_password_internal_event(guardian_api_client):
    """
    Test that a password can not be assigned to an internal ticket system event.
    """
    event = EventFactory(ticket_system=Event.INTERNAL, published_at=now())
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )

    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert_match_error_code(executed, API_USAGE_ERROR)
    assert executed["errors"][0]["message"] == (
        "Password can not be assigned to internal ticket system event"
    )


def test_assign_ticket_system_password_not_published_event(guardian_api_client):
    """
    Test that event that has not been published is not visible to
    AssignTicketSystemPassword mutation.
    """
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=None)
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )

    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


def test_assign_ticket_system_password_registration_not_open(
    guardian_api_client, future
):
    event = TicketmasterEventFactory(registration_opens_at=future)
    child = ChildWithGuardianFactory(
        relationship__guardian=guardian_api_client.user.guardian
    )
    TicketSystemPasswordFactory(event=event, child=None)

    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert_match_error_code(executed, REGISTRATION_NOT_OPEN_ERROR)
    assert not child.ticket_system_passwords.exists()


def _create_data_for_ticket_system_password_only_externals_enrolment_limit_tests(
    client, enrolment_limit, existing_enrolment_count
) -> tuple[Event, Child, TicketSystemPassword]:
    """
    Create test data for testing the AssignTicketSystemPassword mutation
    with only external ticket system events & existing ticket system passwords.
    """
    project = ProjectFactory(enrolment_limit=enrolment_limit)
    event = EventFactory(
        name="Test event",
        project=project,
        ticket_system=Event.TICKETMASTER,
        published_at=now(),
    )
    child = ChildWithGuardianFactory(
        name="Test child",
        project=project,
        relationship__guardian=client.user.guardian,
    )
    TicketSystemPasswordFactory.create_batch(
        size=existing_enrolment_count,
        child=child,
        event__project=project,
        event__published_at=now(),
    )
    free_password = TicketSystemPasswordFactory(
        event=event, child=None, value="Free password"
    )
    return event, child, free_password


@pytest.mark.parametrize(
    "enrolment_limit, existing_enrolment_count",
    [
        (1, 0),
        (2, 0),
        (2, 1),
        (3, 0),
        (3, 1),
        (3, 2),
        (10, 1),
        (10, 9),
        (100, 99),
    ],
)
def test_assign_ticket_system_password_only_externals_enrolment_limit_not_full(
    guardian_api_client, enrolment_limit, existing_enrolment_count
):
    """
    Test that a free password can be assigned to a child when the yearly enrolment limit
    has not been reached. Tests without internal event enrolments.
    """
    event, child, free_password = (
        _create_data_for_ticket_system_password_only_externals_enrolment_limit_tests(
            guardian_api_client, enrolment_limit, existing_enrolment_count
        )
    )
    assert child.ticket_system_passwords.count() == existing_enrolment_count
    assert not Enrolment.objects.exists()
    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert "errors" not in executed
    assert child.ticket_system_passwords.count() == (existing_enrolment_count + 1)
    assert child.ticket_system_passwords.get(event=event) == free_password


@pytest.mark.parametrize(
    "enrolment_limit, existing_enrolment_count",
    [
        (1, 1),
        (1, 2),
        (2, 2),
        (2, 3),
        (3, 3),
        (3, 4),
        (10, 10),
        (20, 30),
    ],
)
def test_assign_ticket_system_password_only_externals_enrolment_limit_full(
    guardian_api_client,
    enrolment_limit,
    existing_enrolment_count,
):
    """
    Test that a free password can not be assigned to a child when the yearly enrolment
    limit has been reached. Tests without internal event enrolments.
    """
    event, child, free_password = (
        _create_data_for_ticket_system_password_only_externals_enrolment_limit_tests(
            guardian_api_client, enrolment_limit, existing_enrolment_count
        )
    )
    assert child.ticket_system_passwords.count() == existing_enrolment_count
    assert not Enrolment.objects.exists()
    executed = _assign_ticket_system_password(guardian_api_client, event, child)

    assert_match_error_code(executed, INELIGIBLE_OCCURRENCE_ENROLMENT)
    assert executed["errors"][0]["message"] == "Yearly enrolment limit has been reached"
    assert child.ticket_system_passwords.count() == existing_enrolment_count
    assert not child.ticket_system_passwords.filter(event=event).exists()


def test_assign_ticket_system_password_internal_and_external_enrolment_limit(
    guardian_api_client,
):
    """
    Test that a free password can not be assigned to a child when the yearly enrolment
    limit is reached by the sum of both internal and external events.
    """
    project = ProjectFactory(enrolment_limit=3)
    external_event = EventFactory(
        name="Test event",
        project=project,
        ticket_system=Event.TICKETMASTER,
        published_at=now(),
    )
    another_external_event = EventFactory(
        name="Second test event",
        project=project,
        ticket_system=Event.TICKETMASTER,
        published_at=now(),
    )
    child = ChildWithGuardianFactory(
        name="Test child",
        project=project,
        relationship__guardian=guardian_api_client.user.guardian,
    )
    TicketSystemPasswordFactory(
        child=child,
        event__project=project,
        event__published_at=now(),
    )
    TicketSystemPasswordFactory(event=external_event, child=None, value="Free password")
    internal_event = EventFactory(
        project=project,
        ticket_system=Event.INTERNAL,
        published_at=now(),
    )
    EnrolmentFactory(
        child=child,
        occurrence__time=now() + timedelta(hours=1),
        occurrence__event=internal_event,
    )
    assert child.enrolments.count() == 1
    assert child.ticket_system_passwords.count() == 1
    assert child.get_enrolment_count(now().year) == 2

    # Yearly limit has not been reached yet, so should be successful
    executed = _assign_ticket_system_password(
        guardian_api_client, external_event, child
    )

    assert "errors" not in executed
    assert child.ticket_system_passwords.count() == 2
    assert child.get_enrolment_count(now().year) == 3

    # Now the yearly limit has been reached, so this should fail
    executed = _assign_ticket_system_password(
        guardian_api_client, another_external_event, child
    )

    assert_match_error_code(executed, INELIGIBLE_OCCURRENCE_ENROLMENT)
    assert executed["errors"][0]["message"] == "Yearly enrolment limit has been reached"
    assert child.ticket_system_passwords.count() == 2
    assert child.get_enrolment_count(now().year) == 3


def test_assign_ticket_system_password_not_own_child(guardian_api_client):
    """
    Test that the user does not see someone else's child using
    AssignTicketSystemPassword mutation, and can not assign a password to them.
    """
    event = EventFactory(ticket_system=Event.TICKETMASTER, published_at=now())
    another_child = ChildWithGuardianFactory()
    some_free_password = TicketSystemPasswordFactory(event=event)  # noqa: F841

    # try to assign a password to someone else's child
    executed = _assign_ticket_system_password(guardian_api_client, event, another_child)

    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)
    assert not another_child.ticket_system_passwords.filter(event=event).exists()


TICKET_VERIFICATION_OCCURRENCE_CAPACITY = 24


# NOTE: api_client is for anonymous users
def test_verify_valid_ticket(api_client, snapshot):
    # Explicitly set event capacity_per_occurrence to
    # TICKET_VERIFICATION_OCCURRENCE_CAPACITY (24).
    # 1 standard enrolment reserves 2 seats (1 child + 1 adult) and has not yet
    # arrived (attended=None), so:
    # - reservedSeats = 2, pendingArrivalSeats = 2, handledEnrolmentCount = 0
    # - attendedSeats = 0, remainingEmptySeats = 24 (all 24 room seats are empty)
    upcoming_occurrence = OccurrenceFactory(
        time=timezone.now(),
        event__capacity_per_occurrence=TICKET_VERIFICATION_OCCURRENCE_CAPACITY,
    )
    valid_enrolment = EnrolmentFactory(occurrence=upcoming_occurrence)
    executed = api_client.execute(
        VERIFY_TICKET_QUERY, variables={"referenceId": valid_enrolment.reference_id}
    )
    assert executed["data"]["verifyTicket"]["validity"] is True
    assert (
        executed["data"]["verifyTicket"]["occurrenceTime"]
        == upcoming_occurrence.time.isoformat()
    )
    assert (
        executed["data"]["verifyTicket"]["eventName"] == upcoming_occurrence.event.name
    )
    assert (
        executed["data"]["verifyTicket"]["venueName"] == upcoming_occurrence.venue.name
    )
    assert (
        executed["data"]["verifyTicket"]["occurrenceArrivalStatus"]["capacity"]
        == TICKET_VERIFICATION_OCCURRENCE_CAPACITY
    )
    snapshot.assert_match(executed)


# NOTE: api_client is for anonymous users
def test_verify_invalid_ticket(api_client, snapshot):
    # Same seat accounting as test_verify_valid_ticket
    # (capacity=TICKET_VERIFICATION_OCCURRENCE_CAPACITY=24 via capacity_override,
    # 1 unhandled 2-seat enrolment -> reservedSeats=2, pendingArrivalSeats=2,
    # attendedSeats=0, remainingEmptySeats=24),
    # but validity=False because the occurrence is in the past.
    past_occurrence = OccurrenceFactory(
        time=timezone.now() - timedelta(days=1),
        capacity_override=TICKET_VERIFICATION_OCCURRENCE_CAPACITY,
    )
    invalid_enrolment = EnrolmentFactory(occurrence=past_occurrence)
    executed = api_client.execute(
        VERIFY_TICKET_QUERY, variables={"referenceId": invalid_enrolment.reference_id}
    )
    assert executed["data"]["verifyTicket"]["validity"] is False
    assert executed["data"]["verifyTicket"]["occurrenceArrivalStatus"] is None
    snapshot.assert_match(executed)


def test_erroneous_ticket_verification(api_client, snapshot):
    executed = api_client.execute(
        VERIFY_TICKET_QUERY, variables={"referenceId": "INVALID REFERENCE"}
    )
    assert executed["errors"][0]["message"] == "Could not decode the enrolment id"
    assert executed["data"]["verifyTicket"] is None
    snapshot.assert_match(executed)


@pytest.mark.parametrize(
    "init_value,updated_value", list(itertools.product([False, True], repeat=2))
)
# NOTE: Using a public client (anonymous user) for testing, since in the ticket KK-1224,
# it was decided that this mutation can be left open, because only the ticket owner
# and the admins should know the (secret) reference id for the ticket.
# Also, if the owner would mark themselves as attended or unattended,
# they would only make harm for themselves. The attended status is only used to track
# how many person have arrived and how many are still left to come.
def test_update_valid_ticket_attended(init_value, updated_value, api_client, snapshot):
    """The ticket can be marked as attended and unattended."""
    # Explicitly set event capacity_per_occurrence to
    # TICKET_VERIFICATION_OCCURRENCE_CAPACITY (24).
    # The single enrolment reserves 2 seats (1 child + 1 adult).
    # After updateTicketAttended runs, the ticket is handled (handledEnrolmentCount=1,
    # pendingArrivalSeats=0):
    # - When updated_value=True (1 child + 1 adult arrived): attendedSeats=2,
    #   remainingEmptySeats=22 (24 - 2).
    # - When updated_value=False (0 arrived): attendedSeats=0,
    #   remainingEmptySeats=24 (24 - 0).
    upcoming_occurrence = OccurrenceFactory(
        time=timezone.now(),
        event__capacity_per_occurrence=TICKET_VERIFICATION_OCCURRENCE_CAPACITY,
    )
    valid_enrolment = EnrolmentFactory(
        occurrence=upcoming_occurrence, attended=init_value
    )
    original_attended_count = valid_enrolment.occurrence.get_attended_enrolment_count()

    if init_value is True:
        assert original_attended_count > 0

    executed = api_client.execute(
        UPDATE_TICKET_ATTENDED_MUTATION,
        variables={
            "input": {
                "referenceId": valid_enrolment.reference_id,
                "arrivedChildrenCount": 1 if updated_value else 0,
                "arrivedGuardiansCount": 1 if updated_value else 0,
            }
        },
    )
    assert executed["data"]["updateTicketAttended"]["ticket"]["validity"] is True
    assert (
        executed["data"]["updateTicketAttended"]["ticket"]["occurrenceTime"]
        == upcoming_occurrence.time.isoformat()
    )
    assert (
        executed["data"]["updateTicketAttended"]["ticket"]["eventName"]
        == upcoming_occurrence.event.name
    )
    assert (
        executed["data"]["updateTicketAttended"]["ticket"]["venueName"]
        == upcoming_occurrence.venue.name
    )
    # Attended status should be the same as the input.
    assert (
        executed["data"]["updateTicketAttended"]["ticket"]["attended"] == updated_value
    )
    # check the attended count. If the attended status has changed...
    if init_value is not updated_value:
        if updated_value is True:
            # ...and the new value is True,
            # then the count of attended should have increased.
            assert valid_enrolment.occurrence.get_attended_enrolment_count() == (
                original_attended_count + 1
            )
        elif updated_value is False:
            # ...and the new value is False,
            # then the count of attended should have decreased.
            assert valid_enrolment.occurrence.get_attended_enrolment_count() == (
                original_attended_count - 1
            )
    else:
        # otherwise the attended count should stay unchanged.
        assert (
            valid_enrolment.occurrence.get_attended_enrolment_count()
            == original_attended_count
        )
    snapshot.assert_match(executed)


def test_get_enrolment_reference_id_with_authorized_guardian(
    guardian_api_client,
    occurrence,
    child_with_user_guardian,
):
    EnrolmentFactory(occurrence=occurrence, child=child_with_user_guardian)

    executed = guardian_api_client.execute(
        GET_ENROLMENT_REFERENCE_ID_QUERY,
        variables={"id": to_global_id("ChildNode", child_with_user_guardian.id)},
    )
    assert (
        executed["data"]["child"]["enrolments"]["edges"][0]["node"]["referenceId"]
        is not None
    )


def test_get_enrolment_reference_id_with_unauthorized_guardian(
    guardian_api_client,
    occurrence,
    child_with_random_guardian,
):
    EnrolmentFactory(occurrence=occurrence, child=child_with_random_guardian)

    # Random user should not see the reference id
    executed = guardian_api_client.execute(
        GET_ENROLMENT_REFERENCE_ID_QUERY,
        variables={"id": to_global_id("ChildNode", child_with_random_guardian.id)},
    )
    assert executed["data"]["child"] is None


def test_get_enrolment_reference_id_from_public_api(
    api_client,
    occurrence,
    child_with_random_guardian,
):
    EnrolmentFactory(occurrence=occurrence, child=child_with_random_guardian)

    # Random user should not see the reference id
    executed = api_client.execute(
        GET_ENROLMENT_REFERENCE_ID_QUERY,
        variables={"id": to_global_id("ChildNode", child_with_random_guardian.id)},
    )
    assert executed["data"]["child"] is None
    assert_permission_denied(executed)


def test_add_event_project_mismatch(
    project_user_api_client, project, another_project, event_group
):
    """
    Test that GraphQL mutation-level validation prevents adding an event
    to an event group that belongs to a different project.
    """

    # We assign another_project to the event group to ensure it's different
    assign_perm(
        ProjectPermission.ADMIN.value, project_user_api_client.user, another_project
    )
    assign_perm(
        ProjectPermission.MANAGE_EVENT_GROUPS.value,
        project_user_api_client.user,
        another_project,
    )

    event_group.project = another_project
    event_group.save()

    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = to_global_id("ProjectNode", project.id)
    variables["input"]["eventGroupId"] = to_global_id("EventGroupNode", event_group.id)

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "Event group does not belong to the project." in str(executed)


def test_update_event_group_project_mismatch(
    project_user_api_client, project, another_project, event_group, event
):
    """
    Test that updating an EventGroup to a different project fails
    if it has existing events in the old project, causing a mismatch.
    """

    # event_group and event belong to project
    event_group.project = project
    event_group.save()
    event.project = project
    event.event_group = event_group
    event.save()

    # Assign correct permissions so we get past the permission check
    user = project_user_api_client.user
    assign_perm(ProjectPermission.ADMIN.value, user, another_project)
    assign_perm(ProjectPermission.MANAGE_EVENT_GROUPS.value, user, another_project)
    assign_perm(ProjectPermission.MANAGE_EVENT_GROUPS.value, user, project)

    variables = {
        "input": {
            "id": to_global_id("EventGroupNode", event_group.id),
            "projectId": to_global_id("ProjectNode", another_project.id),
        }
    }

    executed = project_user_api_client.execute(
        UPDATE_EVENT_GROUP_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "The event group and its events must belong to the same project." in str(
        executed
    )


def test_update_event_project_mismatch(
    project_user_api_client, project, another_project, event_group, event
):
    """
    Test that updating an Event with an event group from a different project fails
    and returns a DATA_VALIDATION_ERROR.
    """
    event.project = project
    event.save()

    event_group.project = another_project
    event_group.save()

    user = project_user_api_client.user
    assign_perm(ProjectPermission.ADMIN.value, user, another_project)
    assign_perm(ProjectPermission.MANAGE_EVENT_GROUPS.value, user, another_project)
    assign_perm(ProjectPermission.MANAGE_EVENT_GROUPS.value, user, project)

    variables = {
        "input": {
            "id": to_global_id("EventNode", event.id),
            "eventGroupId": to_global_id("EventGroupNode", event_group.id),
        }
    }

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)


def test_add_event_model_validation_error_reraised_as_data_validation_error(
    project_user_api_client, project, monkeypatch
):
    """
    Test that a ValidationError raised during event creation (e.g. during model save)
    is caught and re-raised as a DataValidationError in GraphQL.
    """
    monkeypatch.setattr(
        Event.objects,
        "create_translatable_object",
        MagicMock(side_effect=ValidationError("Model save validation error")),
    )

    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = to_global_id("ProjectNode", project.id)

    executed = project_user_api_client.execute(ADD_EVENT_MUTATION, variables=variables)

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "Model save validation error" in str(executed)


ENROL_OCCURRENCE_WITH_SEATS_MUTATION = """
mutation EnrolOccurrenceWithSeats($input: EnrolOccurrenceMutationInput!) {
  enrolOccurrence(input: $input) {
    enrolment {
      extraChildrenCount
      extraGuardiansCount
      totalSeats
      occurrence {
        id
        seatCount
        remainingCapacity
      }
    }
  }
}
"""


def test_enrol_occurrence_standard_event_default_seats(
    guardian_api_client, child_with_user_guardian
):
    event = EventFactory(
        published_at=now(),
        participants_per_invite=Event.CHILD_AND_GUARDIAN,
        capacity_per_occurrence=10,
        project=child_with_user_guardian.project,
    )
    occurrence = OccurrenceFactory(
        event=event,
        time=now() + timedelta(days=14),
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
            }
        },
    )

    assert "errors" not in executed
    enrolment_data = executed["data"]["enrolOccurrence"]["enrolment"]
    assert enrolment_data["extraChildrenCount"] == 0
    assert enrolment_data["extraGuardiansCount"] == 0
    assert enrolment_data["totalSeats"] == 2
    assert enrolment_data["occurrence"]["seatCount"] == 2
    assert enrolment_data["occurrence"]["remainingCapacity"] == 8


def test_enrol_occurrence_family_event_with_extra_participants(
    guardian_api_client, child_with_user_guardian
):
    event = EventFactory(
        published_at=now(),
        participants_per_invite=Event.FAMILY,
        capacity_per_occurrence=10,
        project=child_with_user_guardian.project,
    )
    occurrence = OccurrenceFactory(
        event=event,
        time=now() + timedelta(days=14),
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
                "extraChildrenCount": 2,
                "extraGuardiansCount": 1,
            }
        },
    )

    assert "errors" not in executed
    enrolment_data = executed["data"]["enrolOccurrence"]["enrolment"]
    assert enrolment_data["extraChildrenCount"] == 2
    assert enrolment_data["extraGuardiansCount"] == 1
    assert enrolment_data["totalSeats"] == 5
    assert enrolment_data["occurrence"]["seatCount"] == 5
    assert enrolment_data["occurrence"]["remainingCapacity"] == 5


def test_enrol_occurrence_extra_participants_not_allowed_for_standard_event(
    guardian_api_client, child_with_user_guardian
):
    event = EventFactory(
        published_at=now(),
        participants_per_invite=Event.CHILD_AND_GUARDIAN,
        capacity_per_occurrence=10,
        project=child_with_user_guardian.project,
    )
    occurrence = OccurrenceFactory(
        event=event,
        time=now() + timedelta(days=14),
    )

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
                "extraChildrenCount": 1,
            }
        },
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "Extra children count exceeds limit (0)" in str(executed)


def test_enrol_occurrence_extra_participants_exceeds_max_limits(
    guardian_api_client, child_with_user_guardian
):
    event = EventFactory(
        published_at=now(),
        participants_per_invite=Event.FAMILY,
        capacity_per_occurrence=20,
        project=child_with_user_guardian.project,
    )
    occurrence = OccurrenceFactory(
        event=event,
        time=now() + timedelta(days=14),
    )

    # Exceeding extra children max (3)
    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
                "extraChildrenCount": 4,
            }
        },
    )
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)

    # Exceeding extra guardians max (1)
    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
                "extraGuardiansCount": 2,
            }
        },
    )
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)


def test_enrol_occurrence_exceeds_remaining_capacity(
    guardian_api_client, child_with_user_guardian
):
    event = EventFactory(
        published_at=now(),
        participants_per_invite=Event.FAMILY,
        capacity_per_occurrence=4,
        project=child_with_user_guardian.project,
    )
    occurrence = OccurrenceFactory(
        event=event,
        time=now() + timedelta(days=14),
    )

    # First child enrols standard (2 seats), remaining = 2
    EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=0,
        extra_guardians_count=0,
    )

    # Second child tries to enrol with 1 extra child (requested 3 seats > 2 remaining)
    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
                "extraChildrenCount": 1,
                "extraGuardiansCount": 0,
            }
        },
    )
    assert_match_error_code(executed, OCCURRENCE_IS_FULL_ERROR)


def test_unenrol_occurrence_restores_capacity(
    guardian_api_client, child_with_user_guardian
):
    event = EventFactory(
        published_at=now(),
        participants_per_invite=Event.FAMILY,
        capacity_per_occurrence=10,
        project=child_with_user_guardian.project,
    )
    occurrence = OccurrenceFactory(
        event=event,
        time=now() + timedelta(days=14),
    )

    # Enrol with 5 seats
    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_WITH_SEATS_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
                "extraChildrenCount": 2,
                "extraGuardiansCount": 1,
            }
        },
    )
    assert "errors" not in executed
    assert (
        executed["data"]["enrolOccurrence"]["enrolment"]["occurrence"]["seatCount"] == 5
    )
    assert (
        executed["data"]["enrolOccurrence"]["enrolment"]["occurrence"][
            "remainingCapacity"
        ]
        == 5
    )

    # Unenrol
    unenrol_executed = guardian_api_client.execute(
        UNENROL_OCCURRENCE_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
            }
        },
    )
    assert "errors" not in unenrol_executed

    # Verify occurrence seats restored
    occurrence.refresh_from_db()
    annotated = Occurrence.objects.with_reserved_seats().get(pk=occurrence.pk)
    assert annotated.reserved_seats == 0
    assert annotated.get_remaining_capacity() == 10


def test_add_external_event_without_end_time_rejected(project_user_api_client, project):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["ticketSystem"] = {
        "type": "TICKETMASTER",
        "url": "https://example.com",
    }
    variables["input"].pop("capacityPerOccurrence", None)
    executed = project_user_api_client.execute(
        ADD_TICKETMASTER_EVENT_MUTATION, variables=variables
    )
    assert executed.get("errors") is not None
    assert "ticket_system_end_time" in str(executed["errors"])


def test_add_occurrence_to_external_event_rejected(
    project_user_api_client,
):
    event = TicketmasterEventFactory()
    project_user_api_client.user.administered_projects = [event.project]
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["languageIds"] = get_language_ids("fin")
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(VenueFactory(project=event.project))
    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )
    assert executed.get("errors") is not None
    assert "Cannot add occurrences to an external ticket system event" in str(
        executed["errors"]
    )


def test_add_occurrence_clean_validation_error_converted_to_data_validation_error(
    project_user_api_client, event
):
    project_user_api_client.user.is_staff = True
    project_user_api_client.user.is_superuser = True
    system_venue = SystemVenueFactory()

    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["languageIds"] = get_language_ids("fin")
    variables["input"]["eventId"] = get_global_id(event)
    variables["input"]["venueId"] = get_global_id(system_venue)
    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )
    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "Internal events cannot use the system venue" in str(executed["errors"])


def test_add_occurrence_non_existent_event_rejected(project_user_api_client, venue):
    variables = deepcopy(ADD_OCCURRENCE_VARIABLES)
    variables["input"]["languageIds"] = get_language_ids("fin")
    variables["input"]["eventId"] = to_global_id("EventNode", 999999)
    variables["input"]["venueId"] = get_global_id(venue)
    executed = project_user_api_client.execute(
        ADD_OCCURRENCE_MUTATION, variables=variables
    )
    assert_match_error_code(executed, OBJECT_DOES_NOT_EXIST_ERROR)


def test_update_occurrence_external_event_venue_change_rejected(
    project_user_api_client,
):
    event = TicketmasterEventFactory()
    project_user_api_client.user.administered_projects = [event.project]
    occurrence = event.occurrences.first()
    other_venue = VenueFactory(project=event.project)

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION,
        variables={
            "input": {
                "id": get_global_id(occurrence),
                "venueId": get_global_id(other_venue),
            }
        },
    )
    assert executed.get("errors") is not None
    assert (
        "Cannot change the venue of an external ticket system event occurrence"
        in str(executed["errors"])
    )


def test_update_occurrence_internal_event_system_venue_rejected(
    project_user_api_client, occurrence
):
    system_venue = SystemVenueFactory()
    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION,
        variables={
            "input": {
                "id": get_global_id(occurrence),
                "venueId": get_global_id(system_venue),
            }
        },
    )
    assert executed.get("errors") is not None
    assert "Internal events cannot use the system venue" in str(executed["errors"])


def test_update_occurrence_external_event_capacity_override_rejected(
    project_user_api_client,
):
    event = TicketmasterEventFactory()
    project_user_api_client.user.administered_projects = [event.project]
    occurrence = event.occurrences.first()

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION,
        variables={
            "input": {
                "id": get_global_id(occurrence),
                "capacityOverride": 50,
            }
        },
    )
    assert executed.get("errors") is not None
    assert (
        "Cannot set capacity override on an external ticket system event occurrence"
        in str(executed["errors"])
    )


def test_delete_occurrence_external_event_rejected(
    project_user_api_client,
):
    event = TicketmasterEventFactory()
    project_user_api_client.user.administered_projects = [event.project]
    occurrence = event.occurrences.first()

    executed = project_user_api_client.execute(
        DELETE_OCCURRENCE_MUTATION,
        variables={"input": {"id": get_global_id(occurrence)}},
    )
    assert executed.get("errors") is not None
    assert "Cannot delete the occurrence of an external ticket system event" in str(
        executed["errors"]
    )


def test_enrol_occurrence_external_event_rejected(
    guardian_api_client, child_with_user_guardian
):
    event = TicketmasterEventFactory(project=child_with_user_guardian.project)
    system_venue = SystemVenueFactory()
    occurrence = OccurrenceFactory(event=event, venue=system_venue)

    executed = guardian_api_client.execute(
        ENROL_OCCURRENCE_MUTATION,
        variables={
            "input": {
                "occurrenceId": get_global_id(occurrence),
                "childId": get_global_id(child_with_user_guardian),
            }
        },
    )
    assert executed.get("errors") is not None
    assert "Direct enrolment is not supported for external ticket system events" in str(
        executed["errors"]
    )


def test_add_external_event_mutation_creates_single_occurrence(
    project_user_api_client, project
):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["ticketSystem"] = {
        "type": "TICKETMASTER",
        "url": "https://example.com/tickets",
        "endTime": "2025-10-10T12:00:00Z",
    }
    variables["input"].pop("capacityPerOccurrence", None)
    executed = project_user_api_client.execute(
        ADD_TICKETMASTER_EVENT_MUTATION, variables=variables
    )
    assert "errors" not in executed
    event = Event.objects.get(ticket_system_url="https://example.com/tickets")
    assert event.occurrences.count() == 1
    occ = event.occurrences.first()
    assert occ.venue.is_system is True
    assert occ.time.isoformat().startswith("2025-10-10T12:00:00")
    assert occ.ticket_system_url == "https://example.com/tickets"


def test_update_external_event_mutation_syncs_to_occurrence(
    project_user_api_client,
):
    event = TicketmasterEventFactory(
        ticket_system_url="https://example.com/old",
        ticket_system_end_time="2025-01-01T10:00:00Z",
    )
    project_user_api_client.user.administered_projects = [event.project]
    occ = event.occurrences.first()

    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)
    variables["input"]["ticketSystem"] = {
        "url": "https://example.com/new",
        "endTime": "2025-05-05T15:00:00Z",
    }
    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )
    assert "errors" not in executed
    occ.refresh_from_db()
    assert occ.time.isoformat().startswith("2025-05-05T15:00:00")
    assert occ.ticket_system_url == "https://example.com/new"


def test_update_occurrence_mutation_syncs_back_to_event(
    project_user_api_client,
):
    event = TicketmasterEventFactory(
        ticket_system_url="https://example.com/old",
        ticket_system_end_time="2025-01-01T10:00:00Z",
    )
    project_user_api_client.user.administered_projects = [event.project]
    occ = event.occurrences.first()

    executed = project_user_api_client.execute(
        UPDATE_OCCURRENCE_MUTATION,
        variables={
            "input": {
                "id": get_global_id(occ),
                "time": "2025-06-06T18:00:00Z",
                "ticketSystem": {"url": "https://example.com/from-occ"},
            }
        },
    )
    assert "errors" not in executed
    event.refresh_from_db()
    assert event.ticket_system_end_time.isoformat().startswith("2025-06-06T18:00:00")
    assert event.ticket_system_url == "https://example.com/from-occ"


def test_add_external_event_rejects_protocol_less_url(project_user_api_client, project):
    variables = deepcopy(ADD_EVENT_VARIABLES)
    variables["input"]["projectId"] = get_global_id(project)
    variables["input"]["ticketSystem"] = {
        "type": "TICKETMASTER",
        "url": "www.google.com",
        "endTime": "2025-10-10T12:00:00Z",
    }
    variables["input"].pop("capacityPerOccurrence", None)
    initial_count = Event.objects.count()

    executed = project_user_api_client.execute(
        ADD_TICKETMASTER_EVENT_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "https://" in str(executed["errors"])
    assert Event.objects.count() == initial_count


def test_update_external_event_rejects_protocol_less_url(project_user_api_client):
    event = TicketmasterEventFactory(
        ticket_system_url="https://example.com/old",
        ticket_system_end_time="2025-01-01T10:00:00Z",
    )
    project_user_api_client.user.administered_projects = [event.project]

    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)
    variables["input"]["ticketSystem"] = {
        "url": "www.google.com",
        "endTime": "2025-05-05T15:00:00Z",
    }

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "https://" in str(executed["errors"])
    event.refresh_from_db()
    assert event.ticket_system_url == "https://example.com/old"


def test_update_external_event_fixes_legacy_protocol_less_url(
    project_user_api_client,
):
    event = TicketmasterEventFactory(
        ticket_system_url="www.google.com",
        ticket_system_end_time="2025-01-01T10:00:00Z",
    )
    project_user_api_client.user.administered_projects = [event.project]
    occ = event.occurrences.first()

    variables = deepcopy(UPDATE_EVENT_VARIABLES)
    variables["input"]["id"] = get_global_id(event)
    variables["input"]["ticketSystem"] = {
        "url": "https://www.google.com",
        "endTime": "2025-05-05T15:00:00Z",
    }

    executed = project_user_api_client.execute(
        UPDATE_EVENT_MUTATION, variables=variables
    )

    assert "errors" not in executed
    event.refresh_from_db()
    occ.refresh_from_db()
    assert event.ticket_system_url == "https://www.google.com"
    assert occ.ticket_system_url == "https://www.google.com"


def test_publish_external_event_with_invalid_occurrence_url_returns_validation_error(
    publisher_api_client,
):
    occurrence = OccurrenceFactory(
        ticket_system_url="www.google.com",
        event__ticket_system=Event.TICKETMASTER,
    )

    event_variables = deepcopy(PUBLISH_EVENT_VARIABLES)
    event_variables["input"]["id"] = get_global_id(occurrence.event)
    executed = publisher_api_client.execute(
        PUBLISH_EVENT_MUTATION, variables=event_variables
    )

    assert_match_error_code(executed, DATA_VALIDATION_ERROR)
    assert "https://" in str(executed["errors"])
    occurrence.event.refresh_from_db()
    assert not occurrence.event.is_published()


def test_event_group_invitation_message_with_notification_template(
    guardian_api_client, child_with_user_guardian, future
):
    NotificationFileImporter().create_missing_notifications()

    event_group = EventGroupFactory(
        project=child_with_user_guardian.project,
        published_at=now(),
        description="Kevään 2026 kummitapahtumat ovat täällä!",
    )
    event = EventFactory(
        project=child_with_user_guardian.project,
        event_group=event_group,
        published_at=now(),
    )
    OccurrenceFactory(event=event, time=future)

    # Default (TEXT) format via eventGroup query
    executed = guardian_api_client.execute(
        EVENT_GROUP_INVITATION_MESSAGE_QUERY,
        variables={"id": get_global_id(event_group)},
    )
    assert "errors" not in executed
    invitation_message = executed["data"]["eventGroup"]["invitationMessage"]
    assert invitation_message is not None
    assert all(
        expected in invitation_message
        for expected in (
            "Hei Helsingin kulttuurilapsi!",
            "Kevään 2026 kummitapahtumat ovat täällä!",
        )
    )
    assert all(
        excluded not in invitation_message
        for excluded in (
            "Peruuta viestien tilaus",
            "Tutustu tapahtumiin ja ilmoittaudu mukaan:",
            "kulttuurilapset.hel.fi",
            "kulttuurilapset@hel.fi",
            "<h1>",
            "<p>",
            "<a ",
        )
    )

    # Explicit HTML format
    executed_html = guardian_api_client.execute(
        EVENT_GROUP_INVITATION_MESSAGE_WITH_FORMAT_QUERY,
        variables={"id": get_global_id(event_group), "format": "HTML"},
    )
    assert "errors" not in executed_html
    html_message = executed_html["data"]["eventGroup"]["invitationMessage"]
    dummy_event_group_url = dummy_context.get(NotificationType.EVENT_GROUP_PUBLISHED)[
        "event_group_url"
    ]
    assert "<h1>Hei Helsingin kulttuurilapsi!</h1>" in html_message
    assert "Kevään 2026 kummitapahtumat ovat täällä!" in html_message
    assert all(
        excluded not in html_message
        for excluded in (
            "Peruuta viestien tilaus",
            "Tutustu tapahtumiin ja ilmoittaudu mukaan:",
            dummy_event_group_url,
            "<a ",
            "<address>",
            "kulttuurilapset.hel.fi",
            "kulttuurilapset@hel.fi",
        )
    )

    # Via child.upcomingEventsAndEventGroups union
    executed_child = guardian_api_client.execute(
        CHILD_UPCOMING_EVENT_GROUP_INVITATION_MESSAGE_QUERY,
        variables={"id": get_global_id(child_with_user_guardian)},
    )
    assert "errors" not in executed_child
    edges = executed_child["data"]["child"]["upcomingEventsAndEventGroups"]["edges"]
    assert len(edges) == 1
    assert edges[0]["node"]["invitationMessage"] == invitation_message


@pytest.mark.parametrize(
    "accept_language,expected_greeting,expected_description,excluded_unsubscribe",
    [
        (
            "fi",
            "Hei Helsingin kulttuurilapsi!",
            "Suomenkielinen kutsukuvaus",
            "Peruuta viestien tilaus",
        ),
        (
            "sv",
            "Hej Helsingfors kulturbarn!",
            "Svenskspråkig inbjudningsbeskrivning",
            "Avsluta prenumerationen",
        ),
        (
            "en",
            "Hello Helsinki Culture Kid!",
            "English invitation description",
            "Unsubscribe",
        ),
    ],
)
def test_event_group_invitation_message_follows_accept_language_header(
    client,
    guardian_api_client,
    project,
    accept_language,
    expected_greeting,
    expected_description,
    excluded_unsubscribe,
):
    NotificationFileImporter().create_missing_notifications()

    event_group = EventGroupFactory(project=project, published_at=now())
    for lang_code, desc in (
        ("fi", "Suomenkielinen kutsukuvaus"),
        ("sv", "Svenskspråkig inbjudningsbeskrivning"),
        ("en", "English invitation description"),
    ):
        with switch_language(event_group, lang_code):
            event_group.description = desc
            event_group.save()

    client.force_login(guardian_api_client.user)
    response = client.post(
        "/graphql",
        {
            "query": EVENT_GROUP_INVITATION_MESSAGE_QUERY,
            "variables": {"id": get_global_id(event_group)},
        },
        content_type="application/json",
        headers={"Accept-Language": accept_language},
    )

    data = response.json()
    assert "errors" not in data
    invitation_message = data["data"]["eventGroup"]["invitationMessage"]
    assert expected_greeting in invitation_message
    assert expected_description in invitation_message
    assert excluded_unsubscribe not in invitation_message
    assert "kulttuurilapset.hel.fi" not in invitation_message
    assert "kulttuurilapset@hel.fi" not in invitation_message
    assert "<p>" not in invitation_message


def test_event_group_invitation_message_fallback_without_notification_template(
    guardian_api_client, project
):
    event_group_with_desc = EventGroupFactory(
        project=project,
        published_at=now(),
        description="Fallback description text",
    )
    executed = guardian_api_client.execute(
        EVENT_GROUP_INVITATION_MESSAGE_QUERY,
        variables={"id": get_global_id(event_group_with_desc)},
    )
    assert "errors" not in executed
    assert (
        executed["data"]["eventGroup"]["invitationMessage"]
        == "Fallback description text"
    )

    event_group_empty = EventGroupFactory(
        project=project,
        published_at=now(),
        description="",
    )
    executed_empty = guardian_api_client.execute(
        EVENT_GROUP_INVITATION_MESSAGE_QUERY,
        variables={"id": get_global_id(event_group_empty)},
    )
    assert "errors" not in executed_empty
    assert executed_empty["data"]["eventGroup"]["invitationMessage"] is None


def test_event_group_invitation_message_omits_dummy_event_group_url(
    guardian_api_client, project
):
    NotificationTemplate.objects.language("fi").create(
        type=NotificationType.EVENT_GROUP_PUBLISHED,
        subject="Subject",
        body_html='<p><a href="{{ event_group_url }}">Sign up</a></p>',
        body_text="{{ event_group_url }}",
    )
    event_group = EventGroupFactory(
        project=project,
        published_at=now(),
        description="Fallback description",
    )
    executed = guardian_api_client.execute(
        EVENT_GROUP_INVITATION_MESSAGE_WITH_FORMAT_QUERY,
        variables={"id": get_global_id(event_group), "format": "HTML"},
    )
    assert "errors" not in executed
    assert executed["data"]["eventGroup"]["invitationMessage"] == "Fallback description"


@pytest.mark.parametrize(
    "notification_type",
    [NotificationType.EVENT_GROUP_PUBLISHED, NotificationType.EVENT_PUBLISHED],
)
@pytest.mark.parametrize(
    "language_code,expected_unsubscribe",
    [
        ("fi", "Peruuta viestien tilaus"),
        ("sv", "Avsluta prenumerationen"),
        ("en", "Unsubscribe"),
    ],
)
def test_published_templates_respect_is_sending_email_flag(
    notification_type, language_code, expected_unsubscribe
):
    NotificationFileImporter().create_missing_notifications()
    template = NotificationTemplate.objects.get(type=notification_type)
    base_context = dummy_context.get(notification_type)

    # When sending email (is_sending_email=True), footer address & unsubscribe are included
    rendered_email = render_notification_template(
        template,
        context={**base_context, "is_sending_email": True},
        language_code=language_code,
    )
    assert "<address>" in rendered_email.body_html
    assert "kulttuurilapset.hel.fi" in rendered_email.body_html
    assert "kulttuurilapset@hel.fi" in rendered_email.body_text
    assert expected_unsubscribe in rendered_email.body_html
    assert expected_unsubscribe in rendered_email.body_text

    # When not sending email (is_sending_email=False), footer address & unsubscribe are omitted
    rendered_ui = render_notification_template(
        template,
        context={**base_context, "is_sending_email": False},
        language_code=language_code,
    )
    assert "<address>" not in rendered_ui.body_html
    assert "kulttuurilapset.hel.fi" not in rendered_ui.body_html
    assert "kulttuurilapset.hel.fi" not in rendered_ui.body_text
    assert "kulttuurilapset@hel.fi" not in rendered_ui.body_text
    assert expected_unsubscribe not in rendered_ui.body_html
    assert expected_unsubscribe not in rendered_ui.body_text
