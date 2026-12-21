"""Read appointment availability from the DGT site with plain HTTP requests.

The site is a JSF (MyFaces + PrimeFaces) app. Walking it means replaying what the
browser would send: every POST carries the form's fields plus the current
javax.faces.ViewState, and dropdowns and calendar buttons are JSF AJAX requests that
answer with partial updates of the page. Two quirks matter:

- Every .faces URL needs a ";jsessionid=x" path suffix, redirects included. Without
  it the DGT's cache serves a stale page, possibly someone else's.
- The site answers HTTP 500 ("En este momento no se puede atender su petición") for
  minutes at a time, apparently when it gets too many requests. Requests are paced,
  and a 500 raises DgtUnavailable so the caller can back off.

The flow for one office: entry page → select the office (AJAX) → select the area
(AJAX) → "Continuar" → the procedure's "Pedir cita" link → calendar page → read the
enabled days of each month, paging with "»" → click a day (AJAX) to get its times.
To book, click a time (AJAX, loads the applicant form) → fill it in → "Solicitar
cita" (AJAX). To cancel, look the appointment up with the entry page's "Consulta o
modifica tus citas" form → "Anular cita" → "Aceptar".
"""

import asyncio
import logging
import random
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, time
from difflib import SequenceMatcher
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup, Tag

logger = logging.getLogger("autocita.dgt")

BASE_URL = "https://sedeclave.dgt.gob.es"
ENTRY_URL = f"{BASE_URL}/WEB_CITE_CONSULTA/paginas/inicio.faces"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Seconds to wait before each request, so we look like a person and don't trip the
# site's limits
REQUEST_DELAY = (1.5, 3.0)
# Months to page through after the first one the calendar shows
MAX_EXTRA_MONTHS = 6

OFFICE_SELECT = "formselectorCentro:j_id_2i"
AREA_SELECT = "formselectorCentro:idAreaSelector"
CONTINUE_BUTTON = "formselectorCentro:j_id_2t"
CALENDAR = "formcita:calendarioJefatura"
HOURS = "formcita:horasJefatura"
APPLICANT_FORM = "formulario"
SUBMIT_APPLICATION = "formulario:enviarFormulario"
LOOKUP_FORM = "forminicio"

BOOKED_TEXT = "tu cita ha sido solicitada"
CANCELLED_TEXT = "ha sido anulada"

# Area names to look for, in order: a specific matriculación area, else a vehicles
# area (e.g. "Vehículos", "Conductores / Vehículos"), else general procedures
AREA_TARGETS = ["matriculacion", "vehiculos", "generales"]
AREA_MATCH_THRESHOLD = 0.8

SPANISH_MONTHS = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}


class DgtError(Exception):
    """The site answered something we didn't expect (it may have changed)."""


class DgtUnavailable(DgtError):
    """The site is down or refusing requests; try again later."""


class DgtRejected(DgtError):
    """The site turned a booking or a cancellation down, saying why."""

    def __init__(self, action: str, messages: list[str]):
        super().__init__(f"{action} rejected: {'; '.join(messages) or 'no message'}")
        self.messages = messages

    @property
    def pending_appointment(self) -> bool:
        """The person already has an appointment (DGT allows only one at a time)."""
        return any("cita pendiente" in normalize(message) for message in self.messages)


@dataclass(frozen=True)
class Applicant:
    """Who the appointment is for, as the applicant form asks."""

    first_name: str
    last_name: str
    dni: str
    email: str


@dataclass
class OfficeAvailability:
    """What an office offers in the months we looked at."""

    office_id: int
    # Why there's nothing to book, if so (e.g. "no capacity")
    unavailable_reason: str | None = None
    days: list[date] = field(default_factory=list)


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(
        "".join(c for c in decomposed if not unicodedata.combining(c)).split()
    )


