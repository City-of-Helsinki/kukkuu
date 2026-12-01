from __future__ import annotations

import logging
from collections.abc import Iterable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Optional, Tuple

from django.conf import settings
from django.db.models import Model, QuerySet
from django.utils import timezone, translation
from django_ilmoitin.utils import send_notification
from parler.utils.context import switch_language

from common.qrcode_service import MIME_TYPES, QRCodeFileFormatEnum, create_qrcode
from common.utils import get_global_id
from events.consts import NotificationType
from events.utils import (
    get_event_group_ui_url,
    get_event_ui_url,
    get_occurrence_enrol_ui_url,
    get_occurrence_ui_url,
)
from users.utils import get_communication_unsubscribe_ui_url

if TYPE_CHECKING:
    from children.models import Child
    from events.models import Enrolment, Event, EventGroup

logger = logging.getLogger(__name__)

QRCODE_ATTACHMENT_FILE_FORMAT = QRCodeFileFormatEnum.PNG


def _is_unfetchable_model_instance(value):
    """
    Return True for a model instance that cannot be fetched again from the
    database, because it has no primary key. Django sets the pk of an instance
    to None when the instance is deleted. Other values, such as non-model
    ones, return False.
    """
    return isinstance(value, Model) and value.pk is None


def _fetch_again(value):
    """
    Return a fresh copy of the model instance from the database, so that it
    is in the language that is active at the moment.

    The value itself is returned if it is not a model instance, if it is an
    unfetchable model instance, or if its row has been deleted from the
    database. Returning a deleted instance keeps the deletion from stopping
    the sending of the notifications.

    NOTE: A deleted instance is not in the active language, which is
    acceptable, although not ideal, as it's an edge-case and a notification
    about a deleted object has little value to the recipient.

    The base manager is used instead of `objects`, because it is the most
    robust way to fetch a given row: it works on every model, regardless of
    custom managers. See
    https://docs.djangoproject.com/en/5.2/topics/db/managers/#base-managers
    """
    if not isinstance(value, Model) or _is_unfetchable_model_instance(value):
        return value
    try:
        return type(value)._base_manager.get(pk=value.pk)
    except type(value).DoesNotExist:
        return value


def fetch_again_in_each_language(value: Model) -> dict[str, Model]:
    """
    Fetch the model instance again in each language of settings.LANGUAGES.

    Returns:
        A dict from each language code to a fresh copy of the instance loaded
        in that language, as returned by `_fetch_again`.
    """
    fresh_copies = {}
    for language, _name in settings.LANGUAGES:
        with translation.override(language):
            fresh_copies[language] = _fetch_again(value)
    return fresh_copies


def send_event_notifications_to_guardians(
    event: "Event",
    notification_type: str,
    children: Child | QuerySet | list[Child],
    attachments: Optional[list] = None,
    event_for_language: Optional[dict[str, "Event"]] = None,
    **kwargs,
):
    """
    Send an event notification to all guardians of the given children who have
    accepted communication for the notification type.

    Contexts are collected per guardian email address before dispatching so that
    context errors do not cause partial duplicate mailings.

    The event, the child and the model arguments are fetched again in the
    guardian's language, so the context holds correctly translated copies, not
    the passed instances.

    `event_for_language` optionally maps a language code to a copy of the event
    loaded in that language. If the guardian's language has a copy there, it is
    used as the event of the context. Otherwise the event is fetched. Passing
    the copies is needed when the sender runs in a thread, which does not see
    an uncommitted publication of the event.
    """
    if not isinstance(children, Iterable):
        children = [children]

    event_for_language = event_for_language or {}
    has_unfetchable_object = any(
        _is_unfetchable_model_instance(value) for value in kwargs.values()
    )
    fresh_for_language = {}
    context_for_address = {}

    for child in children:
        for guardian in child.guardians.has_accepted_communication_for_notification(
            notification_type
        ):
            language = guardian.language
            with translation.override(language):
                if language not in fresh_for_language:
                    # Translated objects are in the language that is active when they
                    # are loaded, so the fresh copies are loaded in the guardian's.
                    fresh_for_language[language] = {
                        "event": event_for_language.get(language)
                        or _fetch_again(event),
                        **{key: _fetch_again(value) for key, value in kwargs.items()},
                    }
                fresh_child = _fetch_again(child)
            context = {
                "child": fresh_child,
                "guardian": guardian,
                "event_url": get_event_ui_url(event, child, language),
                "localtime": timezone.template_localtime,
                "get_global_id": get_global_id,
                "is_sending_email": True,
                "unsubscribe_url": get_communication_unsubscribe_ui_url(
                    guardian, language
                ),
                **fresh_for_language[language],
            }
            occurrence = kwargs.get("occurrence")
            if occurrence:
                context["occurrence_url"] = get_occurrence_ui_url(
                    occurrence, child, language
                )
                context["occurrence_enrol_url"] = get_occurrence_enrol_ui_url(
                    occurrence, child, language
                )
            context_for_address[guardian.email] = context

    emails = ",".join(context_for_address.keys())
    logger.debug(
        f"There are {len(emails)} total in the notification list. "
        f"Notification will be sent to these addresses: {emails}"
    )
    # NOTE: Instead of sending the notification in the previous loop,
    # lets first collect the mail contexts to a dictionary and
    # send the mails after all the contexts have been handled properly.
    # This way we can prevent flooding the recipients with the mails
    # when some of the contexts cannot be handled because of any reason.
    # For more details, see
    # 1. https://helsinkisolutionoffice.atlassian.net/browse/KK-984,
    # 2. https://helsinkisolutionoffice.atlassian.net/browse/PT-1414.
    for address, context in context_for_address.items():
        logger.debug(f"Sending event notification to {address}.")
        guardian = context["guardian"]
        # Deleted occurrences and subscriptions cannot be fetched again, so they
        # still refer to the original event, which must be in the guardian's
        # language while sending. For other arguments the switch is unnecessary,
        # and it could cause problems because Event.publish shares the event with
        # a background thread.
        with (
            switch_language(event, guardian.language)
            if has_unfetchable_object
            else nullcontext()
        ):
            send_notification(
                email=address,
                notification_type=notification_type,
                context=context,
                language=guardian.language,
                attachments=attachments,
            )


