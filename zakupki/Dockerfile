FROM python:3.13-alpine
RUN pip install --no-cache-dir PyYAML==6.0.3 openpyxl==3.1.5 tzdata==2025.2
WORKDIR /app
COPY monitor.py .
COPY stock_import.py .
COPY inventory.py .
COPY stock_norms.py .
COPY allocation.py .
COPY stock_export.py .
COPY norm_excel.py .
COPY stock_delivery.py .
COPY inventory_views.py .
COPY registry_match.py .
ENV HA_INGRESS=1 BIND=0.0.0.0 PYTHONUNBUFFERED=1
CMD ["python", "monitor.py"]