def match_area(options: dict[str, str]) -> str | None:
    """The value of the area option that fits a matriculación best, or None.

    An option matches a target when one of its words is similar enough to it, so
    "Matriculación de vehículos" matches "matriculacion" and "Conductores /
    Vehículos" matches "vehiculos". Among the matches, the one whose whole text is
    closest to the target wins.
    """
    for target in AREA_TARGETS:
        best_value, best_score = None, None
        for value, text in options.items():
            words = re.findall(r"\w+", normalize(text))
            word_score = max(
                (SequenceMatcher(None, word, target).ratio() for word in words),
                default=0,
            )
            if word_score < AREA_MATCH_THRESHOLD:
                continue
            score = (word_score, SequenceMatcher(None, normalize(text), target).ratio())
            if best_score is None or score > best_score:
                best_value, best_score = value, score
        if best_value is not None:
            return best_value
    return None


def parse_month(text: str) -> tuple[int, int]:
    """(year, month) from a calendar header like "enero 2027"."""
    words = normalize(text).split()
    if len(words) != 2 or words[0] not in SPANISH_MONTHS or not words[1].isdigit():
        raise DgtError(f"Unexpected calendar header {text!r}")
    return int(words[1]), SPANISH_MONTHS[words[0]]


def _with_session_suffix(url: str) -> str:
    """Add ;jsessionid=x to .faces URLs so the DGT's cache is bypassed."""
    parsed = httpx.URL(BASE_URL).join(url)
    if parsed.path.endswith(".faces"):
        parsed = parsed.copy_with(path=parsed.path + ";jsessionid=x")
    return str(parsed)


def _form_fields(form: Tag) -> dict[str, str]:
    """The form's fields as a browser would submit them, without any button."""
    fields = {}
    for element in form.find_all(["input", "select", "textarea"]):
        name = element.get("name")
        if not name or element.has_attr("disabled"):
            continue
        if element.name == "input":
            kind = (element.get("type") or "text").lower()
            if kind in ("submit", "button", "image", "reset", "file"):
                continue
            if kind in ("checkbox", "radio") and not element.has_attr("checked"):
                continue
            fields[name] = element.get("value", "")
        elif element.name == "select":
            option = element.find("option", selected=True)
            fields[name] = option.get("value", option.text) if option else ""
        else:
            fields[name] = element.text
    return fields


