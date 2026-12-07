import pytest
from django.contrib.admin.utils import quote
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from organisations.factories import OrganisationFactory
from users.factories import UserFactory


@pytest.mark.django_db
def test_organisation_admin_change_view_queries_scale_o1_with_unrelated_users(
    admin_client,
):
    org = OrganisationFactory()
    user = UserFactory()
    user.organisations.add(org)
    url = reverse("admin:organisations_organisation_change", args=[quote(org.pk)])

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    UserFactory.create_batch(5)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(scaled) == len(baseline)
