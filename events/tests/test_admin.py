from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.admin import helpers
from django.contrib.admin.sites import AdminSite
from django.contrib.admin.utils import quote
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from events.admin import (
    EventAdmin,
    EventGroupAdmin,
    EventGroupForm,
    OccurrenceAdmin,
    OccurrencesInline,
)
from events.factories import (
    EnrolmentFactory,
    EventFactory,
    EventGroupFactory,
    OccurrenceFactory,
    TicketmasterEventFactory,
)
from events.models import (
    Event,
    EventGroup,
    EventThemePath,
    Occurrence,
    OccurrenceAccessibility,
)
from kukkuu.consts import DATA_VALIDATION_ERROR
from languages.models import Language
from projects.factories import ProjectFactory
from tags.factories import AccessibilityFactory, ThemePathFactory
from tags.models import Accessibility, ThemePath
from users.factories import UserFactory

PUBLISH_TEMPLATE = "admin/events/publish_with_registration_opens_at.html"


class MockRequest:
    pass


@pytest.fixture
def mock_event_notifications():
    with mock.patch.object(
        Event, "_send_event_notifications_to_guardians_in_background"
    ) as mocked:
        yield mocked


@pytest.fixture
def mock_event_group_notifications():
    with mock.patch.object(
        EventGroup, "_send_event_group_notifications_to_guardians_in_background"
    ) as mocked:
        yield mocked


@pytest.mark.django_db
def test_event_group_form_valid_when_events_in_same_project():
    project = ProjectFactory(year=3000)
    event1 = EventFactory(project=project)
    event2 = EventFactory(project=project)

    form_data = {
        "project": project.id,
        "name_fi": "Testiryhmä",
        "events": [event1.id, event2.id],
    }
    form = EventGroupForm(data=form_data)
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_event_group_form_invalid_when_events_in_different_project():
    project1 = ProjectFactory(year=3001)
    project2 = ProjectFactory(year=3002)
    event1 = EventFactory(project=project1)
    event2 = EventFactory(project=project2)

    form_data = {
        "project": project1.id,
        "name_fi": "Testiryhmä",
        "events": [event1.id, event2.id],
    }
    form = EventGroupForm(data=form_data)
    assert not form.is_valid()
    assert "events" in form.errors
    expected_error = _(
        "The event group and its events must belong to the same project."
    )
    assert expected_error in form.errors["events"]
    assert any(
        error.code == DATA_VALIDATION_ERROR for error in form.errors.as_data()["events"]
    )


@pytest.mark.django_db
def test_event_group_form_valid_without_events():
    project = ProjectFactory(year=3003)
    form_data = {
        "project": project.id,
        "name_fi": "Testiryhmä",
        "events": [],
    }
    form = EventGroupForm(data=form_data)
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_event_group_form_update_mismatched_project():
    project1 = ProjectFactory(year=3004)
    project2 = ProjectFactory(year=3005)
    event_group = EventGroupFactory(project=project1)
    event = EventFactory(project=project1, event_group=event_group)

    # Change the project to project2 while keeping event from project1
    form_data = {
        "project": project2.id,
        "name_fi": "Päivitetty ryhmä",
        "events": [event.id],
    }
    form = EventGroupForm(data=form_data, instance=event_group)
    assert not form.is_valid()
    assert "events" in form.errors
    expected_error = _(
        "The event group and its events must belong to the same project."
    )
    assert expected_error in form.errors["events"]


@pytest.mark.django_db
def test_event_group_admin_save_model_flow():
    project = ProjectFactory(year=3006)
    event1 = EventFactory(project=project)
    event2 = EventFactory(project=project)

    form_data = {
        "project": project.id,
        "name_fi": "Admin ryhmä",
        "events": [event1.id, event2.id],
    }
    form = EventGroupForm(data=form_data)
    assert form.is_valid()

    admin = EventGroupAdmin(model=form.Meta.model, admin_site=AdminSite())
    obj = form.save(commit=False)
    admin.save_model(request=MockRequest(), obj=obj, form=form, change=False)

    assert obj.pk is not None
    assert set(obj.events.all()) == {event1, event2}


def _registration_opens_at_form_fields(registration_opens_at) -> dict:
    """
    Build the admin form POST fields for a `registration_opens_at` datetime.

    The admin renders a DateTimeField as a split date/time widget, so the
    value cannot be posted as a single field: it has to be sent as the
    `_0` (date) and `_1` (time) sub-fields, in the current time zone, which
    is what the admin form interprets them in.
    """
    local_registration_opens_at = timezone.localtime(registration_opens_at)
    return {
        "registration_opens_at_0": local_registration_opens_at.strftime("%Y-%m-%d"),
        "registration_opens_at_1": local_registration_opens_at.strftime("%H:%M:%S"),
    }


