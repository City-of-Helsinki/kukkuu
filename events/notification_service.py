from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from copy import copy
from typing import TYPE_CHECKING, Optional, Tuple

from django.conf import settings
from django.db.models import Model, Prefetch, QuerySet, prefetch_related_objects
from django.utils import timezone, translation
from django_ilmoitin.utils import send_notification

from children.models import Child
from common.qrcode_service import MIME_TYPES, QRCodeFileFormatEnum, create_qrcode
from common.utils import get_global_id
from events.consts import NotificationType
from events.utils import (
    get_event_group_ui_url,
    get_event_ui_url,
    get_occurrence_enrol_ui_url,
    get_occurrence_ui_url,
)
from users.models import Guardian
from users.utils import get_communication_unsubscribe_ui_url

if TYPE_CHECKING:
    from events.models import Enrolment, Event, EventGroup

logger = logging.getLogger(__name__)

QRCODE_ATTACHMENT_FILE_FORMAT = QRCodeFileFormatEnum.PNG


def _refresh_in_language(value):
    """
    Return a fresh copy of a model instance loaded in the currently active
    Django language.

    Non-model values, unsaved/deleted instances (`pk is None`), and rows no
    longer in the database are returned as-is so deletion does not abort
    notification sending.
    """
    if not isinstance(value, Model) or value.pk is None:
        return value
    try:
        return type(value)._base_manager.get(pk=value.pk)
    except type(value).DoesNotExist:
        return value


def _prefetch_eligible_guardians(
    children: Child | QuerySet | list[Child], notification_type: str
) -> list[Child]:
    """
    Normalize `children` to a list of copies and prefetch eligible guardians
    (plus their users for unsubscribe token generation) in a single query.
    """
    child_list = list(children) if isinstance(children, Iterable) else [children]
    # Prefetch on copies, to avoid leaving a type-specific guardian list on the
    # caller's children, where the next call would reuse it:
    child_list = [copy(child) for child in child_list]
    if child_list:
        prefetch_related_objects(
            child_list,
            Prefetch(
                "guardians",
                queryset=Guardian.objects.has_accepted_communication_for_notification(
                    notification_type
                ).select_related("user"),
                to_attr="_notification_guardians",
            ),
        )
    return child_list


def send_event_notifications_to_guardians(
    event: "Event",
    notification_type: str,
    children: Child | QuerySet | list[Child],
    attachments: Optional[list] = None,
    **kwargs,
):
    """
    Send an event notification to all guardians of the given children who have
    accepted communication for the notification type.

    Recipients are deduplicated by email address and grouped by guardian
    language so models are refreshed at most once per language rather than per
    guardian. All contexts are collected before dispatching so context errors
    do not cause partial duplicate mailings.
    """
    child_list = _prefetch_eligible_guardians(children, notification_type)

    recipient_for_address = {}
    for child in child_list:
        for guardian in child._notification_guardians:
            recipient_for_address[guardian.email] = (child, guardian)

    recipients_by_language = defaultdict(list)
    for child, guardian in recipient_for_address.values():
        recipients_by_language[guardian.language].append((child, guardian))

    occurrence = kwargs.get("occurrence")
    contexts_by_language = defaultdict(list)
    for language, recipients in recipients_by_language.items():
        with translation.override(language):
            localized_event = _refresh_in_language(event)
            localized_kwargs = {
                key: _refresh_in_language(value) for key, value in kwargs.items()
            }
            children_by_pk = Child.objects.select_related(
                "project", "theme_path"
            ).in_bulk({child.pk for child, _ in recipients})

            for child, guardian in recipients:
                context = {
                    "event": localized_event,
                    "child": children_by_pk.get(child.pk, child),
                    "guardian": guardian,
                    "event_url": get_event_ui_url(localized_event, child, language),
                    "localtime": timezone.template_localtime,
                    "get_global_id": get_global_id,
                    "is_sending_email": True,
                    "unsubscribe_url": get_communication_unsubscribe_ui_url(
                        guardian, language
                    ),
                    **localized_kwargs,
                }
                if occurrence:
                    context["occurrence_url"] = get_occurrence_ui_url(
                        occurrence, child, language
                    )
                    context["occurrence_enrol_url"] = get_occurrence_enrol_ui_url(
                        occurrence, child, language
                    )
                contexts_by_language[language].append((guardian.email, context))

    emails = ",".join(recipient_for_address.keys())
    logger.debug(
        f"There are {len(recipient_for_address)} total in the notification list. "
        f"Notification will be sent to these addresses: {emails}"
    )
    # NOTE: Instead of sending the notification in the previous loop,
    # lets first collect the mail contexts and send the mails after all the
    # contexts have been handled properly. This way we can prevent flooding
    # the recipients with the mails when some of the contexts cannot be
    # handled because of any reason.
    # For more details, see
    # 1. https://helsinkisolutionoffice.atlassian.net/browse/KK-984,
    # 2. https://helsinkisolutionoffice.atlassian.net/browse/PT-1414.
    for language, entries in contexts_by_language.items():
        with translation.override(language):
            for address, context in entries:
                logger.debug(f"Sending event notification to {address}.")
                send_notification(
                    email=address,
                    notification_type=notification_type,
                    context=context,
                    language=language,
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

    Recipients are grouped by guardian language so the event group, its
    localized events, and children are fetched once per language rather than
    per guardian.
    """
    child_list = _prefetch_eligible_guardians(children, notification_type)

    recipients_by_language = defaultdict(list)
    for child in child_list:
        for guardian in child._notification_guardians:
            recipients_by_language[guardian.language].append((child, guardian))

    for language, recipients in recipients_by_language.items():
        with translation.override(language):
            localized_group = _refresh_in_language(event_group)
            localized_events = list(localized_group.events.language(language))
            localized_kwargs = {
                key: _refresh_in_language(value) for key, value in kwargs.items()
            }
            children_by_pk = Child.objects.select_related(
                "project", "theme_path"
            ).in_bulk({child.pk for child, _ in recipients})

            for child, guardian in recipients:
                context = {
                    "event_group": localized_group,
                    "child": children_by_pk.get(child.pk, child),
                    "guardian": guardian,
                    "event_group_url": get_event_group_ui_url(
                        localized_group, child, language
                    ),
                    "localtime": timezone.template_localtime,
                    "get_global_id": get_global_id,
                    "events": [
                        {
                            "obj": event,
                            "event_url": get_event_ui_url(event, child, language),
                            "registration_opens_at": event.registration_opens_at,
                        }
                        for event in localized_events
                    ],
                    "is_sending_email": True,
                    "unsubscribe_url": get_communication_unsubscribe_ui_url(
                        guardian, language
                    ),
                    **localized_kwargs,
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
        enrolment=enrolment,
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
