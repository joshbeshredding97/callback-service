FROM node:22-slim AS web
WORKDIR /w
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
COPY backend/requirements.txt backend/
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend backend
COPY --from=web /w/dist frontend/dist
ENV HOST=0.0.0.0 PORT=8000 DB_PATH=/data/sniper.db
VOLUME /data
EXPOSE 8000
WORKDIR /app/backend
CMD ["python", "-m", "sniper.main"]