def _post_admin_publish_action(
    client, objs: list[Event] | list[EventGroup], registration_opens_at=None
):
    """
    Post the "publish" admin action for the given same type objects to their changelist

    Without `registration_opens_at` admin responds with the intermediate page
    asking for it. With it, the data is submitted (`apply`).
    """
    model = type(objs[0])
    assert all(isinstance(obj, model) for obj in objs)
    data = {
        "action": "publish",
        helpers.ACTION_CHECKBOX_NAME: [obj.pk for obj in objs],
    }
    if registration_opens_at:
        data["apply"] = "1"
        data.update(_registration_opens_at_form_fields(registration_opens_at))
    return client.post(
        reverse(f"admin:events_{model._meta.model_name}_changelist"), data
    )


def _assert_publish_intermediate_page(response, objs):
    """
    Assert that the response is the intermediate page of the "publish" action
    (i.e. nothing was published yet) listing exactly the given objects.
    """
    assert response.status_code == 200
    assert PUBLISH_TEMPLATE in (t.name for t in response.templates)
    assert list(response.context["queryset"]) == list(objs)


@pytest.mark.django_db
def test_event_admin_change_form_can_edit_registration_opens_at(admin_client, past):
    """Django admin can correct the registration opening time of a published
    event, even into the past.
    """
    event = EventFactory(published_at=past, registration_opens_at=now())

    response = admin_client.post(
        reverse("admin:events_event_change", args=[event.pk]),
        {
            "project": event.project.pk,
            "organisation": event.organisation.pk,
            "name": event.name,
            "short_description": event.short_description,
            "description": event.description,
            "capacity_per_occurrence": 10,
            "participants_per_invite": event.participants_per_invite,
            "ready_for_event_group_publishing": "on",  # browser's post for check box
            "ticket_system": Event.INTERNAL,
            **_registration_opens_at_form_fields(past),
            "occurrences-TOTAL_FORMS": "0",
            "occurrences-INITIAL_FORMS": "0",
            "eventthemepath_set-TOTAL_FORMS": "0",
            "eventthemepath_set-INITIAL_FORMS": "0",
        },
    )

    assert response.status_code == 302  # 302 = saved, 200 = form errors
    event.refresh_from_db()
    assert event.registration_opens_at == past
    assert event.published_at == past


@pytest.mark.django_db
def test_event_admin_change_form_can_edit_theme_paths(admin_client):
    first, second = ThemePathFactory.create_batch(2)
    event = EventFactory(theme_paths=[first])
    url = reverse("admin:events_event_change", args=[event.pk])
    data = {
        "project": event.project.pk,
        "organisation": event.organisation.pk,
        "name": event.name,
        "short_description": event.short_description,
        "description": event.description,
        "capacity_per_occurrence": 10,
        "participants_per_invite": event.participants_per_invite,
        "ready_for_event_group_publishing": "on",
        "ticket_system": Event.INTERNAL,
        "occurrences-TOTAL_FORMS": "0",
        "occurrences-INITIAL_FORMS": "0",
    }
    first_row = EventThemePath.objects.get(event=event)
    assert list(event.theme_paths.all()) == [first]

    response = admin_client.post(
        url,
        {
            **data,
            "eventthemepath_set-TOTAL_FORMS": "2",
            "eventthemepath_set-INITIAL_FORMS": "1",
            # Delete existing theme path:
            "eventthemepath_set-0-id": first_row.pk,
            "eventthemepath_set-0-event": event.pk,
            "eventthemepath_set-0-theme_path": first.pk,
            "eventthemepath_set-0-DELETE": "on",
            # Add new theme path:
            "eventthemepath_set-1-event": event.pk,
            "eventthemepath_set-1-theme_path": second.pk,
        },
    )
    assert response.status_code == 302
    assert list(event.theme_paths.all()) == [second]

    second_row = EventThemePath.objects.get(event=event)
    response = admin_client.post(
        url,
        {
            **data,
            "eventthemepath_set-TOTAL_FORMS": "1",
            "eventthemepath_set-INITIAL_FORMS": "1",
            # Delete existing theme path:
            "eventthemepath_set-0-id": second_row.pk,
            "eventthemepath_set-0-event": event.pk,
            "eventthemepath_set-0-theme_path": second.pk,
            "eventthemepath_set-0-DELETE": "on",
        },
    )
    assert response.status_code == 302
    assert event.theme_paths.count() == 0


