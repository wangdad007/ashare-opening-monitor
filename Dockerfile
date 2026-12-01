FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY ashare_monitor /app/ashare_monitor
COPY config.json config.live.json /app/
RUN useradd --uid 10001 --create-home monitor && mkdir -p /app/data /app/reports && chown -R monitor:monitor /app
USER monitor
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1
VOLUME ["/app/data", "/app/reports"]
CMD ["python", "-m", "ashare_monitor", "--config", "/app/config.live.json", "daemon"]
