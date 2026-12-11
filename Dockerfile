FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PAMERAN_HOST=0.0.0.0 \
    PAMERAN_PORT=8080

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libzbar0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py db.py qr.py ranking.py ./
COPY static ./static

RUN mkdir -p /app/uploads/avatars /app/uploads/groups

EXPOSE 8080

CMD ["python", "app.py"]
