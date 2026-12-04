FROM python:3.12.16-alpine3.24

ARG TARGETARCH=amd64
ARG RELEASE_VERSION=dev
ARG VCS_REF=unknown
ARG SKOPEO_ALPINE_VERSION=1.20.1-r2
ARG HELM_VERSION=v4.3.2
ARG HELM_SHA256_AMD64=d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983
ARG HELM_SHA256_ARM64=df31cb61680ef728f82c770e5280dd565617bee6b039d37e85c677288be4bbb0
# Windows archive digest is distinct from the Linux one; never reuse it.
ARG HELM_SHA256_WINDOWS_AMD64=77c5c782aaef1abbfafe75b88412d2b6df8e4a36d14522273397f0d02c6ecc29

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

RUN set -eux; \
    case "${TARGETARCH}" in \
        amd64) helm_arch='amd64'; helm_sha="${HELM_SHA256_AMD64}" ;; \
        arm64) helm_arch='arm64'; helm_sha="${HELM_SHA256_ARM64}" ;; \
        *) echo "Unsupported TARGETARCH for Helm: ${TARGETARCH}" >&2; exit 2 ;; \
    esac; \
    archive="helm-${HELM_VERSION}-linux-${helm_arch}.tar.gz"; \
    python -c "import urllib.request; urllib.request.urlretrieve('https://get.helm.sh/${archive}', '/tmp/${archive}')"; \
    printf '%s  %s\n' "${helm_sha}" "/tmp/${archive}" | sha256sum -c -; \
    tar -xzf "/tmp/${archive}" -C /tmp; \
    install -m 0755 "/tmp/linux-${helm_arch}/helm" /usr/local/bin/helm; \
    rm -rf "/tmp/${archive}" "/tmp/linux-${helm_arch}"; \
    helm version --short | grep -F "${HELM_VERSION}"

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
