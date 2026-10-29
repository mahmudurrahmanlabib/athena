FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[postgres]" \
 && useradd --create-home --uid 10001 athena \
 && mkdir -p /data /config && chown athena /data

USER athena
WORKDIR /data
ENV ATHENA_CONFIG=/config/athena.yaml
EXPOSE 8088
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=4)"
CMD ["athena", "serve"]
