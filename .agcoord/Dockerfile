FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --user-group --create-home --shell /bin/sh runner \
    && install -d -o runner -g runner /opt/agroute-venv /workspace

COPY --from=ghcr.io/astral-sh/uv:0.11.24 /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/agroute-venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=0 \
    PATH="/opt/agroute-venv/bin:/usr/local/bin:/usr/bin:/bin"

COPY --chown=runner:runner pyproject.toml uv.lock /tmp/agroute-deps/

USER runner

RUN cd /tmp/agroute-deps \
    && uv sync --locked --all-extras --no-install-project --no-python-downloads \
    && rm -rf /tmp/agroute-deps /home/runner/.cache/uv \
    && printf '/workspace/src\n' > /opt/agroute-venv/lib/python3.12/site-packages/agroute-workspace.pth \
    && printf '#!/opt/agroute-venv/bin/python\nimport sys\nfrom agroute.cli import main\nif __name__ == "__main__":\n    sys.exit(main())\n' > /opt/agroute-venv/bin/agr \
    && chmod 0755 /opt/agroute-venv/bin/agr

WORKDIR /workspace
