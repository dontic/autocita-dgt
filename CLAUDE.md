# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

AutoCita DGT is a self-hosted Python 3.11 Telegram bot that looks for vehicle-registration ("matriculación") appointments on the Spanish DGT appointment site (`sedeclave.dgt.gob.es/WEB_CITE_CONSULTA`) and books one for the user. It talks to the site with plain HTTP requests (no browser).

It's being rebuilt step by step (branch `feat/revamp-3.0`). All 6 steps of the spec below are implemented. Booking and cancelling over plain HTTP were verified against the live site on 2026-12-21 (`dgt.py` level; the full bot loop hasn't booked yet).

## Commands

Dependencies are managed with uv (`pyproject.toml` / `uv.lock`). There is no test suite, linter config, or build step; code is formatted with Black (configured in the devcontainer).

```bash
uv sync                      # install deps into .venv
cp .env.template .env        # then fill it in (loaded via python-dotenv)
uv run python -m autocita    # run the bot (long polling)
docker build -t autocita-dgt .
docker compose up -d         # run the published image dontic/autocita-dgt:latest
```

## Configuration

Env vars, read in `autocita/config.py`:

- `TELEGRAM_BOT_TOKEN` (required).
- `TELEGRAM_ALLOWED_IDS`: comma-separated numeric Telegram user IDs; empty allows everyone.
- `AVAILABILITY_CHECK_WAIT_TIME_MINUTES`: default 10.
- `DEBUG`: `true` (any case) enables debug logs for our loggers. The `telegram` logger stays at INFO, and `httpx`/`httpcore` at WARNING because Telegram API URLs contain the bot token.

## Architecture

