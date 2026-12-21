# syntax=docker/dockerfile:1

# ---- Build stage: install the locked dependencies into a virtualenv ----
FROM python:3.11-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-dev --no-install-project

# ---- Runtime stage: Python, the virtualenv and the code (no uv) ----
FROM python:3.11-slim

# Booking dates are compared against "today" in Spain, where the DGT offices are
ENV TZ=Europe/Madrid \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY autocita ./autocita

# SQLite database with users, booking requests and appointments
VOLUME ["/app/data"]

CMD ["python", "-m", "autocita"]
