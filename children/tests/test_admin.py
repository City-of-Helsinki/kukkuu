import pytest
from django.contrib.admin.utils import quote
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from children.factories import ChildWithGuardianFactory, RelationshipFactory
from events.factories import (
    EnrolmentFactory,
    EventFactory,
    OccurrenceFactory,
    TicketSystemPasswordFactory,
)
from languages.models import Language
from subscriptions.factories import FreeSpotNotificationSubscriptionFactory
from users.factories import GuardianFactory


@pytest.mark.django_db
def test_child_admin_change_view_query_count_scales_o1(admin_client, languages):
    child = ChildWithGuardianFactory()
    event = EventFactory(project=child.project)
    occ1 = OccurrenceFactory(event=event)
    occ2 = OccurrenceFactory(event=event)
    EnrolmentFactory(child=child, occurrence=occ1)
    FreeSpotNotificationSubscriptionFactory(child=child, occurrence=occ2)
    TicketSystemPasswordFactory(child=child, event=EventFactory(project=child.project))
    home_lang = Language.objects.filter(can_be_spoken_at_home=True).first()
    child.languages_spoken_at_home.add(home_lang)

    url = reverse("admin:children_child_change", args=[quote(child.pk)])
    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Add unrelated Occurrences, Guardians, Events, and extra read-only inline rows
    OccurrenceFactory.create_batch(5, event=event)
    GuardianFactory.create_batch(5)
    EventFactory.create_batch(3, project=child.project)
    for _ in range(3):
        RelationshipFactory(child=child, guardian=GuardianFactory())
        TicketSystemPasswordFactory(
            child=child, event=EventFactory(project=child.project)
        )

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)
