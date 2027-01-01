FROM node:22-slim AS frontend
WORKDIR /build
COPY frontend/web/package*.json ./
RUN npm ci
COPY frontend/web/ ./
RUN VITE_API_URL=/ npm run build

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BMTC_IMMUTABLE_DATABASE=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY data/ATTRIBUTION.md ./data/ATTRIBUTION.md
COPY data/mappings ./data/mappings
COPY data/snapshot ./data/snapshot
RUN cat data/snapshot/*.gzpart | gzip -dc > data/bmtc.sqlite && sha256sum -c data/snapshot/sha256.txt && rm -r data/snapshot
COPY --from=frontend /build/dist ./frontend/web/dist
CMD ["sh", "-c", "exec uvicorn app.hosted:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
