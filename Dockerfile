FROM python:3.13-slim AS base
RUN pip install --no-cache-dir uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Compiled here, because nothing can be written later. Every killed worker is replaced by a new process,
# and that would have to compile everything again.
RUN uv sync --frozen --no-dev --no-cache && python -m compileall -q "$(python -c 'import os; print(os.path.dirname(os.__file__))')" .venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# The referee's image holds no agent code, so it can't share any.
FROM base AS referee
COPY referee referee
RUN python -m compileall -q referee
USER nobody
CMD ["python", "-m", "referee.main"]

FROM base AS app
COPY . .
RUN python -m compileall -q .
USER nobody
