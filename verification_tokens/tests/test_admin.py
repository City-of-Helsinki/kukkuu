import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from users.factories import GuardianFactory
from verification_tokens.factories import UserEmailVerificationTokenFactory


def _select_queries(queries):
    return [q for q in queries if q["sql"].lstrip().upper().startswith("SELECT")]


@pytest.mark.django_db
def test_verification_token_admin_changelist_select_queries_scale_o1(admin_client):
    guardian = GuardianFactory()
    UserEmailVerificationTokenFactory(user=guardian.user)
    url = reverse("admin:verification_tokens_verificationtoken_changelist")

    assert admin_client.get(url).status_code == 200

    with CaptureQueriesContext(connection) as baseline:
        assert admin_client.get(url).status_code == 200

    for _ in range(5):
        UserEmailVerificationTokenFactory(user=GuardianFactory().user)

    with CaptureQueriesContext(connection) as scaled:
        assert admin_client.get(url).status_code == 200

    assert len(_select_queries(scaled)) == len(_select_queries(baseline))
