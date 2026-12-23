FROM python:3.13-slim AS base
RUN pip install --no-cache-dir uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# The referee's image holds no agent code, so it can't share any.
FROM base AS referee
COPY referee referee
USER nobody
CMD ["python", "-m", "referee.main"]

FROM base AS app
COPY . .
USER nobody
