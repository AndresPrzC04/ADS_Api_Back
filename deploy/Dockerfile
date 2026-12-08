# Imagen de producción para ADS_Api_Back (FastAPI + Gunicorn/Uvicorn)
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY app ./app
COPY scripts ./scripts
COPY Obras_db.sql .

RUN useradd -m -u 1000 adsapp && mkdir -p /var/lib/ads/uploads && chown -R adsapp:adsapp /app /var/lib/ads/uploads
USER adsapp

EXPOSE 8000

CMD ["gunicorn", "app.main:app", "-k", "uvicorn.workers.UvicornWorker", "--workers", "4", "--bind", "0.0.0.0:8000", "--timeout", "60"]
