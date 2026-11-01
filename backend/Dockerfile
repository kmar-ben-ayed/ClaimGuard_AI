# ClaimGuard API. Built and started by the docker-compose.yml at the repository root.
# Pinned by digest (security plan Phase 6): a rebuild uses exactly these bytes.
FROM python:3.12-slim@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

WORKDIR /app
COPY requirements.txt requirements.lock requirements-dev.txt ./
# The exact, hash-checked versions from requirements.lock. Test tools only in the test image
# (docker-compose.yml builds it with INSTALL_DEV=true), never in the one that serves the app.
ARG INSTALL_DEV=false
# The base image's own pip has known advisories (pip-audit); the fixed release replaces it first.
# pip is removed once the packages are in: it bundles its own older copies of certifi, msgpack,
# urllib3 and setuptools (pip/_vendor), which the image scan flags, and the running app never
# installs anything. The app's own, patched copies come from requirements.lock.
RUN pip install --no-cache-dir --root-user-action=ignore "pip==26.2" \
 && pip install --no-cache-dir --require-hashes -r requirements.lock \
 && if [ "$INSTALL_DEV" = "true" ]; then pip install --no-cache-dir -r requirements-dev.txt; fi \
 && pip uninstall -y --root-user-action=ignore pip

# pg_dump for the `backup` service only (docker-compose.yml builds it with INSTALL_PG_CLIENT=true).
ARG INSTALL_PG_CLIENT=false
RUN if [ "$INSTALL_PG_CLIENT" = "true" ]; then \
      apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/*; \
    fi

COPY . .
RUN useradd --create-home claimguard && mkdir -p outputs audit-digests /backups && chown -R claimguard /app /backups
USER claimguard

EXPOSE 8000
CMD ["python", "docker/start.py"]
