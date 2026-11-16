FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-install-project --no-dev
COPY src ./src
COPY migrations ./migrations
COPY templates ./templates
COPY rules.yaml synonyms.yaml ./
COPY tests/golden.yaml ./tests/golden.yaml
RUN uv sync --no-dev
