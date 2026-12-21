# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

AutoCita DGT is a self-hosted Python 3.11 Telegram bot that looks for vehicle-registration ("matriculación") appointments on the Spanish DGT appointment site (`sedeclave.dgt.gob.es/WEB_CITE_CONSULTA`) and books one for the user. It talks to the site with plain HTTP requests (no browser).

It's being rebuilt step by step (branch `feat/revamp-3.0`). Done: the SQLite database and the `/start` conversation that collects personal data and booking preferences. Still to do: checking for an existing appointment and choosing an optimization strategy (`OFFICE_PRIORITY` / `DATE_PRIORITY` / `OFFICE_AND_DATE_PRIORITY`), the availability search loop, and cancelling + booking on the DGT site.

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
- `autocita/telegram_bot.py` — the `/start` `ConversationHandler` (python-telegram-bot v22): reuse or enter personal data → pick offices (one message with a button per office; tap order = priority, tapping again removes) → date range → save a booking request. `/start` mid-conversation restarts it, and `/cancel` ends it. A group -1 `TypeHandler` rejects users not in `TELEGRAM_ALLOWED_IDS`. Conversation state is kept in memory only.
- `autocita/validation.py` — parsing for names, DNI/NIE (check letter verified), email, dates (`DD/MM/YYYY`).
- `autocita/offices.py` — DGT office ID → name (the values of the office `<select>` on the site).

## DGT site notes

- Always request `.faces` pages with a `;jsessionid=x` path suffix (e.g. `paginas/inicio.faces;jsessionid=x`). Without it the DGT serves a stale cached page with no session.
- It's a JSF/PrimeFaces app: every POST needs the session cookies plus the page's `javax.faces.ViewState`. Several steps are `jsf.ajax.request` partial updates (`render:'@form'`).
- The entry page loads reCAPTCHA v3 into a hidden `g-recaptcha-response` field that sits outside the forms. A later step (likely the final submit) may require it.
- The flow, as the old Chrome-based version drove it: select an office in `formselectorCentro:j_id_2i` (was `j_id_2h` before 2026-10; these JSF IDs are brittle) → "El horario de atencion al cliente esta completo" means no slots → pick the area (matriculación, falling back to vehículos, then generales) → continue → `a[title='Presencial']` → a *visible* "sin capacidad de citación" dialog means no capacity (the text is always in the DOM; only `aria-hidden="false"` counts) → calendar → slot → applicant form (whole last name goes in `apellido1`) → "Solicitar cita", where success is "tu cita ha sido solicitada" and errors are in `div.alert-danger`.
- DGT allows one pending appointment per person ("cita pendiente" error). To cancel one, use the "Consulta o modifica tus citas" form (`forminicio`) on the entry page → "Anular cita" → "Aceptar", then check for "ha sido anulada".
- The old nodriver implementation is in git history (`dgt_availability_checker.py` at commit `3b6a4ad`) if more detail is needed.

## Release

`.github/workflows/build-docker.yml` builds and pushes `dontic/autocita-dgt:<tag>` and `:latest` to Docker Hub when a numeric semver tag (e.g. `1.0.1`) is pushed.


## Conventions

- Always use conventional commits
- Never coauthor as Claude
- Only perform git push when explicitly ordered