@pytest.mark.django_db
def test_event_admin_change_form_shows_current_theme_paths_and_offers_all(
    admin_client,
):
    selected = ThemePathFactory()
    other = ThemePathFactory()
    event = EventFactory(theme_paths=[selected])

    response = admin_client.get(reverse("admin:events_event_change", args=[event.pk]))

    formsets = {
        inline.formset.prefix: inline.formset
        for inline in response.context["inline_admin_formsets"]
    }
    formset = formsets["eventthemepath_set"]
    assert [form.instance.theme_path for form in formset.initial_forms] == [selected]
    offered = formset.empty_form.fields["theme_path"].queryset
    assert list(offered) == list(ThemePath.objects.all())
    assert other in offered
    assert offered.count() >= 2  # At least selected and other


def _event_form_data(event):
    return {
        "project": event.project.pk,
        "organisation": event.organisation.pk,
        "name": event.name,
        "short_description": event.short_description,
        "description": event.description,
        "capacity_per_occurrence": event.capacity_per_occurrence,
        "participants_per_invite": event.participants_per_invite,
        "ready_for_event_group_publishing": "on",
        "ticket_system": event.ticket_system,
    }


@pytest.mark.django_db
def test_event_admin_change_permission_allows_editing_theme_paths(client):
    first, second = ThemePathFactory.create_batch(2)
    event = EventFactory(theme_paths=[first])
    row = EventThemePath.objects.get(event=event)
    user = UserFactory(is_staff=True)
    user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="events", codename="change_event"
        )
    )
    client.force_login(user)

    response = client.post(
        reverse("admin:events_event_change", args=[event.pk]),
        {
            **_event_form_data(event),
            "eventthemepath_set-TOTAL_FORMS": "2",
            "eventthemepath_set-INITIAL_FORMS": "1",
            # Delete existing theme path:
            "eventthemepath_set-0-id": row.pk,
            "eventthemepath_set-0-event": event.pk,
            "eventthemepath_set-0-theme_path": first.pk,
            "eventthemepath_set-0-DELETE": "on",
            # Add new theme path:
            "eventthemepath_set-1-event": event.pk,
            "eventthemepath_set-1-theme_path": second.pk,
        },
    )

    assert response.status_code == 302
    assert list(event.theme_paths.all()) == [second]


@pytest.mark.django_db
def test_event_admin_view_permission_allows_viewing_theme_paths(client):
    theme_path = ThemePathFactory()
    event = EventFactory(theme_paths=[theme_path])
    user = UserFactory(is_staff=True)
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="events", codename="view_event")
    )
    client.force_login(user)

    response = client.get(reverse("admin:events_event_change", args=[event.pk]))

    inlines = {
        inline.formset.prefix: inline
        for inline in response.context["inline_admin_formsets"]
    }
    inline = inlines["eventthemepath_set"]
    assert [form.instance.theme_path for form in inline.formset.initial_forms] == [
        theme_path
    ]
    assert not inline.has_add_permission
    assert not inline.has_change_permission
    assert not inline.has_delete_permission


@pytest.mark.django_db
def test_event_admin_add_permission_allows_adding_theme_paths(client):
    user = UserFactory(is_staff=True)
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="events", codename="add_event")
    )
    client.force_login(user)

    response = client.get(reverse("admin:events_event_add"))

    prefixes = [i.formset.prefix for i in response.context["inline_admin_formsets"]]
    assert "eventthemepath_set" in prefixes


@pytest.mark.django_db
def test_event_admin_can_be_filtered_by_theme_path(admin_client):
    a, b, c = ThemePathFactory.create_batch(3)
    event_with_a_b = EventFactory(theme_paths=[a, b])
    event_with_c = EventFactory(theme_paths=[c])
    url = reverse("admin:events_event_changelist")

    def filtered_events(theme_path):
        response = admin_client.get(url, {"theme_paths__slug__exact": theme_path.pk})
        return list(response.context["cl"].result_list)

    assert filtered_events(a) == [event_with_a_b]
    assert filtered_events(b) == [event_with_a_b]
    assert filtered_events(c) == [event_with_c]


