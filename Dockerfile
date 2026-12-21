FROM python:3.11-slim

# Booking dates are compared against "today" in Spain, where the DGT offices are
ENV TZ=Europe/Madrid \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install uv
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv

# Install dependencies into the system interpreter from the lockfile
ENV UV_PROJECT_ENVIRONMENT=/usr/local \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache

# Copy application code
COPY autocita ./autocita

# SQLite database with users, booking requests and appointments
VOLUME ["/app/data"]

CMD ["python", "-m", "autocita"]