def send_event_group_notifications_to_guardians(
    event_group: "EventGroup",
    notification_type: str,
    children: Child | QuerySet | list[Child],
    **kwargs,
):
    """
    Send an event group notification to all guardians of the given children who
    have accepted communication for the notification type.

    Renders the notification in each guardian's preferred language with the
    event group, its localized events, and email-specific context variables.

    The event group, the child and the model arguments are fetched again in the
    guardian's language, so the context holds correctly translated copies, not
    the passed instances.
    """
    if not isinstance(children, Iterable):
        children = [children]

    fresh_for_language = {}

    for child in children:
        for guardian in child.guardians.has_accepted_communication_for_notification(
            notification_type
        ):
            language = guardian.language
            with translation.override(language):
                if language not in fresh_for_language:
                    fresh_for_language[language] = {
                        "event_group": _fetch_again(event_group),
                        **{key: _fetch_again(value) for key, value in kwargs.items()},
                    }
                fresh_child = _fetch_again(child)
            fresh_group = fresh_for_language[language]["event_group"]
            context = {
                "child": fresh_child,
                "guardian": guardian,
                "event_group_url": get_event_group_ui_url(event_group, child, language),
                "localtime": timezone.template_localtime,
                "get_global_id": get_global_id,
                "events": [
                    {
                        "obj": event,
                        "event_url": get_event_ui_url(event, child, language),
                        "registration_opens_at": event.registration_opens_at,
                    }
                    for event in fresh_group.events.language(language)
                ],
                "is_sending_email": True,
                "unsubscribe_url": get_communication_unsubscribe_ui_url(
                    guardian, language
                ),
                **fresh_for_language[language],
            }

            send_notification(
                guardian.email,
                notification_type,
                context=context,
                language=language,
            )


def _get_ticket_filename(enrolment: "Enrolment", file_format: QRCodeFileFormatEnum):
    date_string = str(enrolment.occurrence.time.date())
    return f"KuKu-ticket-{date_string}-{enrolment.reference_id}.{file_format.value}"


def create_ticket_as_attachment(
    enrolment: "Enrolment", file_format: QRCodeFileFormatEnum
) -> Tuple[str, str, str]:
    ticket_qrcode_content = settings.KUKKUU_TICKET_VERIFICATION_URL.format(
        reference_id=enrolment.reference_id
    )
    ticket_qrcode = create_qrcode(
        ticket_qrcode_content,
        file_format,
    )
    return (
        _get_ticket_filename(enrolment, file_format),  # file name
        ticket_qrcode,  # content (encoded)
        MIME_TYPES[file_format.value],  # MIME-type
    )


def send_enrolment_creation_notification(enrolment: "Enrolment"):
    attachments = []
    if settings.KUKKUU_TICKET_VERIFICATION_URL:
        ticket_qrcode = create_ticket_as_attachment(
            enrolment, QRCODE_ATTACHMENT_FILE_FORMAT
        )
        attachments.append(ticket_qrcode)
    send_event_notifications_to_guardians(
        enrolment.occurrence.event,
        NotificationType.OCCURRENCE_ENROLMENT,
        enrolment.child,
        occurrence=enrolment.occurrence,
        attachments=attachments,
    )


def send_event_reminder_notification(enrolment: "Enrolment"):
    attachments = []
    if settings.KUKKUU_TICKET_VERIFICATION_URL:
        ticket_qrcode = create_ticket_as_attachment(
            enrolment, QRCODE_ATTACHMENT_FILE_FORMAT
        )
        attachments.append(ticket_qrcode)
    send_event_notifications_to_guardians(
        enrolment.occurrence.event,
        NotificationType.OCCURRENCE_REMINDER,
        enrolment.child,
        occurrence=enrolment.occurrence,
        enrolment=enrolment,
        attachments=attachments,
    )
