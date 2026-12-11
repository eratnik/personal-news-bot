FROM python:3.13-slim
ARG BUILD_VERSION=0.1.18
LABEL io.hass.version="${BUILD_VERSION}" io.hass.type="app" io.hass.arch="aarch64|amd64"
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN PACKAGING_DATA=/tmp/packaging-build-check HA_OPTIONS_PATH=/tmp/no-options.json \
    python -c "import app; db=app.sqlite3.connect(app.DB); assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'; db.close()" \
    && rm -rf /tmp/packaging-build-check
ENV PYTHONUNBUFFERED=1
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8099", "--proxy-headers"]

