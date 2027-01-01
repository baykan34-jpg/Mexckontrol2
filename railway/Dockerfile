FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY railway/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY railway/worker.py .
COPY railway/backtest.py .
COPY railway/execution_flow.py .
COPY railway/live_execution.py .
EXPOSE 8080
CMD ["python", "worker.py"]
