import html
import logging
import os
import re
from copy import deepcopy

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.utils.translation import get_language
from django_ilmoitin.dummy_context import dummy_context
from django_ilmoitin.models import NotificationTemplate, NotificationTemplateException
from django_ilmoitin.utils import RenderedTemplate, render_notification_template
from parler.utils.context import switch_language

from common.utils import (
    get_obj_from_global_id,
    get_obj_if_user_can_administer,
    update_object_with_translations,
)
from events.consts import NotificationType
from events.enums import InvitationMessageFormat
from events.models import Event, EventGroup, Occurrence
from kukkuu.exceptions import DataValidationError, SingleEventsDisallowedError
from languages.models import Language
from organisations.models import Organisation
from projects.models import Project
from reports.consts import CONTACT_LANGUAGE_TO_LANGUAGE
from tags.models import ThemePath
from venues.services import get_system_venue

logger = logging.getLogger(__name__)

_DEFAULT_TICKET_SYSTEM_URL = "https://example.com"


def sync_external_event_occurrence(event: Event) -> Occurrence | None:
    """
    Ensure an external ticket system event has one Occurrence matching
    its ticket_system_end_time, ticket_system_url, and the global system venue.
    """
    if not event.is_external_ticket_system_event or not event.ticket_system_end_time:
        return None

    system_venue = get_system_venue()

    translated_langs = list(event.translations.values_list("language_code", flat=True))
    default_lang = settings.LANGUAGE_CODE
    if default_lang in translated_langs:
        lang = default_lang
    elif translated_langs:
        lang = translated_langs[0]
    else:
        lang = default_lang

    occurrence = event.occurrences.first()
    if occurrence:
        occurrence.time = event.ticket_system_end_time
        occurrence.ticket_system_url = event.ticket_system_url
        occurrence.venue = system_venue
        occurrence.save(update_fields=["time", "ticket_system_url", "venue"])
    else:
        occurrence = Occurrence.objects.create(
            event=event,
            time=event.ticket_system_end_time,
            ticket_system_url=event.ticket_system_url,
            venue=system_venue,
        )
        occurrence.languages.set(
            [Language.objects.get(alpha_3_code=CONTACT_LANGUAGE_TO_LANGUAGE[lang])]
        )
    return occurrence


