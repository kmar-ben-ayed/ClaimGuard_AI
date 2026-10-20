# ClaimGuard API. Built and started by the docker-compose.yml at the repository root.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN useradd --create-home claimguard && mkdir -p outputs && chown -R claimguard /app
USER claimguard

EXPOSE 8000
CMD ["python", "docker/start.py"]
