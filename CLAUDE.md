# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

AutoCita DGT is a self-hosted Python 3.11 Telegram bot that looks for vehicle-registration ("matriculación") appointments on the Spanish DGT appointment site (`sedeclave.dgt.gob.es/WEB_CITE_CONSULTA`) and books one for the user. It talks to the site with plain HTTP requests (no browser).

It's being rebuilt step by step (branch `feat/revamp-3.0`). Done: the SQLite database, the `/start` conversation that collects personal data and booking preferences, and the existing-appointment check with its optimization strategy. Still to do: the availability search loop, and cancelling + booking on the DGT site.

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
- `autocita/db.py` — SQLite at `data/autocita.db` (a Docker volume), stdlib `sqlite3` with one short-lived connection per call. Tables: `users` (keyed by Telegram user ID), `booking_requests` (office IDs as a JSON array by priority, date range, optional strategy, status `pending`/`searching`/`booked`/`stopped`; creating one stops the user's previous active request) and `appointments` (`booked`/`cancelled`). "Today" is Europe/Madrid.
- `autocita/telegram_bot.py` — the `/start` `ConversationHandler` (python-telegram-bot v22): reuse or enter personal data → pick offices (one message with a button per office; tap order = priority, tapping again removes) → date range → if the user has an upcoming appointment in the DB, ask for a strategy (`OFFICE_PRIORITY` / `DATE_PRIORITY` / `OFFICE_AND_DATE_PRIORITY`) → save a booking request. `/start` mid-conversation restarts it, and `/cancel` ends it. A group -1 `TypeHandler` rejects users not in `TELEGRAM_ALLOWED_IDS`. Conversation state is kept in memory only.
- `autocita/matching.py` — `Slot` plus the rules for a found slot: `is_acceptable` (listed office, within the date range) and `is_improvement` (beats the existing appointment under the request's strategy; `OFFICE_PRIORITY` needs a strictly more preferred office, `DATE_PRIORITY` a strictly earlier date, `OFFICE_AND_DATE_PRIORITY` a strictly more preferred office on the same date or earlier; an existing appointment at an unlisted office ranks below every listed office).
- `autocita/validation.py` — parsing for names, DNI/NIE (check letter verified), email, dates (`DD/MM/YYYY`).
- `autocita/offices.py` — DGT office ID → name (the values of the office `<select>` on the site).

## DGT site notes

- Always request `.faces` pages with a `;jsessionid=x` path suffix (e.g. `paginas/inicio.faces;jsessionid=x`). Without it the DGT serves a stale cached page with no session.
- It's a JSF/PrimeFaces app: every POST needs the session cookies plus the page's `javax.faces.ViewState`. Several steps are `jsf.ajax.request` partial updates (`render:'@form'`).
- The entry page loads reCAPTCHA v3 into a hidden `g-recaptcha-response` field that sits outside the forms. A later step (likely the final submit) may require it.
- The flow, as the old Chrome-based version drove it: select an office in `formselectorCentro:j_id_2i` (was `j_id_2h` before 2026-10; these JSF IDs are brittle) → "El horario de atencion al cliente esta completo" means no slots → pick the area (matriculación, falling back to vehículos, then generales) → continue → `a[title='Presencial']` → a *visible* "sin capacidad de citación" dialog means no capacity (the text is always in the DOM; only `aria-hidden="false"` counts) → calendar → slot → applicant form (whole last name goes in `apellido1`) → "Solicitar cita", where success is "tu cita ha sido solicitada" and errors are in `div.alert-danger`.
- DGT allows one pending appointment per person ("cita pendiente" error). To cancel one, use the "Consulta o modifica tus citas" form (`forminicio`) on the entry page → "Anular cita" → "Aceptar", then check for "ha sido anulada".
- The old nodriver implementation is in git history (`dgt_availability_checker.py` at commit `3b6a4ad`) if more detail is needed.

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

`.github/workflows/build-docker.yml` builds and pushes `dontic/autocita-dgt:<tag>` and `:latest` to Docker Hub when a numeric semver tag (e.g. `1.0.1`) is pushed.


## Conventions

- Always use conventional commits
- Never coauthor as Claude
- Only perform git push when explicitly ordered