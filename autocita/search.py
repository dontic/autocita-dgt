"""The availability search: a loop per user that checks the DGT site for a slot
and books it.

Each searching booking request gets an asyncio task. A cycle walks the request's
offices in priority order and stops at the first slot that suits it, which it books
right away in the same DGT session; with no slot (or a failed booking), the task
sleeps AVAILABILITY_CHECK_WAIT_TIME_MINUTES and tries again. Only one cycle talks to
the DGT site at a time, so several users don't add up to more traffic than the site
tolerates.

The DGT allows one pending appointment per person. To replace the user's
appointment, the new one is requested first: the DGT refuses it ("cita pendiente"),
the old one is cancelled, and the new one is requested again. That way the old one
isn't cancelled when the new one can't be booked for another reason.

A request's status is the source of truth: "searching" requests are resumed when
the bot starts, and stopping a search sets it to "stopped".
"""

import asyncio
import html
import logging
from datetime import time

from telegram.constants import ParseMode
from telegram.ext import Application

from autocita import db, dgt
from autocita.matching import (
    Slot,
    is_acceptable,
    is_improvement,
    office_rank,
    pick_time,
)
from autocita.offices import OFFICES

logger = logging.getLogger("autocita.search")

# Tell the user the site is failing after this many failed cycles in a row
FAILURES_BEFORE_NOTICE = 3

# With the suffix that gets past the DGT's cache, as in the client
BOOKING_SITE_URL = (
    "https://sedeclave.dgt.gob.es/WEB_CITE_CONSULTA/paginas/inicio.faces;jsessionid=x"
)
# Added to every message about a found slot that wasn't booked
MANUAL_BOOKING = (
    f'Puedes intentar reservarla tú en la <a href="{BOOKING_SITE_URL}">web de la '
    "DGT</a>."
)


def _suits(
    request: db.BookingRequest, existing: db.Appointment | None, slot: Slot
) -> bool:
    if existing:
        return is_improvement(request, existing, slot)
    return is_acceptable(request, slot)


def _slot_text(office_id: int, day, slot_time) -> str:
    office = html.escape(OFFICES.get(office_id, f"oficina {office_id}"))
    return f"<b>{day:%d/%m/%Y}</b> a las <b>{slot_time:%H:%M}</b>, {office}"


async def find_slot(
    request: db.BookingRequest, existing: db.Appointment | None
) -> tuple[Slot, dgt.DgtSession] | None:
    """The first suitable slot, checking offices in priority order.

    On each office the earliest suitable day wins, at its earliest time or, if
    the request has a preferred time, the time closest to it. Returns
    the slot with the DGT session showing its day's times, ready to book it; the
    caller must close the session's client.
    """
    for office_id in request.office_ids:
        if (
            existing
            and request.strategy
            in (db.Strategy.OFFICE_PRIORITY, db.Strategy.OFFICE_AND_DATE_PRIORITY)
            and office_rank(request, office_id)
            >= office_rank(request, existing.office_id)
        ):
            # Offices are in priority order: none from here on can be better
            logger.debug("Request %s: no more preferred office to check", request.id)
            break

        availability, session = await dgt.office_availability(
            office_id, until=request.end_date
        )
        if not session:
            logger.info(
                "Request %s: office %s has nothing (%s)",
                request.id,
                office_id,
                availability.unavailable_reason,
            )
            continue
        found = False
        try:
            logger.info(
                "Request %s: office %s has days %s",
                request.id,
                office_id,
                [day.isoformat() for day in availability.days],
            )
            for day in availability.days:
                # Suitability depends on the office and the day, not the time
                if not _suits(request, existing, Slot(office_id, day, time(0))):
                    continue
                times = await session.available_times(day)
                if times:
                    found = True
                    return Slot(office_id, day, pick_time(request, times)), session
        finally:
            if not found:
                await session.client.aclose()
    return None