class EventAPIService:
    """
    Service class for Event and EventGroup GraphQL API business logic.
    """

    @staticmethod
    def _copy_image_file(source, target):
        """Copy the image file from source to target, if one exists."""
        if source.image:
            try:
                name = os.path.basename(source.image.name)
                target.image.save(name, ContentFile(source.image.read()), save=True)
            except Exception:
                logger.exception(
                    "Failed to copy image from %s to %s", source.pk, target.pk
                )

    @staticmethod
    def get_visible_ticket_system_url(event: Event, url: str, user) -> str | None:
        """
        Hide the external ticket system URL before the event's registration opens from
        users who can't administer the event.

        :return: None if the given event's registration is not open and the user can not
            administer the event, otherwise the given url.
        """
        if event.is_registration_open() or event.can_user_administer(user):
            return url
        return None

    class Resolver:
        """
        Resolves Relay Global IDs into model instances with permission checks.
        """

        @staticmethod
        def project(info, project_global_id: str) -> Project:
            """
            Resolve a Project by its global ID and verify administration
            permissions.
            """
            return get_obj_if_user_can_administer(info, project_global_id, Project)

        @staticmethod
        def event_group(info, event_group_global_id: str) -> EventGroup:
            """
            Resolve an EventGroup by its global ID and verify administration
            permissions.
            """
            return get_obj_if_user_can_administer(
                info, event_group_global_id, EventGroup
            )

        @staticmethod
        def organisation(info, organisation_global_id: str) -> Organisation:
            """
            Resolve an Organisation by global ID and verify user permission.
            """
            organisation = get_obj_from_global_id(
                info, organisation_global_id, Organisation
            )
            user = info.context.user
            if not (
                user.is_system_administrator
                or user.organisations.filter(id=organisation.id).exists()
            ):
                raise PermissionDenied(
                    "You do not have permission to assign events to this organisation."
                )
            return organisation

        @staticmethod
        def theme_paths(
            info, theme_path_global_ids: list[str] | None, source_event=None
        ) -> list[ThemePath]:
            """
            Resolve theme paths by global IDs. An omitted (None) list falls back
            to the theme paths of source event, if it is given. The result must
            not be empty.
            """
            if theme_path_global_ids is None and source_event is not None:
                theme_paths = list(source_event.theme_paths.all())
            else:
                theme_paths = [
                    get_obj_from_global_id(info, global_id, ThemePath)
                    for global_id in theme_path_global_ids or []
                ]
            if not theme_paths:
                raise DataValidationError("At least one theme path is required.")
            return theme_paths

        @classmethod
        def event_target(cls, info, project_global_id, event_group_global_id):
            """
            Resolve the target Project and EventGroup for a new event.
            Ensures the user has administration rights and validates project matching
            and single-event permissions.
            """
            project = cls.project(info, project_global_id)
            event_group = None
            if event_group_global_id:
                event_group = cls.event_group(info, event_group_global_id)
                if event_group.project_id != project.pk:
                    raise DataValidationError(
                        "Event group does not belong to the project."
                    )
            elif not project.single_events_allowed:
                raise SingleEventsDisallowedError(
                    f"Single events are disallowed in project {project}."
                )
            return project, event_group

        @staticmethod
        def event_organisation(
            info, organisation_global_id=None, source_event=None
        ) -> int:
            """
            Determine and validate the organisation PK for event creation.
            Uses explicit organisation_id if provided, source_event's organisation
            if cloning, or the user's sole organisation if only one exists.
            """
            if organisation_global_id:
                return EventAPIService.Resolver.organisation(
                    info, organisation_global_id
                ).pk
            if source_event is not None:
                return source_event.organisation_id

            user = info.context.user
            if user.organisations.count() == 1:
                return user.organisations.first().pk

            raise PermissionDenied("Organisation must be provided.")

    class Cleaner:
        """
        Normalizes and cleans GraphQL mutation input kwargs for Event models.
        """

        @classmethod
        def target(cls, info, kwargs: dict) -> None:
            project, event_group = EventAPIService.Resolver.event_target(
                info, kwargs.pop("project_id"), kwargs.pop("event_group_id", None)
            )
            kwargs["project_id"] = project.pk
            if event_group:
                kwargs["event_group_id"] = event_group.pk

        @classmethod
        def project_id(cls, info, kwargs: dict) -> None:
            if project_global_id := kwargs.pop("project_id", None):
                kwargs["project_id"] = EventAPIService.Resolver.project(
                    info, project_global_id
                ).pk

        @classmethod
        def event_group_id(cls, info, kwargs: dict) -> None:
            if event_group_global_id := kwargs.pop("event_group_id", None):
                kwargs["event_group_id"] = EventAPIService.Resolver.event_group(
                    info, event_group_global_id
                ).pk

        @classmethod
        def organisation_id(cls, info, kwargs: dict) -> None:
            if organisation_global_id := kwargs.pop("organisation_id", None):
                kwargs["organisation_id"] = EventAPIService.Resolver.organisation(
                    info, organisation_global_id
                ).pk

        @staticmethod
        def create_ticket_system(kwargs: dict) -> None:
            ticket_system = kwargs.pop("ticket_system", None)
            if isinstance(ticket_system, dict):
                kwargs.update(
                    {
                        "ticket_system": ticket_system.get("type"),
                        "ticket_system_url": ticket_system.get(
                            "url",
                            _DEFAULT_TICKET_SYSTEM_URL,
                        ),
                        "ticket_system_end_time": ticket_system.get("end_time"),
                    }
                )
            elif ticket_system is not None:
                kwargs["ticket_system"] = ticket_system

        @staticmethod
        def update_ticket_system(kwargs: dict) -> None:
            if ticket_system := kwargs.pop("ticket_system", None):
                if "url" in ticket_system:
                    kwargs["ticket_system_url"] = ticket_system.get("url", "")
                if "end_time" in ticket_system:
                    kwargs["ticket_system_end_time"] = ticket_system.get("end_time")

    @classmethod
    def _seed_source_event_data(cls, kwargs: dict, source_event: Event) -> None:
        """
        Seed omitted scalars, ticket system, and translations from source event.
        """
        for field in (
            "duration",
            "participants_per_invite",
            "capacity_per_occurrence",
            "ready_for_event_group_publishing",
        ):
            if field not in kwargs:
                kwargs[field] = getattr(source_event, field)

        if "ticket_system" not in kwargs:
            kwargs["ticket_system"] = source_event.ticket_system
            kwargs["ticket_system_url"] = source_event.ticket_system_url
            kwargs["ticket_system_end_time"] = source_event.ticket_system_end_time

        cls._seed_translations(kwargs, source_event)

    @classmethod
    def _seed_translations(cls, kwargs, source):
        """
        Seed omitted translations from source object before applying submitted
        translations.
        """
        source_translations = {
            tr.language_code: {
                "language_code": tr.language_code,
                "name": tr.name,
                "short_description": tr.short_description,
                "description": tr.description,
                "image_alt_text": tr.image_alt_text,
            }
            for tr in source.translations.all()
        }
        if "translations" not in kwargs or kwargs["translations"] is None:
            kwargs["translations"] = list(source_translations.values())
        else:
            submitted = kwargs.get("translations") or []
            for tr_input in submitted:
                lang = tr_input["language_code"]
                if lang in source_translations:
                    source_translations[lang].update(
                        {k: v for k, v in tr_input.items() if v is not None}
                    )
                else:
                    source_translations[lang] = tr_input
            kwargs["translations"] = list(source_translations.values())

    @classmethod
    def create_event(cls, info, kwargs, *, source_event=None):
        """
        Create a new Event, optionally copying an existing event.
        Validates target projects, manages ticket system assignments, and
        copies image attachments if cloning.
        """
        original_kwargs = deepcopy(kwargs)

        cls.Cleaner.target(info, kwargs)
        kwargs["organisation_id"] = cls.Resolver.event_organisation(
            info, kwargs.pop("organisation_id", None), source_event=source_event
        )
        theme_paths = cls.Resolver.theme_paths(
            info, kwargs.pop("theme_path_ids", None), source_event=source_event
        )
        if source_event is not None:
            cls._seed_source_event_data(kwargs, source_event)
        cls.Cleaner.create_ticket_system(kwargs)

        has_explicit_image = bool(kwargs.get("image"))
        try:
            event = Event.objects.create_translatable_object(**kwargs)
            event.theme_paths.set(theme_paths)
            if source_event is not None and not has_explicit_image:
                cls._copy_image_file(source_event, event)
            event.clean()
            sync_external_event_occurrence(event)
        except ValidationError as e:
            raise DataValidationError(str(e))

        logger.info(
            f"user {info.context.user.uuid} added event {event} "
            f"with data {original_kwargs}"
        )

        event.refresh_from_db()
        return event

    @classmethod
    def update_event(cls, info, kwargs):
        """
        Update an existing Event.
        Validates administration rights, resolves target relations, updates
        translations, and cleans the model instance.
        """
        original_kwargs = deepcopy(kwargs)

        event = get_obj_if_user_can_administer(info, kwargs.pop("id"), Event)
        cls.Cleaner.project_id(info, kwargs)
        cls.Cleaner.event_group_id(info, kwargs)
        cls.Cleaner.organisation_id(info, kwargs)
        cls.Cleaner.update_ticket_system(kwargs)
        theme_path_ids = kwargs.pop("theme_path_ids", None)
        theme_paths = (
            None
            if theme_path_ids is None
            else cls.Resolver.theme_paths(info, theme_path_ids)
        )

        try:
            update_object_with_translations(event, kwargs)
            if theme_paths is not None:
                event.theme_paths.set(theme_paths)
            event.clean()
            sync_external_event_occurrence(event)
        except ValidationError as e:
            raise DataValidationError(str(e))

        logger.info(
            f"user {info.context.user.uuid} updated event {event} "
            f"with data {original_kwargs}"
        )

        event.refresh_from_db()
        return event

    @classmethod
    def create_event_group(cls, info, kwargs, *, source_event_group=None):
        """
        Create a new EventGroup, optionally copying an existing event group.
        Validates project administration rights and copies image attachments if cloning.
        """
        original_kwargs = deepcopy(kwargs)
        user = info.context.user

        project = cls.Resolver.project(info, kwargs.pop("project_id"))
        if not user.can_manage_event_groups_in_project(project):
            raise PermissionDenied()

        kwargs["project_id"] = project.pk

        if source_event_group is not None:
            cls._seed_translations(kwargs, source_event_group)

        has_explicit_image = bool(kwargs.get("image"))
        event_group = EventGroup.objects.create_translatable_object(**kwargs)

        if source_event_group is not None and not has_explicit_image:
            cls._copy_image_file(source_event_group, event_group)

        logger.info(
            f"user {user.uuid} added event group {event_group} "
            f"with data {original_kwargs}"
        )

        return event_group

    @staticmethod
    def _render_invitation_template(
        event_group: EventGroup, language: str
    ) -> RenderedTemplate | None:
        """
        Render the EVENT_GROUP_PUBLISHED notification template for the given
        event group and language without unsubscribe or per-child event group URLs.
        """
        template = NotificationTemplate.objects.filter(
            type=NotificationType.EVENT_GROUP_PUBLISHED
        ).first()
        if not template:
            return None

        context = {
            **(dummy_context.get(NotificationType.EVENT_GROUP_PUBLISHED) or {}),
            "event_group": event_group,
            "is_sending_email": False,
            "unsubscribe_url": None,
        }
        context.pop("event_group_url", None)
        try:
            return render_notification_template(
                template, context=context, language_code=language
            )
        except (NotificationTemplateException, ObjectDoesNotExist):
            return None

    @staticmethod
    def _format_invitation_html(rendered: RenderedTemplate) -> str:
        """
        Return the trimmed HTML body of a rendered invitation notification.
        """
        return rendered.body_html.strip()

    @staticmethod
    def _format_invitation_text(rendered: RenderedTemplate) -> str:
        """
        Return the plain-text body of a rendered invitation notification with
        HTML entities unescaped and wrapped lines collapsed per paragraph.
        """
        paragraphs = [
            " ".join(paragraph.split())
            for paragraph in re.split(r"\n\s*\n", html.unescape(rendered.body_text))
        ]
        return "\n".join(p for p in paragraphs if p)

    @classmethod
    def get_invitation_message(
        cls,
        event_group: EventGroup,
        *,
        message_format: InvitationMessageFormat = InvitationMessageFormat.TEXT,
        language: str | None = None,
    ) -> str | None:
        """
        Render the event group's invitation letter from the EVENT_GROUP_PUBLISHED
        notification template in the requested format (TEXT or HTML).
        Falls back to event_group.description (or None if empty) when no template
        exists or rendering fails.
        """
        lang = (language or get_language() or settings.LANGUAGE_CODE).split("-")[0]
        if lang not in settings.PARLER_SUPPORTED_LANGUAGE_CODES:
            lang = settings.LANGUAGE_CODE

        with switch_language(event_group, lang):
            fallback = (
                event_group.safe_translation_getter("description", any_language=True)
                or None
            )
            rendered = cls._render_invitation_template(event_group, lang)
            if not rendered:
                return fallback

            if message_format == InvitationMessageFormat.HTML:
                return cls._format_invitation_html(rendered) or fallback

            return cls._format_invitation_text(rendered) or fallback
