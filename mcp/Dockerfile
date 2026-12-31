# Build with: docker build -f mcp/Dockerfile -t lachesis-mcp .
# (Build context must be the repo root.)
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv

# Install exactly what uv.lock pins, checking hashes. --locked fails the build
# if a pyproject.toml has drifted from the lock.
COPY pyproject.toml uv.lock .python-version /src/
COPY mcp/pyproject.toml /src/mcp/
RUN cd /src && UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-cache --package lachesis-mcp
ENV PATH="/src/.venv/bin:$PATH"

COPY mcp/ /app/

ENV PYTHONPATH=/app
EXPOSE 8080

RUN adduser --disabled-password --gecos '' --uid 1000 appuser
USER appuser

CMD ["sh", "-c", "alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
