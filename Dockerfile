FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY amazon_invoice_downloader.py .

ENTRYPOINT ["python", "amazon_invoice_downloader.py"]

