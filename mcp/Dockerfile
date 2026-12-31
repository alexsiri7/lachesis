# Build with: docker build -f mcp/Dockerfile -t lachesis-mcp .
# (Build context must be the repo root.)
FROM python:3.12-slim

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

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

CMD ["sh", "-c", "python check_settings.py && alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
