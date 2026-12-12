# Боевой образ Bybit Spot Martingale Grid Bot для Ubuntu-сервера.
# Python 3.13 — та же минорная ветка, что и рабочее окружение (.venv).
FROM python:3.13-slim

# Логи сразу в `docker logs` (без буферизации), без .pyc внутри контейнера.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# curl нужен для HEALTHCHECK ниже.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Зависимости отдельным слоем: пересобираются только при смене requirements.txt.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Код приложения (без секретов: .env/.venv/логи исключены через .dockerignore).
COPY . .

EXPOSE 5000

# Панель отдаёт gunicorn. ОБЯЗАТЕЛЬНО 1 воркер: торговый поток живёт внутри
# процесса панели и должен существовать в единственном экземпляре. Потоки —
# для параллельных HTTP-запросов панели (/status опрашивается раз в секунду).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:5000/status || exit 1

CMD ["gunicorn", "--workers", "1", "--threads", "8", "--timeout", "120", "--graceful-timeout", "30", "--bind", "0.0.0.0:5000", "wsgi:app"]
