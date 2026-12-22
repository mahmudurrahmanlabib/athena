# Athena's browser service: headless Chromium behind a filtering proxy (docs/DEPLOYMENT.md, "The browser").
# python:3.12-slim, pinned by digest (the same base as Athena's own image)
FROM python:3.12-slim@sha256:37fc60d303cb9294d3718b5b48998a0210bb1c73611c1399ef5eb7964c0536e5

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PLAYWRIGHT_BROWSERS_PATH=/opt/browsers

WORKDIR /app
COPY requirements.lock ./
# libatomic1: Playwright's own Node needs it, and the slim image doesn't have it.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
 && pip install --require-hashes -r requirements.lock \
 && playwright install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --no-create-home --uid 10001 browser
COPY athena_browser ./athena_browser

USER browser
# The container's disk is read-only when compose starts it: what Chromium writes goes to /tmp, in memory.
ENV HOME=/tmp
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=4)"
CMD ["python", "-m", "athena_browser"]