@pytest.mark.django_db
def test_theme_path_admin_delete_is_refused_when_used_by_events(admin_client):
    theme_path = ThemePathFactory()
    event = EventFactory(theme_paths=[theme_path])
    url = reverse("admin:tags_themepath_delete", args=[quote(theme_path.pk)])

    response = admin_client.get(url)

    assert len(response.context["protected"]) == 1
    assert str(event) in response.context["protected"][0]

    response = admin_client.post(url, {"post": "yes"})

    assert response.status_code == 200
    assert ThemePath.objects.filter(pk=theme_path.pk).exists()
    assert list(event.theme_paths.all()) == [theme_path]


@pytest.mark.django_db
def test_theme_path_admin_bulk_delete_is_refused_when_used_by_events(admin_client):
    unused, used = ThemePathFactory.create_batch(2)
    EventFactory(theme_paths=[used])

    response = admin_client.post(
        reverse("admin:tags_themepath_changelist"),
        {
            "action": "delete_selected",
            helpers.ACTION_CHECKBOX_NAME: [unused.pk, used.pk],
            "post": "yes",
        },
    )

    assert response.status_code == 200
    assert ThemePath.objects.filter(pk__in=[unused.pk, used.pk]).count() == 2


@pytest.mark.django_db
def test_accessibility_admin_delete_is_refused_when_used_by_occurrences(admin_client):
    accessibility = AccessibilityFactory()
    occurrence = OccurrenceFactory(accessibilities=[accessibility])
    url = reverse("admin:tags_accessibility_delete", args=[quote(accessibility.pk)])

    response = admin_client.get(url)

    assert len(response.context["protected"]) == 1
    assert f"({occurrence.pk})" in response.context["protected"][0]

    response = admin_client.post(url, {"post": "yes"})

    assert response.status_code == 200
    assert Accessibility.objects.filter(pk=accessibility.pk).exists()
    assert list(occurrence.accessibilities.all()) == [accessibility]


@pytest.mark.django_db
def test_accessibility_admin_bulk_delete_is_refused_when_used_by_occurrences(
    admin_client,
):
    unused, used = AccessibilityFactory.create_batch(2)
    OccurrenceFactory(accessibilities=[used])

    response = admin_client.post(
        reverse("admin:tags_accessibility_changelist"),
        {
            "action": "delete_selected",
            helpers.ACTION_CHECKBOX_NAME: [unused.pk, used.pk],
            "post": "yes",
        },
    )

    assert response.status_code == 200
    assert Accessibility.objects.filter(pk__in=[unused.pk, used.pk]).count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "obj_factory",
    [EventFactory, EventGroupFactory],
    ids=["event", "event_group"],
)
def test_admin_publish_action_asks_registration_opens_at(admin_client, obj_factory):
    """
    Test that Django admin "publish" action goes to an intermediate page
    asking for the registration opening time first instead of publishing
    the events or event groups.
    """
    objs = obj_factory.create_batch(2)

    response = _post_admin_publish_action(admin_client, objs)

    _assert_publish_intermediate_page(response, objs)
    for obj in objs:
        obj.refresh_from_db()
        assert not obj.is_published()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "obj_factory", [EventFactory, EventGroupFactory], ids=["event", "event_group"]
)
def test_admin_publish_action_rejects_past_registration_opens_at(
    admin_client, obj_factory
):
    obj = obj_factory()

    response = _post_admin_publish_action(
        admin_client, [obj], registration_opens_at=now() - timedelta(seconds=1)
    )

    _assert_publish_intermediate_page(response, [obj])
    assert response.context["form"].errors["registration_opens_at"]
    obj.refresh_from_db()
    assert not obj.is_published()


@pytest.mark.django_db
def test_event_admin_publish_action(
    admin_client, past, future, mock_event_notifications
):
    """The event action publishes the selected events, also already published ones
    and group members, and leaves the other events unchanged.
    """
    unpublished_event = EventFactory()
    published_group_event = EventFactory(
        event_group=EventGroupFactory(published_at=past),
        published_at=past,
        registration_opens_at=past,
    )
    not_selected_group_event = EventFactory(
        event_group=published_group_event.event_group,
        published_at=past,
        registration_opens_at=past,
    )

    events_to_publish = [unpublished_event, published_group_event]
    response = _post_admin_publish_action(
        admin_client, events_to_publish, registration_opens_at=future
    )

    assert response.status_code == 302
    for event in events_to_publish:
        event.refresh_from_db()
        assert event.published_at == now()
        assert event.registration_opens_at == future
    not_selected_group_event.refresh_from_db()
    assert not_selected_group_event.published_at == past
    assert not_selected_group_event.registration_opens_at == past
    assert mock_event_notifications.call_count == len(events_to_publish)


