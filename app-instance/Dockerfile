FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY runner.py /app/runner.py
RUN mkdir -p /app/instance

EXPOSE 8000

CMD ["uvicorn", "runner:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "info"]