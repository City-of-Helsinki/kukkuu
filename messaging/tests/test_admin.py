import pytest
from django.contrib.admin.utils import quote
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from events.factories import EventFactory, OccurrenceFactory
from messaging.factories import MessageFactory
from projects.factories import ProjectFactory


def _select_queries(queries):
    return [q for q in queries if q["sql"].lstrip().upper().startswith("SELECT")]


@pytest.mark.django_db
def test_message_admin_change_view_queries_scale_o1(admin_client):
    project = ProjectFactory()
    event = EventFactory(project=project)
    occ = OccurrenceFactory(event=event)
    message = MessageFactory(
        project=project,
        event=event,
        sent_at=timezone.now(),
        recipient_count=10,
    )
    message.occurrences.add(occ)
    url = reverse("admin:messaging_message_change", args=[quote(message.pk)])

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Add unrelated Events and Occurrences
    for _ in range(4):
        other_event = EventFactory(project=project)
        OccurrenceFactory.create_batch(2, event=other_event)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)


@pytest.mark.django_db
def test_message_admin_changelist_select_queries_scale_o1(admin_client):
    project = ProjectFactory()
    now = timezone.now()
    MessageFactory(project=project, sent_at=now, recipient_count=5)
    url = reverse("admin:messaging_message_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    MessageFactory.create_batch(5, project=project, sent_at=now, recipient_count=5)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(_select_queries(scaled)) == len(_select_queries(baseline))
