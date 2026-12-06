FROM node:22-bookworm-slim AS web-builder

WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web ./
COPY src/tg_vacancy_bot/data/it_roles.v1.json src/tg_vacancy_bot/data/it_roles.v3.json /src/tg_vacancy_bot/data/
RUN npm run build

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app src ./src
COPY --chown=app:app scripts ./scripts
COPY --from=web-builder --chown=app:app /web/out /app/web
RUN mkdir -p /app/data && chown app:app /app/data

USER app

CMD ["python", "scripts/run_live.py"]
