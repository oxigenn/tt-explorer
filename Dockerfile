FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    NODE_BIN=node \
    TT_CHROME=/usr/bin/chromium

# Node + Chromium для браузерного фетчера подписок/подписчиков
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm chromium ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY package.json .
RUN npm install --omit=dev

COPY snippet.py server.py login.html register.html index.html tt_list_fetch.js ./
COPY static ./static

RUN mkdir -p /app/data && chmod 777 /app/data

ENV DB_PATH=/app/data/data.db

EXPOSE 8080

CMD ["python3", "server.py", "8080"]
