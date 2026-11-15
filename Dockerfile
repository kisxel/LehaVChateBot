FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY main.py /app/main.py
RUN addgroup -S bot && adduser -S bot -G bot && mkdir -p /app/data && chown -R bot:bot /app
USER bot
CMD ["python", "/app/main.py"]
