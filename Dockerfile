FROM python:3.12-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.15 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg antiword git \
    && rm -rf /var/lib/apt/lists/*
ENV KASUMI_HOME=/var/lib/kasumi \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/app/.venv/bin:$PATH
WORKDIR /app
RUN mkdir -p /var/lib/kasumi && chown 10001:10001 /var/lib/kasumi && chmod 700 /var/lib/kasumi
COPY --from=builder /app/.venv /app/.venv
USER 10001:10001
ENTRYPOINT ["kasumi"]
CMD ["run"]
