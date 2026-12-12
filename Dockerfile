# Fore-Sense: predictive maintenance server + dashboard
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONPATH=/app/src
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

COPY requirements-server.txt .
RUN pip install -r requirements-server.txt

COPY src ./src
COPY scripts ./scripts
COPY config ./config
COPY dashboard ./dashboard
COPY models ./models

# Train the models while building the image so the server starts in seconds
RUN python scripts/train.py > /tmp/train.log && tail -15 /tmp/train.log

RUN useradd -m app && mkdir -p data/runtime && chown -R app /app
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/healthz')"
CMD ["sh", "-c", "exec uvicorn pdm.api.app:app --app-dir src --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
