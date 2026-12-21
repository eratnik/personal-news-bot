FROM python:3.13-slim
RUN pip install --no-cache-dir XlsxWriter==3.2.9
WORKDIR /app
COPY app.py catalog_match.py registry_export.py registry_store.py registry_view.py globalsign-r6-alphassl-2025.pem ./
CMD ["python", "-u", "app.py"]