class DgtSession:
    """One browsing session on the DGT site: cookies plus the current page."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.page: BeautifulSoup | None = None
        self.viewstate: str | None = None

    # ------------------------------ HTTP plumbing ------------------------------ #

    async def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        await asyncio.sleep(random.uniform(*REQUEST_DELAY))
        url = _with_session_suffix(url)
        logger.debug("%s %s", method, url)
        try:
            response = await self.client.request(method, url, **kwargs)
        except httpx.HTTPError as error:
            raise DgtUnavailable(f"{method} {url} failed: {error!r}") from error
        if response.status_code >= 500:
            raise DgtUnavailable(f"{method} {url} answered {response.status_code}")
        return response

    async def _navigate(self, method: str, url: str, **kwargs) -> None:
        """Request a full page, following redirects, and make it the current page."""
        response = await self._send(method, url, **kwargs)
        for _ in range(5):
            if response.status_code not in (301, 302, 303, 307, 308):
                break
            response = await self._send("GET", response.headers["location"])
        if response.status_code != 200:
            raise DgtError(f"{url} answered {response.status_code}")
        self._load_page(response.text)

    def _load_page(self, text: str, require_viewstate: bool = True) -> None:
        self.page = BeautifulSoup(text, "html.parser")
        viewstate = self.page.find("input", attrs={"name": "javax.faces.ViewState"})
        if viewstate:
            self.viewstate = viewstate["value"]
        elif require_viewstate:
            title = self.page.title.text.strip() if self.page.title else ""
            raise DgtError(f"Page {title!r} has no JSF ViewState")

    def _form(self, form_id: str) -> Tag:
        form = self.page.find("form", id=form_id)
        if not form:
            raise DgtError(f"No form {form_id!r} on the page")
        return form

    async def _submit(self, form_id: str, extra: dict[str, str]) -> None:
        """Submit a form the way a submit button or MyFaces link does."""
        form = self._form(form_id)
        data = {
            **_form_fields(form),
            "javax.faces.ViewState": self.viewstate,
            **extra,
        }
        await self._navigate(
            "POST",
            form["action"],
            content=urlencode(data),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    async def _ajax(
        self,
        form_id: str,
        source: str,
        event: str | None,
        render: str,
        values: dict[str, str] | None = None,
        execute: str | None = None,
    ) -> None:
        """Send a JSF AJAX request and apply its partial updates to the page.

        PrimeFaces requests have no behavior event: pass event=None for them.
        """
        form = self._form(form_id)
        data = {
            **_form_fields(form),
            "javax.faces.ViewState": self.viewstate,
            **(values or {}),
            "javax.faces.source": source,
            "javax.faces.partial.execute": execute or source,
            "javax.faces.partial.render": render,
            "javax.faces.partial.ajax": "true",
        }
        if event:
            data["javax.faces.partial.event"] = event
            data["javax.faces.behavior.event"] = event
        response = await self._send(
            "POST",
            form["action"],
            content=urlencode(data),
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Faces-Request": "partial/ajax",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as error:
            raise DgtError(f"AJAX {source} didn't answer a partial response") from error

        if (error := root.find(".//error")) is not None:
            message = error.findtext("error-message") or error.findtext("error-name")
            raise DgtError(f"AJAX {source} failed: {message}")
        if (redirect := root.find(".//redirect")) is not None:
            await self._navigate("GET", redirect.get("url"))
            return
        for update in root.iter("update"):
            update_id, content = update.get("id"), update.text or ""
            if "javax.faces.ViewState" in update_id:
                self.viewstate = content
            elif update_id == "javax.faces.ViewRoot":
                # A whole new page; its ViewState comes in its own update
                self._load_page(content, require_viewstate=False)
            elif old := self.page.find(id=update_id):
                old.replace_with(BeautifulSoup(content, "html.parser"))

    async def _click(self, button_id: str) -> None:
        """Click a calendar button (a day, a time or the month arrows)."""
        button = self.page.find(id=button_id)
        if not button:
            raise DgtError(f"No button {button_id!r} on the page")
        await self._ajax(
            "formcita",
            source=button_id,
            event="action",
            render=f"{CALENDAR} {HOURS}",
            values={button["name"]: button.get("value", "")},
            execute="formcita",
        )

    async def _press(self, button: Tag, values: dict[str, str] | None = None) -> None:
        """Press a button the way its onclick would: JSF AJAX, PrimeFaces AJAX or a
        plain form submit. values are extra fields to send with the form's own."""
        form = button.find_parent("form")
        if not form or not form.get("id"):
            raise DgtError(f"Button {button.get('id')!r} isn't in a form")
        form_id, source = form["id"], button.get("id") or button.get("name")
        onclick = button.get("onclick", "")
        values = {
            **(values or {}),
            button.get("name") or source: button.get("value", ""),
        }

        def resolve(targets: str) -> str:
            keywords = {"@form": form_id, "@this": source}
            return " ".join(keywords.get(t, t) for t in targets.split()) or source

        if "jsf.ajax.request" in onclick:
            options = dict(re.findall(r"(\w+)\s*:\s*\\?'([^'\\]*)", onclick))
            await self._ajax(
                form_id,
                source=source,
                event=options.get("javax.faces.behavior.event", "action"),
                render=resolve(options.get("render", "")),
                values=values,
                execute=resolve(options.get("execute", "@this")),
            )
        elif "PrimeFaces.ab" in onclick:
            options = dict(re.findall(r"(\w+)\s*:\s*[\"']([^\"']*)", onclick))
            await self._ajax(
                form_id,
                source=options.get("s", source),
                event=None,
                render=resolve(options.get("u", "")),
                values=values,
                execute=resolve(options.get("p", "@all")),
            )
        else:
            await self._submit(form_id, values)

    def _unfilled_fields(self, form_id: str, values: dict[str, str]) -> list[str]:
        """The form's visible fields that values doesn't fill, with their labels,
        to tell which fields a refused form wanted."""
        form = self.page.find("form", id=form_id)
        if not form:
            return []
        fields = []
        for element in form.find_all(["input", "select", "textarea"]):
            name = element.get("name")
            kind = element.get("type", element.name).lower()
            if not name or name in values or kind in ("hidden", "submit", "button"):
                continue
            label = form.find("label", attrs={"for": name}) or form.find(
                "label", attrs={"for": element.get("id")}
            )
            text = " ".join(label.text.split()) if label else ""
            fields.append(f"{name} ({kind}{', ' + repr(text) if text else ''})")
        return list(dict.fromkeys(fields))

    def _messages(self, kind: str = "alert-danger") -> list[str]:
        """The texts of the page's alerts of a kind (alert-danger for errors)."""
        messages = []
        for alert in self.page.select(f"div.alert.{kind}" if kind else "div.alert"):
            items = alert.find_all("li") or [alert]
            messages.extend(" ".join(item.text.split()) for item in items)
        return [message for message in messages if message]

    # --------------------------------- The flow -------------------------------- #

    async def open_calendar(self, office_id: int) -> str | None:
        """Walk from the entry page to the office's calendar.

        Returns why the office has nothing to book, or None if the calendar is open.
        """
        await self._navigate("GET", ENTRY_URL)

        await self._ajax(
            "formselectorCentro",
            source=OFFICE_SELECT,
            event="change",
            render="formselectorCentro",
            values={OFFICE_SELECT: str(office_id)},
        )
        form = self._form("formselectorCentro")
        if "el horario de atencion al cliente esta completo" in normalize(form.text):
            return "the office's schedule is full"

        area_select = form.find("select", id=AREA_SELECT)
        if not area_select:
            raise DgtError("No area selector after selecting the office")
        areas = {
            option["value"]: option.text.strip()
            for option in area_select.find_all("option")
            if option.get("value")
        }
        area = match_area(areas)
        if not area:
            return f"no vehicles area (areas: {', '.join(areas.values())})"
        logger.debug("Office %s: area %s (%s)", office_id, area, areas[area])

        await self._ajax(
            "formselectorCentro",
            source=AREA_SELECT,
            event="valueChange",
            render="formselectorCentro",
            values={AREA_SELECT: area},
        )
        await self._submit("formselectorCentro", {CONTINUE_BUTTON: ""})

        # The catalog lists the area's procedures; each "Pedir cita" link is a
        # MyFaces link that submits the form with its ID in tramites:_idcl
        links = self.page.find_all("a", onclick=re.compile(r"submitForm\('tramites'"))
        if not links:
            return "no procedure to book in the area"
        link = self._pick_procedure(links)
        link_id = re.search(r"submitForm\('tramites','([^']+)'", link["onclick"])[1]
        await self._submit("tramites", {"tramites:_idcl": link_id})

        # Dialogs such as "sin capacidad de citación" are opened by a page script,
        # and then there's no calendar
        dialogs = re.findall(
            r"PF\('(\w+)'\)\.show\(\)",
            " ".join(script.text for script in self.page.find_all("script")),
        )
        if dialogs:
            return f"no capacity ({', '.join(dialogs)})"
        if not self.page.find(id=CALENDAR):
            raise DgtError("No calendar after choosing the procedure")
        return None

    @staticmethod
    def _pick_procedure(links: list[Tag]) -> Tag:
        """The matriculación procedure if the catalog lists several, else the first."""
        if len(links) > 1:
            for link in links:
                # The smallest ancestor that holds just this link is its card
                card = link
                while (
                    card.parent
                    and len(card.parent.find_all("a", onclick=re.compile("submitForm")))
                    == 1
                ):
                    card = card.parent
                if "matricul" in normalize(card.text):
                    return link
        return links[0]

    def _calendar_month(self) -> tuple[tuple[int, int], dict[date, str]]:
        """The month shown and its enabled days, mapped to their button IDs."""
        calendar_div = self.page.find(id=CALENDAR)
        header = calendar_div.select_one("div.cite-calendario-cabecera > div")
        if not header:
            raise DgtError("No calendar header")
        year, month = parse_month(header.text)
        days = {}
        for button in calendar_div.select(
            "div.cite-calendario-dias input[type=submit]"
        ):
            if button.has_attr("disabled"):
                continue
            days[date(year, month, int(button["value"]))] = button["id"]
        return (year, month), days

    async def available_days(self, until: date) -> list[date]:
        """Enabled days from the month the calendar opens on through until's month."""
        found: list[date] = []
        (year, month), days = self._calendar_month()
        found.extend(days)
        for _ in range(MAX_EXTRA_MONTHS):
            if (year, month) >= (until.year, until.month):
                break
            next_button = self.page.find(id=CALENDAR).find(
                "input", attrs={"value": "»"}
            )
            if not next_button or next_button.has_attr("disabled"):
                break
            await self._click(next_button["id"])
            (new_year, new_month), days = self._calendar_month()
            if (new_year, new_month) == (year, month):
                break
            year, month = (new_year, new_month)
            found.extend(days)
        return sorted(found)

    async def available_times(self, day: date) -> list[time]:
        """The free times on a day (the calendar must be showing its month)."""
        (year, month), days = self._calendar_month()
        if (year, month) != (day.year, day.month):
            # Page back or forward to the day's month
            arrow = "»" if (day.year, day.month) > (year, month) else "«"
            for _ in range(MAX_EXTRA_MONTHS + 1):
                button = self.page.find(id=CALENDAR).find(
                    "input", attrs={"value": arrow}
                )
                if not button or button.has_attr("disabled"):
                    break
                await self._click(button["id"])
                (year, month), days = self._calendar_month()
                if (year, month) == (day.year, day.month):
                    break
        if day not in days:
            return []

        await self._click(days[day])
        hours = self.page.find(id=HOURS)
        title = hours.select_one(".titulo") if hours else None
        if not title or day.strftime("%d/%m/%Y") not in title.text:
            raise DgtError(f"The times for {day:%d/%m/%Y} didn't load")
        return sorted(
            time.fromisoformat(button["value"])
            for button in hours.select("div.cite-horas input[type=submit]")
            if not button.has_attr("disabled")
        )

    async def open_applicant_form(self, slot_time: time) -> None:
        """Click a time of the day available_times last showed, which loads the
        applicant form."""
        hours = self.page.find(id=HOURS)
        button = next(
            (
                button
                for button in (
                    hours.select("div.cite-horas input[type=submit]") if hours else []
                )
                if not button.has_attr("disabled")
                and time.fromisoformat(button["value"]) == slot_time
            ),
            None,
        )
        if not button:
            raise DgtError(f"No time {slot_time:%H:%M} to click")
        await self._press(button)
        if not self.page.find("form", id=APPLICANT_FORM):
            raise DgtError("No applicant form after choosing the time")

    async def request_appointment(self, applicant: Applicant) -> list[str]:
        """Fill in the applicant form and click "Solicitar cita".

        Returns the confirmation messages, or raises DgtRejected with the errors
        shown. The second last name and the phone are optional: the whole last name
        goes in the first one. Can be called again after a rejection.
        """
        values = {
            "formulario:nombre": applicant.first_name,
            "formulario:apellido1": applicant.last_name,
            "formulario:app2": "",
            "formulario:nif": applicant.dni,
            "formulario:email": applicant.email,
            "formulario:telef": "",
            "formulario:terminosYCondiciones": "true",
        }
        # Typing the NIF fires an AJAX validation when the field loses focus
        nif = self.page.find("input", id="formulario:nif")
        if not nif:
            raise DgtError("No NIF field in the applicant form")
        await self._ajax(
            APPLICANT_FORM,
            source="formulario:nif",
            event="valueChange",
            render="formulario:mensajes",
            values=values,
            execute=APPLICANT_FORM,
        )
        if errors := self._messages():
            raise DgtRejected("NIF check", errors)

        button = self.page.find(id=SUBMIT_APPLICATION)
        if not button:
            raise DgtError('No "Solicitar cita" button')
        await self._press(button, values)
        if errors := self._messages():
            logger.warning(
                "Booking refused; fields we don't fill: %s",
                ", ".join(self._unfilled_fields(APPLICANT_FORM, values)) or "none",
            )
            if form := self.page.find("form", id=APPLICANT_FORM):
                logger.debug("Refused applicant form: %s", form)
            raise DgtRejected("Booking", errors)
        confirmations = [
            message
            for message in self._messages(kind="")
            if BOOKED_TEXT in message.lower()
        ]
        if not confirmations:
            raise DgtError('No confirmation after "Solicitar cita"')
        return confirmations

    async def cancel_appointment(
        self, office_id: int, day: date, slot_time: time, dni: str
    ) -> None:
        """Look up an appointment from the entry page and cancel it.

        Raises DgtRejected if the site doesn't find it or won't cancel it.
        """
        await self._navigate("GET", ENTRY_URL)
        form = self._form(LOOKUP_FORM)
        search_button = form.find("input", attrs={"type": "submit", "value": "Buscar"})
        if not search_button:
            raise DgtError('No "Buscar" button in the appointment lookup')
        await self._press(
            search_button,
            {
                "forminicio:idCentro": str(office_id),
                "forminicio:calendarInput": day.strftime("%d/%m/%Y"),
                "forminicio:doi": dni,
            },
        )

        # Make sure what was found is this appointment before cancelling it
        details = self.page.find(id="seccionGlobal")
        wanted = f"{day:%d/%m/%Y}, {slot_time:%H:%M}"
        if not details or wanted not in " ".join(details.text.split()):
            raise DgtRejected("Appointment lookup", self._messages() or ["not found"])

        # "Anular cita" only opens a confirmation dialog; its "Aceptar" (a submit
        # in the dialog next to each appointment) cancels. The page has other
        # "Aceptar" buttons, e.g. one that goes to the Cl@ve login.
        accept = None
        for button in details.select("div.ui-dialog input[type=submit][value=Aceptar]"):
            # The closest ancestor showing a date and time is this button's appointment
            item = button.find_parent(
                lambda tag: re.search(r"\d\d/\d\d/\d{4}, \d\d:\d\d", tag.text)
            )
            if item and wanted in " ".join(item.text.split()):
                accept = button
                break
        if not accept:
            raise DgtError('No "Aceptar" button to confirm the cancellation')
        await self._press(accept)
        if not any(CANCELLED_TEXT in m.lower() for m in self._messages(kind="")):
            raise DgtRejected("Cancellation", self._messages() or ["not confirmed"])


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "es-ES,es;q=0.9"},
        follow_redirects=False,
        timeout=30,
    )


async def cancel_appointment(
    office_id: int, day: date, slot_time: time, dni: str
) -> None:
    """Cancel an appointment in a fresh session (see DgtSession.cancel_appointment)."""
    session = DgtSession(new_client())
    try:
        await session.cancel_appointment(office_id, day, slot_time, dni)
    finally:
        await session.client.aclose()


async def office_availability(
    office_id: int, until: date
) -> tuple[OfficeAvailability, DgtSession | None]:
    """Open a fresh session on the office's calendar and list its enabled days.

    Returns the session too, positioned on the calendar, so the caller can ask for
    a day's times; it's None when the office has nothing to book. The caller owns
    the session's client and must close it.
    """
    session = DgtSession(new_client())
    try:
        reason = await session.open_calendar(office_id)
        if reason:
            await session.client.aclose()
            return OfficeAvailability(office_id, unavailable_reason=reason), None
        days = await session.available_days(until)
        return OfficeAvailability(office_id, days=days), session
    except BaseException:
        await session.client.aclose()
        raise
