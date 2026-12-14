FROM python:3.12-slim
ARG INSTALL_RQDATAC=1
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-rqsdk.txt /app/requirements-rqsdk.txt
RUN if [ "$INSTALL_RQDATAC" = "1" ]; then \
      pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /app/requirements-rqsdk.txt; \
    fi
COPY ashare_monitor /app/ashare_monitor
COPY config.json config.live.json config.rqsdk.example.json /app/
RUN groupadd --gid 10001 monitor && useradd --uid 10001 --gid 10001 --create-home monitor && mkdir -p /app/data /app/reports && chown monitor:monitor /app/data /app/reports
USER monitor
ENV PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Shanghai PYTHONUNBUFFERED=1
VOLUME ["/app/data", "/app/reports"]
CMD ["python", "-m", "ashare_monitor", "--config", "/app/config.live.json", "daemon"]