@pytest.mark.django_db
def test_event_group_admin_publish_action(
    admin_client, past, future, mock_event_group_notifications
):
    """The event group action sets the registration opening time only to the
    unpublished events of the event groups.
    """
    new_event_group = EventGroupFactory()
    new_group_event = EventFactory(event_group=new_event_group)
    published_event_group = EventGroupFactory(published_at=past)
    published_event = EventFactory(
        event_group=published_event_group,
        published_at=past,
        registration_opens_at=past,
    )
    unpublished_event = EventFactory(event_group=published_event_group)

    event_groups_to_publish = [new_event_group, published_event_group]
    response = _post_admin_publish_action(
        admin_client, event_groups_to_publish, registration_opens_at=future
    )

    assert response.status_code == 302
    for event in new_group_event, unpublished_event:
        event.refresh_from_db()
        assert event.published_at == now()
        assert event.registration_opens_at == future
    published_event.refresh_from_db()
    assert published_event.published_at == past
    assert published_event.registration_opens_at == past
    assert mock_event_group_notifications.call_count == len(event_groups_to_publish)


@pytest.mark.django_db
def test_event_group_admin_publish_action_rejects_republish_without_unpublished_events(
    admin_client, past, future, mock_event_group_notifications
):
    event_group = EventGroupFactory(published_at=past)
    event = EventFactory(
        event_group=event_group, published_at=past, registration_opens_at=past
    )

    response = _post_admin_publish_action(
        admin_client, [event_group], registration_opens_at=future
    )

    assert response.status_code == 302
    event_group.refresh_from_db()
    event.refresh_from_db()
    assert event_group.published_at == past
    assert event.registration_opens_at == past
    mock_event_group_notifications.assert_not_called()
    response = admin_client.get(response.url)
    assert "Event group is already published." in response.content.decode()


@pytest.mark.django_db
def test_occurrence_admin_get_queryset_annotates_reserved_seats(rf):
    occurrence = OccurrenceFactory(capacity_override=10)
    EnrolmentFactory(
        occurrence=occurrence,
        extra_children_count=1,
        extra_guardians_count=0,
    )

    site = AdminSite()
    admin_instance = OccurrenceAdmin(Occurrence, site)
    request = rf.get("/admin/events/occurrence/")
    qs = admin_instance.get_queryset(request)
    obj = qs.get(pk=occurrence.pk)

    assert hasattr(obj, "reserved_seats")
    assert obj.reserved_seats == 3
    assert admin_instance.get_enrolments(obj) == "3 / 10"


def _occurrence_form_data(occurrence):
    time = timezone.localtime(occurrence.time)
    language_rows = list(occurrence.occurrencelanguage_set.all())
    language_data = {
        "occurrencelanguage_set-TOTAL_FORMS": str(len(language_rows)),
        "occurrencelanguage_set-INITIAL_FORMS": str(len(language_rows)),
    }
    for index, row in enumerate(language_rows):
        language_data[f"occurrencelanguage_set-{index}-id"] = row.pk
        language_data[f"occurrencelanguage_set-{index}-occurrence"] = occurrence.pk
        language_data[f"occurrencelanguage_set-{index}-language"] = row.language_id
    return {
        "time_0": time.strftime("%Y-%m-%d"),
        "time_1": time.strftime("%H:%M:%S"),
        "event": occurrence.event.pk,
        "venue": occurrence.venue.pk,
        **language_data,
        "enrolments-TOTAL_FORMS": "0",
        "enrolments-INITIAL_FORMS": "0",
        "free_spot_notification_subscriptions-TOTAL_FORMS": "0",
        "free_spot_notification_subscriptions-INITIAL_FORMS": "0",
    }


