FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY snippet.py server.py login.html register.html index.html ./
COPY static ./static

RUN mkdir -p /app/data && chmod 777 /app/data

ENV DB_PATH=/app/data/data.db
ENV PYTHONUNBUFFERED=1

EXPOSE 8080

CMD ["python3", "server.py", "8080"]
