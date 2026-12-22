FROM node:20.19-alpine AS frontend-builder

WORKDIR /app/src/ui/web_ui_server/frontend

COPY src/ui/web_ui_server/frontend/package*.json ./
RUN npm ci

COPY src/ui/web_ui_server/frontend/ ./
RUN npm run build


FROM python:3.11-slim

WORKDIR /app

# Install curl for healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=frontend-builder \
    /app/src/ui/web_ui_server/frontend/dist \
    /app/src/ui/web_ui_server/frontend/dist

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8100/healthz || exit 1

CMD ["python", "run_api.py"]