@pytest.mark.django_db
def test_occurrence_admin_change_form_can_edit_accessibilities(admin_client):
    first, second = AccessibilityFactory.create_batch(2)
    occurrence = OccurrenceFactory(accessibilities=[first])
    url = reverse("admin:events_occurrence_change", args=[occurrence.pk])
    data = _occurrence_form_data(occurrence)
    first_row = OccurrenceAccessibility.objects.get(occurrence=occurrence)

    response = admin_client.post(
        url,
        {
            **data,
            "occurrenceaccessibility_set-TOTAL_FORMS": "2",
            "occurrenceaccessibility_set-INITIAL_FORMS": "1",
            # Delete existing accessibility:
            "occurrenceaccessibility_set-0-id": first_row.pk,
            "occurrenceaccessibility_set-0-occurrence": occurrence.pk,
            "occurrenceaccessibility_set-0-accessibility": first.pk,
            "occurrenceaccessibility_set-0-DELETE": "on",
            # Add new accessibility:
            "occurrenceaccessibility_set-1-occurrence": occurrence.pk,
            "occurrenceaccessibility_set-1-accessibility": second.pk,
        },
    )

    assert response.status_code == 302
    assert list(occurrence.accessibilities.all()) == [second]


@pytest.mark.django_db
def test_occurrence_admin_change_form_rejects_deleting_the_only_language(admin_client):
    occurrence = OccurrenceFactory()
    language = occurrence.languages.get()
    data = _occurrence_form_data(occurrence)

    response = admin_client.post(
        reverse("admin:events_occurrence_change", args=[occurrence.pk]),
        {
            **data,
            "occurrenceaccessibility_set-TOTAL_FORMS": "0",
            "occurrenceaccessibility_set-INITIAL_FORMS": "0",
            "occurrencelanguage_set-0-DELETE": "on",
        },
    )

    assert response.status_code == 200
    language_formset = response.context["inline_admin_formsets"][0].formset
    assert list(language_formset.non_form_errors()) == [
        "At least one occurrence language is required."
    ]
    assert list(occurrence.languages.all()) == [language]


@pytest.mark.django_db
def test_occurrence_admin_change_form_can_replace_the_only_language(admin_client):
    occurrence = OccurrenceFactory()
    swedish = Language.objects.get(alpha_3_code="swe")
    data = _occurrence_form_data(occurrence)

    response = admin_client.post(
        reverse("admin:events_occurrence_change", args=[occurrence.pk]),
        {
            **data,
            "occurrenceaccessibility_set-TOTAL_FORMS": "0",
            "occurrenceaccessibility_set-INITIAL_FORMS": "0",
            "occurrencelanguage_set-TOTAL_FORMS": "2",
            # Delete existing language:
            "occurrencelanguage_set-0-DELETE": "on",
            # Add new language:
            "occurrencelanguage_set-1-occurrence": occurrence.pk,
            "occurrencelanguage_set-1-language": swedish.pk,
        },
    )

    assert response.status_code == 302
    assert list(occurrence.languages.all()) == [swedish]


@pytest.mark.django_db
def test_occurrence_admin_change_permission_allows_editing_accessibilities(client):
    first, second = AccessibilityFactory.create_batch(2)
    occurrence = OccurrenceFactory(accessibilities=[first])
    row = OccurrenceAccessibility.objects.get(occurrence=occurrence)
    user = UserFactory(is_staff=True)
    user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="events", codename="change_occurrence"
        )
    )
    client.force_login(user)

    response = client.post(
        reverse("admin:events_occurrence_change", args=[occurrence.pk]),
        {
            **_occurrence_form_data(occurrence),
            "occurrenceaccessibility_set-TOTAL_FORMS": "2",
            "occurrenceaccessibility_set-INITIAL_FORMS": "1",
            # Delete existing accessibility:
            "occurrenceaccessibility_set-0-id": row.pk,
            "occurrenceaccessibility_set-0-occurrence": occurrence.pk,
            "occurrenceaccessibility_set-0-accessibility": first.pk,
            "occurrenceaccessibility_set-0-DELETE": "on",
            # Add new accessibility:
            "occurrenceaccessibility_set-1-occurrence": occurrence.pk,
            "occurrenceaccessibility_set-1-accessibility": second.pk,
        },
    )

    assert response.status_code == 302
    assert list(occurrence.accessibilities.all()) == [second]


@pytest.mark.django_db
def test_occurrence_admin_view_permission_allows_viewing_accessibilities(client):
    accessibility = AccessibilityFactory()
    occurrence = OccurrenceFactory(accessibilities=[accessibility])
    user = UserFactory(is_staff=True)
    user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="events", codename="view_occurrence"
        )
    )
    client.force_login(user)

    response = client.get(
        reverse("admin:events_occurrence_change", args=[occurrence.pk])
    )

    inlines = {
        inline.formset.prefix: inline
        for inline in response.context["inline_admin_formsets"]
    }
    inline = inlines["occurrenceaccessibility_set"]
    assert [form.instance.accessibility for form in inline.formset.initial_forms] == [
        accessibility
    ]
    assert not inline.has_add_permission
    assert not inline.has_change_permission
    assert not inline.has_delete_permission


