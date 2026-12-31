# Platforms: published images are linux/amd64 and linux/arm64.
# Smoke-test images are linux/amd64 only.
# Every dependency ships a manylinux wheel, so no step compiles native code.
# Build from the repository root: docker build -f Docker/Dockerfile -t immichmerge:dev .

# Frontend assets are platform independent, so they build once on the build platform.
# The stage stays on an even-numbered (LTS) Node major, so a Dependabot bump onto an odd major is declined and fails the image build tests.
FROM --platform=$BUILDPLATFORM node:26-alpine AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
# The page names this version and offers a reload once the server reports another, so both stages take the same argument.
# It has no default here, so a build without one shows no such notice.
ARG LABEL_VERSION
RUN IMMICHMERGE_VERSION="${LABEL_VERSION}" npm run build

FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.15-slim AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-editable --compile-bytecode

FROM scratch AS rotation-model
ADD --checksum=sha256:5f07e08676068e798efc9206f4ca4130dfc6073ad57289cf6b4c9f8805a5069f --chmod=0644 \
    https://huggingface.co/ortusai/rightwayup/resolve/69076d99f16fafbc3d7e12958390972b5f291e81/fast-s224-int8.onnx \
    /rightwayup/fast-s224-int8.onnx
ADD --checksum=sha256:cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30 --chmod=0644 \
    https://huggingface.co/ortusai/rightwayup/resolve/69076d99f16fafbc3d7e12958390972b5f291e81/LICENSE \
    /rightwayup/LICENSE
ADD --checksum=sha256:21b3cba0850eeaf7159ac18b3f80b65d70c90d36718f5ad49ec5accaa0aca07e --chmod=0644 \
    https://huggingface.co/ortusai/rightwayup/resolve/69076d99f16fafbc3d7e12958390972b5f291e81/NOTICE \
    /rightwayup/NOTICE

FROM python:3.15-slim
ARG LABEL_VERSION=0.0.0-dev

LABEL org.opencontainers.image.title="ImmichMerge" \
      org.opencontainers.image.description="Find and merge similar people in Immich using face-embedding distance." \
      org.opencontainers.image.source="https://github.com/ptr727/ImmichMerge" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${LABEL_VERSION}"

# The user needs no home directory because the app writes only to /config, /cache, and /tmp.
RUN groupadd --gid 1000 immichmerge \
    && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin immichmerge \
    && mkdir /config /cache \
    && chown immichmerge:immichmerge /config /cache

COPY --from=builder /app/.venv /app/.venv
COPY --from=frontend /build/frontend/dist /app/static
COPY --from=rotation-model /rightwayup /app/models/rightwayup

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    IMMICHMERGE_VERSION=${LABEL_VERSION} \
    IMMICHMERGE_ROTATION_MODEL=/app/models/rightwayup/fast-s224-int8.onnx

VOLUME ["/config", "/cache"]
EXPOSE 8080
USER immichmerge

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; from immich_merge.config import load_environment; urllib.request.urlopen(f'http://127.0.0.1:{load_environment().port}/healthz', timeout=3)"]

ENTRYPOINT ["python", "-m", "immich_merge"]