- `autocita/__main__.py` — entry point: load config, set up logging, create the database, run the bot with `run_polling`.
- `autocita/dgt.py` — the DGT site client (httpx + BeautifulSoup, no browser). `DgtSession` replays the JSF flow (see DGT site notes); `office_availability(office_id, until)` opens a fresh session on an office's calendar and returns its enabled days plus the session, which can then fetch a day's times with `available_times`, click one with `open_applicant_form` and book it with `request_appointment`. `cancel_appointment` cancels one in a fresh session. `_press` clicks a button the way its `onclick` does (JSF AJAX, PrimeFaces AJAX or a plain submit). Raises `DgtUnavailable` on 5xx/network errors, `DgtRejected` (with the site's messages; `pending_appointment` for "cita pendiente") when the site refuses a booking or cancellation, and `DgtError` when a page isn't what it expects.
- `autocita/search.py` — `find_slot` walks a request's offices in priority order (skipping offices that can't beat the existing appointment under `OFFICE_PRIORITY`/`OFFICE_AND_DATE_PRIORITY`) and returns the first suitable slot (the earliest suitable day at the first office that has one, at its earliest time, or the time closest to the request's preferred time when it has one) with its open session. `SearchManager._book` books it in that session: it requests the new appointment first, and only when the DGT refuses it with "cita pendiente" cancels the user's DB appointment and requests it again, so a booking that fails for another reason doesn't cost the old appointment. A pending appointment the DB doesn't know about stops the search (the user is asked to tell the bot about it with /start); other refusals are reported and the search goes on. Every message about a found slot that wasn't booked (refusals and site errors alike) links to the DGT site so the user can book it by hand. On success it saves the appointment, marks the request `booked` and stops. `SearchManager` runs one asyncio task per searching user, holds a global lock so only one check hits the DGT at a time, sleeps `AVAILABILITY_CHECK_WAIT_TIME_MINUTES` between cycles, warns the user after 3 failed cycles in a row, stops when the date range has passed, and resumes `searching` requests on boot (`post_init`); shutdown cancels the tasks but leaves them `searching`.
- `autocita/db.py` — SQLite at `data/autocita.db` (a Docker volume), stdlib `sqlite3` with one short-lived connection per call (`create_appointment`/`cancel_appointment` record bookings); `init_db` adds columns newer versions need to existing databases (`_migrate`). Tables: `users` (keyed by Telegram user ID), `booking_requests` (office IDs as a JSON array by priority, date range, optional preferred time, optional strategy, status `pending`/`searching`/`booked`/`stopped`; creating one stops the user's previous active request) and `appointments` (`booked`/`cancelled`). "Today" is Europe/Madrid.
- `autocita/telegram_bot.py` — the `/start` `ConversationHandler` (python-telegram-bot v22): reuse or enter personal data → pick offices (one message with a button per office; tap order = priority, tapping again removes) → date range → optional preferred time (`HH:MM`, or a "Me da igual" button) → if the DB has no upcoming appointment for the user, ask whether they booked one themselves and, if so, its office (one button per office), date and time (the time is needed to cancel it) → if they have an appointment (DB or just entered), ask for a strategy (`OFFICE_PRIORITY` / `DATE_PRIORITY` / `OFFICE_AND_DATE_PRIORITY`) → save the entered appointment (if any) and a booking request, and start its search. `/start` mid-conversation restarts it, and `/cancel` ends it. `/stop` stops the search and `/status` shows the search and the upcoming appointment. A group -1 `TypeHandler` rejects users not in `TELEGRAM_ALLOWED_IDS`. Conversation state is kept in memory only.
- `autocita/matching.py` — `Slot` plus the rules for a found slot: `is_acceptable` (listed office, within the date range) and `pick_time` (the earliest of a day's times, or the closest to the preferred time, earlier on a tie) and `is_improvement` (beats the existing appointment under the request's strategy; `OFFICE_PRIORITY` needs a strictly more preferred office, `DATE_PRIORITY` a strictly earlier date, `OFFICE_AND_DATE_PRIORITY` a strictly more preferred office on the same date or earlier; an existing appointment at an unlisted office ranks below every listed office).
- `autocita/validation.py` — parsing for names, DNI/NIE (check letter verified), email, dates (`DD/MM/YYYY`), times (`HH:MM`).
- `autocita/offices.py` — DGT office ID → name (the values of the office `<select>` on the site).

## DGT site notes

- Every `.faces` request needs a `;jsessionid=x` path suffix, **redirects included** (the client follows redirects itself to add it). Without it the DGT's cache serves a stale page, possibly another user's session (e.g. a different office).
- The site answers HTTP 500 "En este momento no se puede atender su petición" for minutes at a time (seen 2–12 min), apparently after a burst of requests from one IP (~25–80 requests in a few minutes). The client waits 1.5–3s before each request; don't make it faster, and keep scratch experiments small.
- It's a JSF/MyFaces + PrimeFaces app: every POST carries the form's fields plus the current `javax.faces.ViewState`; dropdowns and calendar buttons are JSF AJAX requests (`Faces-Request: partial/ajax`, `javax.faces.source`/`partial.execute`/`partial.render`/`behavior.event`) answering a `<partial-response>` whose `<update>`s replace page elements and carry the new ViewState.
- The flow, from `paginas/inicio.faces`: office select `formselectorCentro:j_id_2i` (AJAX `change`; the JSF IDs are brittle, it was `j_id_2h` before 2026-10) → "El horario de atencion al cliente esta completo" means no slots → area select `formselectorCentro:idAreaSelector` (AJAX `valueChange`; codes vary by office, e.g. `MAT` Matriculación de vehículos, `VEH` Vehículos, `CYV` Conductores / Vehículos, `CVS` Conductores / Vehículos / Sanciones, so `match_area` matches by name) → submit button `formselectorCentro:j_id_2t` ("Continuar", 302 to `catalogo.faces`) → the procedure's "Pedir cita" link, a MyFaces link submitted as the `tramites` form plus `tramites:_idcl=<link id>` → `cita.faces`.
- On `cita.faces`, no capacity shows up as a script `PF('sinCapacidad').show()` (and no calendar). Otherwise `formcita:calendarioJefatura` shows one month (header like "enero 2027", opening on the first month with availability); enabled days are `div.cite-calendario-dias input[type=submit]` with the day number as value; `«`/`»` page months. Day, time and arrow buttons are AJAX `action` events with `execute=formcita` and `render="formcita:calendarioJefatura formcita:horasJefatura"`; the day's times are the enabled `div.cite-horas input[type=submit]` in `formcita:horasJefatura`.
- The entry page loads reCAPTCHA v3 into a hidden `g-recaptcha-response` field outside the forms. The steps up to the calendar don't need it; booking might.
- Booking: clicking a time is an AJAX request answering a whole new page (a `javax.faces.ViewRoot` update, with the ViewState in its own update): the applicant form `formulario` (`solicitud.faces`) with `nombre`, `apellido1` (the whole last name goes here), `app2`, `nif` (AJAX `valueChange` validation rendering `formulario:mensajes`), `asistente` radio, `email`, `telef`, a `terminosYCondiciones` checkbox (new since the Chrome version) and a `g-recaptcha-response` field **inside the form** (v3, action `inicio`), which the DGT accepted empty (2026-12-21). "Solicitar cita" (`formulario:enviarFormulario`) is AJAX rendering `@form`; success is "tu cita ha sido solicitada" and errors are in `div.alert-danger`. DGT allows one pending appointment per person: "Tienes al menos una cita pendiente… (cita: 1)". It's checked on submit, not by the NIF AJAX, and seemingly on the **email** too: two different DNIs with an email that had an appointment were both refused. To cancel one, use the "Consulta o modifica tus citas" form (`forminicio`: `idCentro`, `calendarInput` `DD/MM/YYYY`, `doi`, plain submit "Buscar", no captcha) on the entry page → `gestion.faces` with form `formgestion`, where `#seccionGlobal` lists each appointment ("DD/MM/YYYY, HH:MM") → "Anular cita" (only opens a PrimeFaces dialog) → the dialog's plain submit `input[value=Aceptar]` (e.g. `formgestion:items:0:j_id_3c`; the page has other "Aceptar" buttons, like one leading to the Cl@ve login) → "Tu cita del día … ha sido anulada". The old nodriver implementation is in git history (`dgt_availability_checker.py` at commit `3b6a4ad`).

## Logic Specification

### 1. Initialization

When the user executes the `/start` command:

1. Check whether the user already exists in the database.
2. If the user exists:
   - Ask whether they want to reuse their existing personal data.
   - If yes, skip personal data intake and proceed to booking data intake.
   - If no, proceed to personal data intake.
3. If the user does not exist, proceed to personal data intake.

### 2. Personal Data Intake

Request the following information from the user:

- `first_name`
- `last_name`
- `dni`
- `email`

Once all personal data has been collected, proceed to booking data intake.

### 3. Booking Data Intake

Request the following booking preferences:

- `office_list`: List of acceptable offices, ordered by priority, with the most preferred office first.
- `init_date`: Earliest acceptable appointment date.
- `end_date`: Latest acceptable appointment date.
- `preferred_time` (optional): Time of day to aim for. On the chosen day, book the available time closest to it; without one, book the earliest.

Once all booking preferences have been collected, check whether the user already has an upcoming appointment.

### 4. Existing Appointment Check

If the user does not have an upcoming appointment, proceed directly to the availability search.

If the user already has an upcoming appointment, ask them to select one of the following optimization strategies:

- `OFFICE_PRIORITY`: Find an appointment at a higher-priority office.
- `DATE_PRIORITY`: Find an appointment at an earlier date.
- `OFFICE_AND_DATE_PRIORITY`: Find an appointment at a higher-priority office only if the appointment is also at an earlier date.

Compare potential appointments against the user's existing appointment using the selected strategy.

All candidate appointments must fall within the specified date range and belong to one of the offices in `office_list`.

### 5. Availability Search

Start a continuous availability search loop.

During each iteration:

1. Search for available appointments.
2. Filter appointments according to the user's booking preferences.
3. If the user already has an appointment, apply their selected optimization strategy.
4. Check whether a suitable appointment has been found.

If no suitable appointment is found:

- Wait `WAIT_MINUTES` minutes.
- Restart the availability search.
- Repeat indefinitely until a suitable appointment is found or the booking process is stopped.

If a suitable appointment is found, proceed to appointment booking.

### 6. Appointment Booking

Before booking the new appointment, check again whether the user has an upcoming appointment.

- If the user has an existing upcoming appointment, cancel it before booking the new appointment.
- If the user does not have an upcoming appointment, book the new appointment directly.

Once the new appointment has been successfully booked:

1. Save the appointment information to the database.
2. Stop the booking bot for this user.

The booking process is now complete.

## Release

`.github/workflows/build-docker.yml` builds a multi-arch image (`linux/amd64`, `linux/arm64`) and pushes `dontic/autocita-dgt:<version>`, `:<major>.<minor>`, `:<major>` and `:latest` to Docker Hub when a numeric semver tag (e.g. `1.0.1`) is pushed (secrets `DOCKER_USERNAME`/`DOCKER_PASSWORD`). PRs into `main` touching the image only build it. The Dockerfile is two-stage: uv installs the locked deps into `/app/.venv`, and the runtime stage copies only the venv and `autocita/`. Deployment docs live in the README's Deployment section.


## Conventions

- Code, comments, logs and docs are in English; everything the user sees in Telegram (messages, buttons, command descriptions, validation errors) is in Castilian Spanish, addressing the user as "tú"
- Always use conventional commits
- Never coauthor as Claude
- Only perform git push when explicitly ordered