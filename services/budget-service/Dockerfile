FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY services/budget-service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY services/budget-service/budget_service ./budget_service

EXPOSE 8003
CMD ["python", "-m", "uvicorn", "budget_service.main:app", "--host", "0.0.0.0", "--port", "8003"]
