FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim
WORKDIR /app
RUN useradd --no-create-home app
COPY --from=build /app/.venv .venv
COPY config config
USER app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PORT=8000
EXPOSE 8000
# One worker: circuit breakers live in memory, so workers would not share them.
CMD exec uvicorn --factory switchyard.app:from_env --host 0.0.0.0 --port $PORT \
    --proxy-headers --no-access-log --timeout-graceful-shutdown 20
