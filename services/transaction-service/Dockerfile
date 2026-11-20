FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY services/transaction-service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY services/transaction-service/transaction_service ./transaction_service

EXPOSE 8002
CMD ["python", "-m", "uvicorn", "transaction_service.main:app", "--host", "0.0.0.0", "--port", "8002"]
