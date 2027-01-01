FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 10001 --create-home signal-matin \
    && mkdir -p /app/output /config \
    && chown signal-matin:signal-matin /app/output \
    && ln -s /config/.env /app/.env

COPY main.py .
COPY src/ src/

USER signal-matin
EXPOSE 8844
ENTRYPOINT ["python", "main.py"]
CMD ["serve", "--host", "0.0.0.0"]
