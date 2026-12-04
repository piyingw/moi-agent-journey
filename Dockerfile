# Stable runtime following PR #23393's official Python Worker lifecycle.
ARG WORKER_BASE
FROM ${WORKER_BASE}
USER root
WORKDIR /opt/moi-journey-runtime
COPY runtime ./runtime
COPY requirements-functional.txt requirements-feishu.txt ./
COPY .runtime ./.runtime
RUN python -c "import sys; assert sys.version_info[:2] == (3, 12), 'Python 3.12 required'" \
    && python -m venv .venv/journey \
    && .venv/journey/bin/python -m pip install --no-cache-dir -r requirements-functional.txt \
    && chmod -R a+rX,a-w /opt/moi-journey-runtime
WORKDIR /app/workers/python-worker
USER pyworker
