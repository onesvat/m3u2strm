FROM node:22-bookworm-slim AS frontend
WORKDIR /build/ui
RUN corepack enable
COPY ui/package.json ui/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY ui/ ./
RUN pnpm build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.24 /uv /uvx /bin/
WORKDIR /app
ENV WEB_UI_HOST=0.0.0.0 WEB_UI_PORT=8476 CONFIG_DIR=/app/config OUTPUT_DIR=/app/vods UI_DIR=/app/ui
COPY pyproject.toml uv.lock ./
COPY backend/ ./backend/
RUN uv sync --locked --no-dev --no-editable
COPY --from=frontend /build/ui/dist/ ./ui/
EXPOSE 8476
CMD ["/app/.venv/bin/m3u2strm", "serve"]
