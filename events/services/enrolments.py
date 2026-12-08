from django.db import transaction

from events.models import Enrolment
from kukkuu.exceptions import DataValidationError

UNSET = object()


class EnrolmentAPIService:
    """Service class for enrolment arrival validation and updates."""

    @staticmethod
    def _should_use_explicit_counts(
        arrived_children_count: int | None,
        arrived_guardians_count: int | None,
    ) -> bool:
        has_children = arrived_children_count is not None
        has_guardians = arrived_guardians_count is not None
        if has_children != has_guardians:
            raise DataValidationError(
                "Both arrivedChildrenCount and arrivedGuardiansCount "
                "must be provided together."
            )
        return has_children and has_guardians

    @staticmethod
    def _apply_explicit_arrived_counts(
        enrolment: Enrolment,
        arrived_children_count: int,
        arrived_guardians_count: int,
        attended=UNSET,
    ) -> None:
        if arrived_children_count < 0 or arrived_guardians_count < 0:
            raise DataValidationError("Arrived participant counts cannot be negative.")
        if arrived_children_count > enrolment.booked_children_count:
            raise DataValidationError(
                f"Arrived children count ({arrived_children_count}) cannot exceed "
                f"booked children count ({enrolment.booked_children_count})."
            )
        if arrived_guardians_count > enrolment.booked_guardians_count:
            raise DataValidationError(
                f"Arrived guardians count ({arrived_guardians_count}) cannot exceed "
                f"booked guardians count ({enrolment.booked_guardians_count})."
            )

        derived_attended = (arrived_children_count + arrived_guardians_count) > 0
        if attended is not UNSET and attended is not derived_attended:
            raise DataValidationError(
                "Attended status contradicts the provided arrived participant counts."
            )

        enrolment.arrived_children_count = arrived_children_count
        enrolment.arrived_guardians_count = arrived_guardians_count
        enrolment.attended = derived_attended

    @staticmethod
    def _apply_attended_flag(enrolment: Enrolment, attended) -> None:
        if attended is UNSET:
            raise DataValidationError(
                '"attended" or arrived participant counts are required.'
            )
        if attended is True:
            enrolment.arrived_children_count = enrolment.booked_children_count
            enrolment.arrived_guardians_count = enrolment.booked_guardians_count
        elif attended is False:
            enrolment.arrived_children_count = 0
            enrolment.arrived_guardians_count = 0
        else:
            enrolment.arrived_children_count = None
            enrolment.arrived_guardians_count = None
        enrolment.attended = attended

    @classmethod
    def apply_arrival(
        cls,
        enrolment: Enrolment,
        *,
        attended=UNSET,
        arrived_children_count: int | None = None,
        arrived_guardians_count: int | None = None,
    ) -> Enrolment:
        """
        Validate and apply arrival counts and/or attended status to an enrolment.

        Supports either explicit (arrived_children_count, arrived_guardians_count)
        pairs (deriving `attended = (children + guardians) > 0`), or an `attended`
        boolean/null alone (defaulting counts to booked counts when True, 0 when False,
        and None when None).
        """
        use_explicit_counts = cls._should_use_explicit_counts(
            arrived_children_count, arrived_guardians_count
        )
        with transaction.atomic():
            locked_enrolment = Enrolment.objects.select_for_update(of=("self",)).get(
                pk=enrolment.pk
            )
            if use_explicit_counts:
                cls._apply_explicit_arrived_counts(
                    locked_enrolment,
                    arrived_children_count,
                    arrived_guardians_count,
                    attended=attended,
                )
            else:
                cls._apply_attended_flag(locked_enrolment, attended)

            locked_enrolment.save(
                update_fields=[
                    "attended",
                    "arrived_children_count",
                    "arrived_guardians_count",
                    "updated_at",
                ]
            )

        for field in (
            "extra_children_count",
            "extra_guardians_count",
            "attended",
            "arrived_children_count",
            "arrived_guardians_count",
            "updated_at",
        ):
            setattr(enrolment, field, getattr(locked_enrolment, field))
        return locked_enrolment
