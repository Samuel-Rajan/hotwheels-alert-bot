# Same bot, for an always-on machine (a small VPS, a Raspberry Pi, an Indian-region cloud VM...).
#   docker build -t hotwheels-bot .
#   docker run -d --restart unless-stopped --name hotwheels-bot \
#     -e TELEGRAM_BOT_TOKEN=... -e TELEGRAM_CHAT_ID=... -e PINCODE=... -v hotwheels-data:/data hotwheels-bot
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && playwright install --with-deps chromium
COPY *.py ./
ENV DB_PATH=/data/inventory.db MAX_RUNTIME_MIN=0 SCAN_PAUSE_SECONDS=8 PYTHONUNBUFFERED=1
VOLUME /data
CMD ["python", "main.py"]