@pytest.mark.django_db
def test_occurrence_admin_venue_field_excludes_system_venue():
    site = AdminSite()
    admin = OccurrenceAdmin(Occurrence, site)
    db_field = Occurrence._meta.get_field("venue")
    formfield = admin.formfield_for_foreignkey(db_field, request=MockRequest())
    assert not formfield.queryset.filter(is_system=True).exists()


@pytest.mark.django_db
def test_occurrence_admin_readonly_fields_for_external_event():
    site = AdminSite()
    admin = OccurrenceAdmin(Occurrence, site)
    ext_event = TicketmasterEventFactory()
    occ = ext_event.occurrences.first()
    readonly = admin.get_readonly_fields(MockRequest(), obj=occ)
    assert "venue" in readonly


@pytest.mark.django_db
def test_occurrence_admin_has_delete_permission_for_external_event():
    site = AdminSite()
    admin = OccurrenceAdmin(Occurrence, site)
    ext_event = TicketmasterEventFactory()
    occ = ext_event.occurrences.first()
    assert admin.has_delete_permission(MockRequest(), obj=occ) is False


@pytest.mark.django_db
def test_event_admin_save_model_syncs_to_occurrence():
    site = AdminSite()
    admin = EventAdmin(Event, site)
    event = TicketmasterEventFactory(
        occurrence=False,
        ticket_system_url="https://example.com/admin",
        ticket_system_end_time=now() + timedelta(days=15),
    )
    assert event.occurrences.count() == 0

    admin.save_model(MockRequest(), event, form=None, change=False)
    assert event.occurrences.count() == 1
    occ = event.occurrences.first()
    assert occ.venue.is_system is True
    assert occ.time == event.ticket_system_end_time
    assert occ.ticket_system_url == "https://example.com/admin"


@pytest.mark.django_db
def test_occurrence_admin_save_model_syncs_back_to_event():
    site = AdminSite()
    admin = OccurrenceAdmin(Occurrence, site)
    event = TicketmasterEventFactory(
        ticket_system_url="https://example.com/old",
        ticket_system_end_time=now() + timedelta(days=5),
    )
    occ = event.occurrences.first()
    new_time = now() + timedelta(days=25)
    occ.time = new_time
    occ.ticket_system_url = "https://example.com/new"

    admin.save_model(MockRequest(), occ, form=None, change=True)
    event.refresh_from_db()
    assert event.ticket_system_end_time == new_time
    assert event.ticket_system_url == "https://example.com/new"


@pytest.mark.django_db
def test_occurrences_inline_supports_venue_parent():
    from venues.factories import VenueFactory
    from venues.models import Venue

    site = AdminSite()
    inline = OccurrencesInline(Venue, site)
    venue = VenueFactory()

    request = MockRequest()
    request.user = UserFactory(is_superuser=True)
    # Should not raise AttributeError when parent obj is a Venue
    readonly = inline.get_readonly_fields(request, obj=venue)
    assert isinstance(readonly, tuple)
    assert inline.has_add_permission(request, obj=venue) is False
    assert inline.has_delete_permission(request, obj=venue) is True


@pytest.mark.django_db
def test_venue_admin_change_view_occurrences_inline_scales_o1(admin_client):
    from venues.factories import VenueFactory

    project = ProjectFactory()
    venue = VenueFactory(project=project)
    event = EventFactory(project=project)
    OccurrenceFactory(event=event, venue=venue)
    url = reverse("admin:venues_venue_change", args=[quote(venue.pk)])

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Add unrelated Events and additional Occurrences on this Venue
    EventFactory.create_batch(3, project=project)
    for _i in range(3):
        OccurrenceFactory(event=EventFactory(project=project), venue=venue)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)


@pytest.mark.django_db
def test_event_admin_change_view_occurrences_inline_scales_o1(admin_client):
    from venues.factories import VenueFactory

    project = ProjectFactory()
    event = EventFactory(project=project)
    OccurrenceFactory(event=event, venue=VenueFactory(project=project))
    url = reverse("admin:events_event_change", args=[quote(event.pk)])

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Add unrelated Venues and additional Occurrences on this Event
    VenueFactory.create_batch(3, project=project)
    for _i in range(3):
        OccurrenceFactory(event=event, venue=VenueFactory(project=project))

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)


