from zoneinfo import ZoneInfo

import factory
from django.utils import timezone

from children.factories import ChildFactory
from common.mixins import SaveAfterPostGenerationMixin
from events.models import Enrolment, Event, EventGroup, Occurrence, TicketSystemPassword
from events.services import sync_external_event_occurrence
from languages.models import Language
from organisations.factories import DEFAULT_ORGANISATION_ID
from projects.models import Project
from tags.factories import ThemePathFactory
from venues.factories import VenueFactory
from venues.services import get_system_venue


class EventGroupFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("text", max_nb_chars=64)
    short_description = factory.Faker("text", max_nb_chars=64)
    description = factory.Faker("text")
    image = factory.Faker("file_name", extension="jpg")
    project = factory.LazyFunction(lambda: Project.objects.get(year=2020))

    class Meta:
        model = EventGroup
        skip_postgeneration_save = True  # Not needed after factory v4.0.0


class EventFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("text", max_nb_chars=64)
    duration = factory.Faker("random_int", max=300)
    organisation = factory.SubFactory(
        "organisations.factories.OrganisationFactory",
        id=DEFAULT_ORGANISATION_ID,
        name="Default Test Organisation",
    )

    short_description = factory.Faker("text", max_nb_chars=64)
    description = factory.Faker("text")
    image = factory.Faker("file_name", extension="jpg")
    participants_per_invite = factory.Faker(
        "random_element", elements=[x[0] for x in Event.PARTICIPANTS_PER_INVITE_CHOICES]
    )
    capacity_per_occurrence = factory.Faker("random_int", max=50)
    project = factory.LazyFunction(lambda: Project.objects.get(year=2020))
    event_group = None
    ready_for_event_group_publishing = True

    class Meta:
        model = Event
        skip_postgeneration_save = True  # Not needed after factory v4.0.0

    @factory.post_generation
    def theme_paths(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted is None:
            extracted = [ThemePathFactory(slug="rhythm", name="Rytmi", description="")]
        self.theme_paths.set(extracted)


class RandomExternalTicketSystemEventFactory(EventFactory):
    published_at = factory.LazyFunction(lambda: timezone.now())
    ticket_system = factory.Faker(
        "random_element",
        elements=[choice[0] for choice in Event.EXTERNAL_TICKET_SYSTEM_CHOICES],
    )
    ticket_system_url = factory.Faker("url", schemes=["https"])
    ticket_system_end_time = factory.LazyFunction(
        lambda: timezone.now() + timezone.timedelta(days=30)
    )
    capacity_per_occurrence = None
    duration = None

    @factory.post_generation
    def occurrence(self, create, extracted, **kwargs):
        if not create or extracted is False:
            return
        sync_external_event_occurrence(self)


class TicketmasterEventFactory(RandomExternalTicketSystemEventFactory):
    ticket_system = Event.TICKETMASTER


class LippupisteEventFactory(RandomExternalTicketSystemEventFactory):
    ticket_system = Event.LIPPUPISTE


class TixlyEventFactory(RandomExternalTicketSystemEventFactory):
    ticket_system = Event.TIXLY


class OccurrenceFactory(
    SaveAfterPostGenerationMixin, factory.django.DjangoModelFactory
):
    time = factory.Faker("date_time", tzinfo=ZoneInfo("Europe/Helsinki"))
    event = factory.SubFactory(EventFactory)

    @factory.lazy_attribute
    def venue(self):
        if self.event and self.event.is_external_ticket_system_event:
            return get_system_venue()
        project = self.event.project if self.event else None
        return VenueFactory(project=project) if project else VenueFactory()

    class Meta:
        model = Occurrence

    @factory.post_generation
    def messages(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted:
            for message in extracted:
                self.messages.add(message)

    @factory.post_generation
    def languages(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted is None:
            extracted = [Language.objects.get(alpha_3_code="fin")]
        self.languages.set(extracted)

    @factory.post_generation
    def accessibilities(self, create, extracted, **kwargs):
        if not create:
            return
        if extracted:
            self.accessibilities.set(extracted)


class EnrolmentFactory(factory.django.DjangoModelFactory):
    child = factory.SubFactory("children.factories.ChildFactory")
    occurrence = factory.SubFactory(OccurrenceFactory)

    class Meta:
        model = Enrolment
        skip_postgeneration_save = True  # Not needed after factory v4.0.0


class TicketSystemPasswordFactory(factory.django.DjangoModelFactory):
    value = factory.Faker("password")
    event = factory.SubFactory(EventFactory)
    child = factory.SubFactory(ChildFactory)

    class Meta:
        model = TicketSystemPassword
        skip_postgeneration_save = True  # Not needed after factory v4.0.0
