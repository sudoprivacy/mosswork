ARG MOSSWORK_APP_IMAGE=moss-server:source
FROM node:22-bookworm-slim AS chat-assets
WORKDIR /build/dashboard
COPY dashboard/package*.json ./
COPY dashboard/vendor ./vendor
RUN npm ci --no-audit --no-fund --replace-registry-host=never
COPY dashboard/src ./src
COPY dashboard/vite.enterprise.config.ts dashboard/tsconfig*.json ./
RUN npm run build:enterprise

FROM ${MOSSWORK_APP_IMAGE}
LABEL org.opencontainers.image.title="moss-enterprise"
USER root
WORKDIR /opt/enterprise
COPY services/enterprise/pyproject.toml services/enterprise/uv.lock ./
# Keep Django's pins separate from the server's model and connector dependencies.
RUN uv export --frozen --no-dev --no-emit-project --format requirements-txt -o /tmp/enterprise-requirements.txt \
    && python -m venv --system-site-packages --without-pip /opt/enterprise/venv \
    && echo /app/.venv/lib/python3.12/site-packages > /opt/enterprise/venv/lib/python3.12/site-packages/mosswork.pth \
    && uv pip install --python /opt/enterprise/venv/bin/python --require-hashes -r /tmp/enterprise-requirements.txt
ENV PATH="/opt/enterprise/venv/bin:/app/.venv/bin:${PATH}" \
    PYTHONPATH="/app/src:/app/packages/moss-harness/src:/app/packages/moss-memory/src:/app/packages/moss-browser/src:/app/packages/moss-gateway/src"
COPY services/enterprise/manage.py .
COPY services/enterprise/enterprise ./enterprise
COPY --from=chat-assets /build/services/enterprise/enterprise/static/run-chat ./enterprise/static/run-chat
RUN if [ -f /app/src/octop/dashboard/brand-login.png ]; then cp /app/src/octop/dashboard/brand-login.png /app/src/octop/dashboard/brand-mark.png /app/src/octop/dashboard/favicon.ico ./enterprise/static/; fi
RUN ENTERPRISE_SECRET=build ENTERPRISE_ORIGIN=http://localhost POSTGRES_PASSWORD=build python manage.py collectstatic --noinput
RUN install -d -o 1000 -g 1000 -m 0700 /data/enterprise-workspaces
USER 1000:1000
ENTRYPOINT []
HEALTHCHECK --interval=20s --timeout=5s CMD curl -fsS http://127.0.0.1:8000/health/ready || exit 1
CMD ["sh","-ec","python manage.py migrate --noinput && exec python -m gunicorn --bind 0.0.0.0:8000 --workers 2 --threads 4 --timeout 180 enterprise.wsgi:application"]
