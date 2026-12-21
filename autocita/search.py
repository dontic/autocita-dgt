"""The availability search: a loop per user that checks the DGT site for a slot.

Each searching booking request gets an asyncio task. A cycle walks the request's
offices in priority order and stops at the first slot that suits it; with no slot,
the task sleeps AVAILABILITY_CHECK_WAIT_TIME_MINUTES and tries again. Only one
cycle talks to the DGT site at a time, so several users don't add up to more
traffic than the site tolerates.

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
from autocita.matching import Slot, is_acceptable, is_improvement, office_rank
from autocita.offices import OFFICES

logger = logging.getLogger("autocita.search")

# Tell the user the site is failing after this many failed cycles in a row
FAILURES_BEFORE_NOTICE = 3

# With the suffix that gets past the DGT's cache, as in the client
BOOKING_SITE_URL = (
    "https://sedeclave.dgt.gob.es/WEB_CITE_CONSULTA/paginas/inicio.faces;jsessionid=x"
)


def _suits(
    request: db.BookingRequest, existing: db.Appointment | None, slot: Slot
) -> bool:
    if existing:
        return is_improvement(request, existing, slot)
    return is_acceptable(request, slot)


async def find_slot(
    request: db.BookingRequest, existing: db.Appointment | None
) -> Slot | None:
    """The first suitable slot, checking offices in priority order.

    On each office the earliest suitable day wins, at its earliest time.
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
                    return Slot(office_id, day, times[0])
        finally:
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
            slot = None
            try:
                async with self.dgt_lock:
                    logger.info("Checking availability for request %s", request.id)
                    slot = await find_slot(request, existing)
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
                if slot:
                    await self._found(request, slot)
                    return
                logger.info("Request %s: nothing suitable this time", request.id)

            await asyncio.sleep(self.wait_minutes * 60)

    async def _found(self, request: db.BookingRequest, slot: Slot) -> None:
        # Booking (step 6) isn't automatic yet: tell the user and stop
        db.set_booking_request_status(request.id, db.RequestStatus.STOPPED)
        self.tasks.pop(request.telegram_id, None)
        logger.info(
            "Request %s: found %s at office %s", request.id, slot, slot.office_id
        )
        await self._notify(
            request.telegram_id,
            "🎉 <b>¡He encontrado una cita!</b>\n\n"
            f"{html.escape(OFFICES.get(slot.office_id, str(slot.office_id)))}\n"
            f"<b>{slot.date:%d/%m/%Y}</b> a las <b>{slot.time:%H:%M}</b>\n\n"
            "Todavía no puedo reservarla por ti, así que resérvala en la "
            f'<a href="{BOOKING_SITE_URL}">web de la DGT</a> antes de que lo haga '
            "otra persona. He dejado de buscar; envía /start para buscar de nuevo.",
        )
