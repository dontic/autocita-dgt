"""Decide whether an available slot is worth booking for a booking request."""

from dataclasses import dataclass
from datetime import date, time

from autocita.db import Appointment, BookingRequest, Strategy


@dataclass(frozen=True)
class Slot:
    """An available appointment slot found on the DGT site."""

    office_id: int
    date: date
    time: time


def is_acceptable(request: BookingRequest, slot: Slot) -> bool:
    """Whether the slot is at one of the request's offices and within its dates."""
    return (
        slot.office_id in request.office_ids
        and request.init_date <= slot.date <= request.end_date
    )


def office_rank(request: BookingRequest, office_id: int) -> int:
    """0 for the most preferred office; offices not in the request rank after all."""
    try:
        return request.office_ids.index(office_id)
    except ValueError:
        return len(request.office_ids)


def is_improvement(request: BookingRequest, existing: Appointment, slot: Slot) -> bool:
    """Whether the slot beats the existing appointment under the request's strategy.

    The slot must also be acceptable for the request. An existing appointment at an
    office the request doesn't list counts as lower priority than any listed office.
    """
    if not is_acceptable(request, slot):
        return False

    better_office = office_rank(request, slot.office_id) < office_rank(
        request, existing.office_id
    )
    earlier_date = slot.date < existing.date

    match request.strategy:
        case Strategy.OFFICE_PRIORITY:
            return better_office
        case Strategy.DATE_PRIORITY:
            return earlier_date
        case Strategy.OFFICE_AND_DATE_PRIORITY:
            # A more preferred office is worth it on the same day too, never later
            return better_office and slot.date <= existing.date
        case _:
            raise ValueError(f"Request {request.id} has no strategy")


def pick_time(request: BookingRequest, times: list[time]) -> time:
    """The time to book among a day's free times (in order): the earliest, or the
    closest to the request's preferred time (the earlier one on a tie)."""
    if not request.preferred_time:
        return times[0]
    wanted = request.preferred_time.hour * 60 + request.preferred_time.minute
    return min(times, key=lambda t: (abs(t.hour * 60 + t.minute - wanted), t))
