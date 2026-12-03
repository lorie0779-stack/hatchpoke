# hatchpoke 後端（FastAPI + Claude 出題）→ Fly.io
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py auth.py .

# Fly 對應 fly.toml 的 internal_port = 8000
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
