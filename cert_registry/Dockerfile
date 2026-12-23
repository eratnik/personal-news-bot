FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libnss3-tools openssl && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir playwright==1.51.0 && playwright install --with-deps chromium
WORKDIR /app
COPY app.py collector.py api_bridge.py smoke_import.py smoke_fixture.py globalsign-r46-root.pem globalsign-r46-intermediate.pem ./
RUN openssl verify -CAfile globalsign-r46-root.pem globalsign-r46-intermediate.pem \
    && mkdir -p /root/.pki/nssdb \
    && certutil -N --empty-password -d sql:/root/.pki/nssdb \
    && certutil -A -d sql:/root/.pki/nssdb -n 'GlobalSign Root R46' -t 'C,,' -i globalsign-r46-root.pem \
    && certutil -A -d sql:/root/.pki/nssdb -n 'GlobalSign GCC R46 AlphaSSL CA 2025' -t ',,' -i globalsign-r46-intermediate.pem
ENV PYTHONUNBUFFERED=1
CMD ["python", "app.py"]
