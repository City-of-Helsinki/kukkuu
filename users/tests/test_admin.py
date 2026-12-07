import pytest
from django.contrib.admin.utils import quote
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from children.factories import ChildFactory, RelationshipFactory
from users.admin import UserAdmin
from users.factories import GuardianFactory, UserFactory


@pytest.mark.django_db
def test_django_user_admin_fieldsets_structure():
    """
    Ensure upstream Django UserAdmin fieldsets maintain expected order and fields.
    If Django changes fieldset structure in an update, Kukkuu's UserAdmin.fieldsets
    slicing ([:2] and [3:]) may need to be adjusted.
    """
    assert len(DjangoUserAdmin.fieldsets) == 4, (
        "DjangoUserAdmin.fieldsets count changed. "
        "Review users.admin.UserAdmin.fieldsets slicing."
    )

    # Fieldset 0: Credentials
    assert DjangoUserAdmin.fieldsets[0][1]["fields"] == ("username", "password")

    # Fieldset 1: Personal info
    assert DjangoUserAdmin.fieldsets[1][1]["fields"] == (
        "first_name",
        "last_name",
        "email",
    )

    # Fieldset 2: Permissions (the overridden fieldset)
    expected_permission_fields = {
        "is_active",
        "is_staff",
        "is_superuser",
        "groups",
        "user_permissions",
    }
    assert (
        set(DjangoUserAdmin.fieldsets[2][1]["fields"]) == expected_permission_fields
    ), (
        "DjangoUserAdmin.fieldsets[2] fields changed. "
        "Ensure Kukkuu's custom fieldsets handle all permission fields."
    )

    # Fieldset 3: Important dates
    assert DjangoUserAdmin.fieldsets[3][1]["fields"] == ("last_login", "date_joined")


@pytest.mark.django_db
def test_kukkuu_user_admin_fieldsets_contain_all_fields():
    """
    Ensure Kukkuu's UserAdmin includes all standard Django User fields plus
    the custom UUID and organisations fields, without accidentally omitting any.
    """
    django_fields = {
        field for _, d in DjangoUserAdmin.fieldsets for field in d["fields"]
    }
    kukkuu_fields = {field for _, d in UserAdmin.fieldsets for field in d["fields"]}

    # All standard fields must be preserved
    missing_fields = django_fields - kukkuu_fields
    assert not missing_fields, (
        f"UserAdmin is missing fields from DjangoUserAdmin: {missing_fields}"
    )

    # Only uuid and organisations should be added beyond Django's default fields
    added_fields = kukkuu_fields - django_fields
    assert added_fields == {"uuid", "organisations"}


@pytest.mark.django_db
def test_kukkuu_user_admin_fieldsets_permissions_override():
    """
    Verify that fieldset 2 (Permissions) is replaced by custom fieldsets:
    - UUID
    - Organisations
    - Groups
    - User's global permissions (collapsed with warning description)
    """
    fieldset_titles = [title for title, _ in UserAdmin.fieldsets]
    assert "UUID" in fieldset_titles
    assert "Organisations" in fieldset_titles
    assert "Groups" in fieldset_titles
    assert "User's global permissions" in fieldset_titles

    # Global permissions fieldset should have warning description and collapse class
    global_perms_fieldset = next(
        d for title, d in UserAdmin.fieldsets if title == "User's global permissions"
    )
    assert "collapse" in global_perms_fieldset.get("classes", ())
    assert "description" in global_perms_fieldset
    assert "Warning: Permissions assigned here are GLOBAL" in str(
        global_perms_fieldset["description"]
    )


def _select_queries(queries):
    return [q for q in queries if q["sql"].lstrip().upper().startswith("SELECT")]


@pytest.mark.django_db
def test_guardian_admin_change_view_query_count_scales_o1(admin_client, languages):
    guardian = GuardianFactory()
    RelationshipFactory(guardian=guardian, child=ChildFactory())
    url = reverse("admin:users_guardian_change", args=[quote(guardian.pk)])

    # Warm up ContentType / permission caches
    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        response = admin_client.get(url)
    assert response.status_code == 200

    # Add unrelated Users, unrelated Children, and extra Relationships on this guardian
    UserFactory.create_batch(5)
    ChildFactory.create_batch(5)
    for _ in range(3):
        RelationshipFactory(guardian=guardian, child=ChildFactory())

    with CaptureQueriesContext(connection) as scaled:
        response = admin_client.get(url)
    assert response.status_code == 200
    assert len(scaled) == len(baseline)


@pytest.mark.django_db
def test_guardian_admin_changelist_select_queries_scale_o1(admin_client):
    GuardianFactory()
    url = reverse("admin:users_guardian_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    GuardianFactory.create_batch(5)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(_select_queries(scaled)) == len(_select_queries(baseline))


@pytest.mark.django_db
def test_user_admin_changelist_select_queries_scale_o1(admin_client):
    GuardianFactory()
    url = reverse("admin:users_user_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    GuardianFactory.create_batch(5)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(_select_queries(scaled)) == len(_select_queries(baseline))


@pytest.mark.django_db
def test_group_admin_changelist_queries_scale_o1(admin_client):
    g1 = Group.objects.create(name="Group 1")
    g1.user_set.add(UserFactory())
    url = reverse("admin:auth_group_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    for i in range(2, 7):
        g = Group.objects.create(name=f"Group {i}")
        g.user_set.add(UserFactory())

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)
