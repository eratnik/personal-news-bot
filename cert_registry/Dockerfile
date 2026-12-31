FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends openssl tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app.py quality.py models.py alerts.py preview.py throttle.py search.py registry_sync.py collector.py api_bridge.py procurement_export.py export_v2.py smoke_fixture.py globalsign-r46-root.pem globalsign-r46-intermediate.pem ./
RUN openssl verify -CAfile globalsign-r46-root.pem globalsign-r46-intermediate.pem
ENV PYTHONUNBUFFERED=1
CMD ["python", "app.py"]
