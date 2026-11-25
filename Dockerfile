# The bridge is an async I/O relay (it never decodes audio), so it needs no build toolchain.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py bridge.py config.py gradium_client.py llm.py ./

# PORT is what Cloud Run and most PaaS supply; config.py reads PORT, then HTTP_PORT.
ENV PORT=8080
EXPOSE 8080

# Bind every interface: a container's loopback is unreachable from outside it. Uvicorn is
# invoked directly, so BIND_HOST (default 127.0.0.1) does not apply here.
CMD exec uvicorn app:app --host 0.0.0.0 --port ${PORT} --no-access-log
