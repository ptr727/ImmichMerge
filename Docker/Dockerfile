# Platforms: images built from main are linux/amd64 and linux/arm64.
# Develop and smoke-test images are linux/amd64 only.
# Every dependency ships a manylinux wheel, so no step compiles native code.
# Build from the repository root: docker build -f Docker/Dockerfile -t immichpeoplemerge:dev .

# Frontend assets are platform independent, so they build once on the build platform.
# The stage stays on an even-numbered (LTS) Node major, so a Dependabot bump onto an odd major is declined and fails the image build tests.
FROM --platform=$BUILDPLATFORM node:25-alpine AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.15-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-editable --compile-bytecode

FROM python:3.15-slim
ARG LABEL_VERSION=0.0.0-dev

LABEL org.opencontainers.image.title="ImmichPeopleMerge" \
      org.opencontainers.image.description="Find and merge similar people in Immich using face-embedding distance." \
      org.opencontainers.image.source="https://github.com/ptr727/ImmichPeopleMerge" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${LABEL_VERSION}"

# The user needs no home directory because the app writes only to /config, /cache, and /tmp.
RUN groupadd --gid 1000 peoplemerge \
    && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin peoplemerge \
    && mkdir /config /cache \
    && chown peoplemerge:peoplemerge /config /cache

COPY --from=builder /app/.venv /app/.venv
COPY --from=frontend /build/frontend/dist /app/static

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PEOPLEMERGE_VERSION=${LABEL_VERSION}

VOLUME ["/config", "/cache"]
EXPOSE 8080
USER peoplemerge

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; from immich_people_merge.config import load_environment; urllib.request.urlopen(f'http://127.0.0.1:{load_environment().port}/healthz', timeout=3)"]

ENTRYPOINT ["python", "-m", "immich_people_merge"]
