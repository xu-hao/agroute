FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.24 /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/agroute-venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=0 \
    PATH="/opt/agroute-venv/bin:/usr/local/bin:/usr/bin:/bin"

COPY pyproject.toml uv.lock /tmp/agroute-deps/

RUN cd /tmp/agroute-deps \
    && uv sync --locked --all-extras --no-install-project --no-python-downloads \
    && rm -rf /tmp/agroute-deps /root/.cache/uv

WORKDIR /workspace
