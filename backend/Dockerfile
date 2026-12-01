FROM python:3.12.16-slim-trixie

ARG TARGETARCH=amd64
ARG RELEASE_VERSION=dev
ARG VCS_REF=unknown
ARG SKOPEO_DEBIAN_VERSION=1.18.0+ds1-1+b5
ARG HELM_VERSION=v3.22.1
ARG HELM_SHA256_AMD64=896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea
ARG HELM_SHA256_ARM64=4c29e286b279d170fa048ddfc3e4e83dcd069ca9c52102766ba672d7149e694d

LABEL org.opencontainers.image.title="Harbor Transfer Portal backend" \
      org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_VERSION=${RELEASE_VERSION} \
    HOME=/home/htp

RUN set -eux; \
    apt-get update; \
    apt-get upgrade -y --no-install-recommends; \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        fonts-dejavu-core \
        gzip \
        skopeo="${SKOPEO_DEBIAN_VERSION}" \
        tar; \
    rm -rf /var/lib/apt/lists/*; \
    test -f /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf; \
    skopeo --version | grep -F '1.18.0'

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

RUN groupadd --gid 10001 htp \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/htp htp

WORKDIR /app
COPY backend/requirements-runtime.lock ./requirements-runtime.lock
COPY backend/pyproject.toml ./pyproject.toml
COPY backend/app ./app
COPY backend/alembic.ini ./alembic.ini
COPY backend/alembic ./alembic
COPY backend/docker-entrypoint.sh /usr/local/bin/harbor-transfer-portal-entrypoint
RUN python -m pip install --no-cache-dir -r requirements-runtime.lock \
    && python -m pip install --no-cache-dir --no-deps --no-build-isolation . \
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
