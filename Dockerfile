# --- Stage 1: Build dependencies ---
FROM ghcr.io/astral-sh/uv:python3.14-alpine@sha256:e45332f90ff68d9eacd5b165575c484ef339c139597423bf0b455ba08c6cd331 AS builder

# Set working directory and configure environment variables
WORKDIR /app
ENV UV_PYTHON=python3.14
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy
ENV UV_PROJECT_ENVIRONMENT="/usr/local"

# Cache and install dependencies (leverages Docker layer caching)
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-install-project --no-dev


# --- Stage 2: Final minimal production image ---
FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd AS runner

WORKDIR /app

# Use a non-root user for security
RUN adduser -D -S -u 8888 motu && chown -R motu /app
USER motu

# Copy the globally installed packages from the builder stage
COPY --from=builder /usr/local/lib/python3.14/site-packages /usr/local/lib/python3.14/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application code
COPY ./src /app

# Expose ports and define execution entry points
EXPOSE 5000
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "hypercorn", "api:app"]
CMD ["--config", "file:hypercorn_config.py"]