@pytest.mark.django_db
def test_event_admin_changelist_queries_scale_o1(admin_client):
    project = ProjectFactory()
    group = EventGroupFactory(project=project)
    EventFactory(project=project, event_group=group)
    url = reverse("admin:events_event_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    EventFactory.create_batch(5, project=project, event_group=group)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)


@pytest.mark.django_db
def test_occurrence_admin_change_view_queries_scale_o1(admin_client, languages):
    from children.factories import ChildFactory
    from subscriptions.factories import FreeSpotNotificationSubscriptionFactory
    from venues.factories import VenueFactory

    project = ProjectFactory()
    event = EventFactory(project=project)
    venue = VenueFactory(project=project)
    occurrence = OccurrenceFactory(event=event, venue=venue)
    EnrolmentFactory(occurrence=occurrence, child=ChildFactory(project=project))
    FreeSpotNotificationSubscriptionFactory(
        occurrence=occurrence, child=ChildFactory(project=project)
    )
    url = reverse("admin:events_occurrence_change", args=[quote(occurrence.pk)])

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Add unrelated Events, Venues, and Children
    EventFactory.create_batch(4, project=project)
    VenueFactory.create_batch(4, project=project)
    ChildFactory.create_batch(4, project=project)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)


@pytest.mark.django_db
def test_occurrence_admin_changelist_queries_scale_o1(admin_client):
    from venues.factories import VenueFactory

    project = ProjectFactory()
    event = EventFactory(project=project)
    venue = VenueFactory(project=project)
    OccurrenceFactory(event=event, venue=venue)
    url = reverse("admin:events_occurrence_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Reuse same event & venue so sidebar RelatedOnlyFieldListFilter choices stay fixed
    OccurrenceFactory.create_batch(5, event=event, venue=venue)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)


def _select_queries(queries):
    return [q for q in queries if q["sql"].lstrip().upper().startswith("SELECT")]


@pytest.mark.django_db
def test_event_group_admin_change_and_list_queries_scale_o1(admin_client):
    project = ProjectFactory()
    group = EventGroupFactory(project=project)
    EventFactory(project=project, event_group=group)

    change_url = reverse("admin:events_eventgroup_change", args=[quote(group.pk)])
    list_url = reverse("admin:events_eventgroup_changelist")

    assert admin_client.get(change_url).status_code == 200
    assert admin_client.get(list_url).status_code == 200

    with CaptureQueriesContext(connection) as change_baseline:
        assert admin_client.get(change_url).status_code == 200
    with CaptureQueriesContext(connection) as list_baseline:
        assert admin_client.get(list_url).status_code == 200

    EventFactory.create_batch(5, project=project, event_group=group)
    EventGroupFactory.create_batch(4, project=project)

    with CaptureQueriesContext(connection) as change_scaled:
        assert admin_client.get(change_url).status_code == 200
    with CaptureQueriesContext(connection) as list_scaled:
        assert admin_client.get(list_url).status_code == 200

    assert len(change_scaled) == len(change_baseline)
    assert len(list_scaled) == len(list_baseline)


@pytest.mark.django_db
def test_enrolment_admin_changelist_select_queries_scale_o1(admin_client):
    from children.factories import ChildFactory

    project = ProjectFactory()
    event = EventFactory(project=project)
    occ = OccurrenceFactory(event=event)
    EnrolmentFactory(occurrence=occ, child=ChildFactory(project=project))
    url = reverse("admin:events_enrolment_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    for _i in range(5):
        EnrolmentFactory(
            occurrence=OccurrenceFactory(event=EventFactory(project=project)),
            child=ChildFactory(project=project),
        )

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(_select_queries(scaled)) == len(_select_queries(baseline))


@pytest.mark.django_db
def test_ticket_system_password_admin_changelist_select_queries_scale_o1(admin_client):
    from children.factories import ChildWithGuardianFactory
    from events.factories import TicketSystemPasswordFactory

    project = ProjectFactory()
    event = EventFactory(project=project)
    TicketSystemPasswordFactory(
        event=event, child=ChildWithGuardianFactory(project=project)
    )
    url = reverse("admin:events_ticketsystempassword_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    # Reuse same event so sidebar event list_filter choices stay fixed
    for _i in range(5):
        TicketSystemPasswordFactory(
            event=event, child=ChildWithGuardianFactory(project=project)
        )

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(_select_queries(scaled)) == len(_select_queries(baseline))