class SearchManager:
    def __init__(self, application: Application, wait_minutes: int):
        self.application = application
        self.wait_minutes = wait_minutes
        self.tasks: dict[int, asyncio.Task] = {}
        self.dgt_lock = asyncio.Lock()

    def is_searching(self, telegram_id: int) -> bool:
        task = self.tasks.get(telegram_id)
        return bool(task and not task.done())

    def start(self, request: db.BookingRequest) -> None:
        """Start (or restart) the search for a request, replacing the user's last."""
        self._cancel_task(request.telegram_id)
        db.set_booking_request_status(request.id, db.RequestStatus.SEARCHING)
        self.tasks[request.telegram_id] = asyncio.create_task(
            self._run(request.id), name=f"search-{request.id}"
        )
        logger.info("Started searching for request %s", request.id)

    def stop(self, telegram_id: int) -> db.BookingRequest | None:
        """Stop the user's search. Returns the request that was stopped, if any."""
        self._cancel_task(telegram_id)
        request = db.get_active_booking_request(telegram_id)
        if request:
            db.set_booking_request_status(request.id, db.RequestStatus.STOPPED)
            logger.info("Stopped searching for request %s", request.id)
        return request

    def resume_all(self) -> None:
        """Restart the searches that were running when the bot last stopped."""
        for request in db.get_booking_requests_with_status(db.RequestStatus.SEARCHING):
            self.start(request)

    async def shutdown(self) -> None:
        """Cancel the tasks but keep the requests "searching" to resume them."""
        tasks = [task for task in self.tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()

    def _cancel_task(self, telegram_id: int) -> None:
        task = self.tasks.pop(telegram_id, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _notify(self, telegram_id: int, text: str) -> None:
        try:
            await self.application.bot.send_message(
                telegram_id,
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("Couldn't message user %s", telegram_id)

    async def _run(self, request_id: int) -> None:
        failures = 0
        while True:
            request = db.get_booking_request(request_id)
            if not request or request.status != db.RequestStatus.SEARCHING:
                return
            if request.end_date < db.today():
                db.set_booking_request_status(request.id, db.RequestStatus.STOPPED)
                await self._notify(
                    request.telegram_id,
                    "Tu rango de fechas ha pasado sin encontrar cita, "
                    "así que he dejado de buscar. Envía /start para buscar de nuevo.",
                )
                return

            existing = db.get_upcoming_appointment(request.telegram_id)
            done = False
            try:
                async with self.dgt_lock:
                    logger.info("Checking availability for request %s", request.id)
                    found = await find_slot(request, existing)
                    if found:
                        slot, session = found
                        try:
                            done = await self._book(request, slot, session)
                        finally:
                            await session.client.aclose()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                failures += 1
                if isinstance(error, dgt.DgtUnavailable):
                    logger.warning(
                        "Request %s: DGT site unavailable: %s", request.id, error
                    )
                else:
                    logger.exception(
                        "Request %s: availability check failed", request.id
                    )
                if failures == FAILURES_BEFORE_NOTICE:
                    await self._notify(
                        request.telegram_id,
                        "⚠️ No he podido consultar la web de la DGT las últimas "
                        f"{FAILURES_BEFORE_NOTICE} veces. Seguiré intentándolo.",
                    )
            else:
                if failures >= FAILURES_BEFORE_NOTICE:
                    await self._notify(
                        request.telegram_id, "✅ La web de la DGT vuelve a funcionar."
                    )
                failures = 0
                if done:
                    self.tasks.pop(request.telegram_id, None)
                    return
                logger.info("Request %s: nothing booked this time", request.id)

            await asyncio.sleep(self.wait_minutes * 60)

    async def _book(
        self, request: db.BookingRequest, slot: Slot, session: dgt.DgtSession
    ) -> bool:
        """Book the slot, replacing the user's appointment if they have one.

        Returns whether the search is over (booked, or can't go on by itself).
        Errors from the site (other than a refusal) are reported to the user with
        a link to book by hand, and propagate as failed cycles.
        """
        try:
            return await self._try_book(request, slot, session)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._notify(
                request.telegram_id,
                f"He encontrado una cita "
                f"({_slot_text(slot.office_id, slot.date, slot.time)}), pero la "
                f"reserva ha fallado por un error de la web de la DGT. "
                f"{MANUAL_BOOKING}\n\nSigo buscando.",
            )
            raise

    async def _try_book(
        self, request: db.BookingRequest, slot: Slot, session: dgt.DgtSession
    ) -> bool:
        telegram_id = request.telegram_id
        slot_text = _slot_text(slot.office_id, slot.date, slot.time)
        logger.info("Request %s: booking %s", request.id, slot)

        user = db.get_user(telegram_id)
        applicant = dgt.Applicant(user.first_name, user.last_name, user.dni, user.email)
        # Look again right before booking: the appointment may have changed
        existing = db.get_upcoming_appointment(telegram_id)
        if existing and not _suits(request, existing, slot):
            logger.info("Request %s: the slot no longer beats %s", request.id, existing)
            return False

        await session.open_applicant_form(slot.time)
        cancelled = None
        try:
            confirmations = await session.request_appointment(applicant)
        except dgt.DgtRejected as rejection:
            if not rejection.pending_appointment:
                logger.warning("Request %s: %s", request.id, rejection)
                await self._notify(
                    telegram_id,
                    f"He encontrado una cita ({slot_text}), pero la DGT no me ha "
                    f"dejado reservarla: {html.escape('; '.join(rejection.messages))}"
                    f"\n\n{MANUAL_BOOKING}\n\nSigo buscando.",
                )
                return False
            if not existing:
                # An appointment the user didn't tell us about: we can't
                # cancel what we don't know
                logger.warning(
                    "Request %s: the user has a pending appointment we didn't book",
                    request.id,
                )
                db.set_booking_request_status(request.id, db.RequestStatus.STOPPED)
                await self._notify(
                    telegram_id,
                    f"He encontrado una cita ({slot_text}), pero la DGT dice que "
                    "ya tienes una cita pendiente que no conozco, así que no puedo "
                    "cambiarla. Envía /start y dime cuál es para que la cambie por "
                    "una mejor, o anúlala y reserva la nueva tú mismo en la "
                    f'<a href="{BOOKING_SITE_URL}">web de la DGT</a>.\n\n'
                    "He dejado de buscar.",
                )
                return True

            logger.info("Request %s: cancelling appointment %s", request.id, existing)
            old_text = _slot_text(existing.office_id, existing.date, existing.time)
            try:
                await dgt.cancel_appointment(
                    existing.office_id, existing.date, existing.time, user.dni
                )
            except dgt.DgtError as error:
                logger.warning(
                    "Request %s: couldn't cancel appointment %s: %s",
                    request.id,
                    existing.id,
                    error,
                )
                await self._notify(
                    telegram_id,
                    f"He encontrado una cita mejor ({slot_text}), pero no he podido "
                    f"anular la que tienes ({old_text}), así que la mantengo. "
                    "Si prefieres la nueva, anula la tuya y resérvala tú en la "
                    f'<a href="{BOOKING_SITE_URL}">web de la DGT</a>.'
                    "\n\nSigo buscando.",
                )
                return False
            db.cancel_appointment(existing.id)
            cancelled = existing

            # From here on the user has no appointment until the new one is booked
            try:
                confirmations = await session.request_appointment(applicant)
            except Exception as error:
                logger.exception(
                    "Request %s: cancelled %s but couldn't book %s",
                    request.id,
                    existing.id,
                    slot,
                )
                reason = (
                    "; ".join(error.messages)
                    if isinstance(error, dgt.DgtRejected)
                    else "error de la web de la DGT"
                )
                await self._notify(
                    telegram_id,
                    f"⚠️ He anulado tu cita ({old_text}) para reservar una mejor "
                    f"({slot_text}), pero la reserva nueva ha fallado: "
                    f"{html.escape(reason)}.\n\n<b>Ahora no tienes cita.</b> "
                    f"{MANUAL_BOOKING}\n\nSigo buscando.",
                )
                return False

        if existing and not cancelled:
            # The DGT took the new one, so the old one was no longer pending there
            logger.info(
                "Request %s: appointment %s wasn't pending on the DGT site",
                request.id,
                existing.id,
            )
            db.cancel_appointment(existing.id)
        db.create_appointment(telegram_id, slot.office_id, slot.date, slot.time)
        db.set_booking_request_status(request.id, db.RequestStatus.BOOKED)
        logger.info("Request %s: booked %s", request.id, slot)

        lines = [f"✅ <b>¡Cita reservada!</b>\n\n{slot_text}"]
        if cancelled:
            lines.append(f"He anulado tu cita anterior ({old_text}).")
        lines.extend(html.escape(message) for message in confirmations)
        lines.append("He dejado de buscar; envía /start para buscar otra.")
        await self._notify(telegram_id, "\n\n".join(lines))
        return True
