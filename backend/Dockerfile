# Common locked-source Helm builder for Docker and Native Edition.
FROM --platform=$BUILDPLATFORM golang:1.27.5-bookworm AS helm-builder
ARG TARGETARCH=amd64
RUN apt-get update && apt-get install -y --no-install-recommends python3 git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/native/helm-security/ /opt/htp-helm/
RUN python3 /opt/htp-helm/build.py --os linux --arch "${TARGETARCH}" --out /out/helm

FROM python:3.12.16-alpine3.24

ARG TARGETARCH=amd64
ARG RELEASE_VERSION=dev
ARG VCS_REF=unknown
ARG SKOPEO_ALPINE_VERSION=1.20.1-r2
ARG HELM_VERSION=v4.3.3
ARG HELM_BUILD_VERSION=v4.3.3+htp.1
# Official upstream archive hashes are reference/provenance only.
# Runtime uses the patched source build, never these upstream binaries.
ARG HELM_SHA256_AMD64=6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656
ARG HELM_SHA256_ARM64=4df87b2eb63600185b960efb3eb16524e4cc50a0165555943639fae4ca462637
# Windows archive digest is distinct from the Linux one; never reuse it.
ARG HELM_SHA256_WINDOWS_AMD64=ba71dfd72058f833fdbda342c8679afe934e5685b453c8adb5eea32ed56b8d18

LABEL org.opencontainers.image.title="Harbor Transfer Portal backend" \
      org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_VERSION=${RELEASE_VERSION} \
    HOME=/home/htp

RUN set -eux; \
    apk upgrade --no-cache; \
    apk add --no-cache \
        ca-certificates \
        font-dejavu \
        gzip \
        skopeo="${SKOPEO_ALPINE_VERSION}" \
        tar; \
    test -f /usr/share/fonts/dejavu/DejaVuSans.ttf; \
    test -f /usr/share/fonts/dejavu/DejaVuSans-Bold.ttf; \
    skopeo --version | grep -F '1.20.1'

COPY --from=helm-builder /out/helm /usr/local/bin/helm
COPY --from=helm-builder /out/helm.provenance.json /usr/local/share/htp/helm.provenance.json
RUN set -eux; \
    helm version --short | grep -F "${HELM_BUILD_VERSION}"; \
    python -c "import hashlib,json; p=json.load(open('/usr/local/share/htp/helm.provenance.json')); assert p['sha256']==hashlib.sha256(open('/usr/local/bin/helm','rb').read()).hexdigest()"

RUN addgroup -g 10001 htp \
    && adduser -D -u 10001 -G htp -h /home/htp htp

WORKDIR /app
COPY backend/requirements-runtime.lock ./requirements-runtime.lock
COPY backend/pyproject.toml ./pyproject.toml
COPY backend/app ./app
COPY backend/alembic.ini ./alembic.ini
COPY backend/alembic ./alembic
COPY backend/docker-entrypoint.sh /usr/local/bin/harbor-transfer-portal-entrypoint
RUN python -m pip install --no-cache-dir --only-binary=:all: --no-deps -r requirements-runtime.lock \
    && python -m pip install --no-cache-dir --no-deps --no-build-isolation . \
    && python -m pip check \
    && sed -i 's/\r$//' /usr/local/bin/harbor-transfer-portal-entrypoint \
    && chmod 0755 /usr/local/bin/harbor-transfer-portal-entrypoint

RUN mkdir -p \
        /app/data/database \
        /app/data/packages \
        /app/data/incoming \
        /app/data/outgoing \
        /app/data/logs \
        /app/data/receipts \
        /app/data/tmp \
    && chown -R htp:htp /app /home/htp

USER htp
EXPOSE 8000

ENTRYPOINT ["/usr/local/bin/harbor-transfer-portal-entrypoint"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
