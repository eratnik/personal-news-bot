FROM python:3.13-slim-bookworm
RUN pip install --no-cache-dir playwright==1.51.0 && playwright install --with-deps chromium
WORKDIR /app
COPY app.py collector.py smoke_import.py smoke_fixture.py ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "app.py"]
