# --- Stage 1: Build dependencies ---
FROM ghcr.io/astral-sh/uv:python3.14-alpine@sha256:1c27a79f3dc2ff69be3df0ebc56ece6a417f6ff4b8af0235af081761a7015cd6 AS builder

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
    uv sync --frozen --no-install-project --no-dev \
    && rm -rf /usr/local/lib/python3.14/site-packages/pip \
        /usr/local/lib/python3.14/site-packages/pip-*.dist-info


# --- Stage 2: Final minimal production image ---
FROM python:3.14-alpine@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193 AS runner

WORKDIR /app

# Use a non-root user for security, and remove pip and ensurepip, which the
# runtime does not use: their vendored libraries are fixable high findings
RUN adduser -D -S -u 8888 motu && chown -R motu /app \
    && rm -rf /usr/local/lib/python3.14/site-packages/pip \
        /usr/local/lib/python3.14/site-packages/pip-*.dist-info \
        /usr/local/lib/python3.14/ensurepip \
        /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.14
USER motu

# Copy the installed dependencies from the builder stage
COPY --from=builder /usr/local/lib/python3.14/site-packages /usr/local/lib/python3.14/site-packages

# Copy application code
COPY ./src /app

# Expose ports and define execution entry points
EXPOSE 5000
ENV PYTHONUNBUFFERED=1
ENV MOTU_BRIDGE_API_HOST=0.0.0.0
ENTRYPOINT ["python", "-m", "hypercorn", "api:app"]
CMD ["--config", "file:hypercorn_config.py"]
