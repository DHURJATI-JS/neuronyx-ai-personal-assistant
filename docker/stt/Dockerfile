# NEURONYX speech-to-text (faster-whisper). Build: docker compose --profile stt build stt
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/models \
    WHISPER_MODEL=small \
    PORT=9000

RUN pip install --no-cache-dir "faster-whisper>=1.1" "av>=12" "numpy>=1.26" \
    && useradd --create-home --uid 10001 nyx \
    && mkdir -p /models && chown nyx:nyx /models

WORKDIR /app
COPY server.py /app/server.py
USER nyx
EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s CMD python -c "import urllib.request,json,sys; sys.exit(0 if json.load(urllib.request.urlopen('http://127.0.0.1:9000/health'))['ready'] else 1)"
CMD ["python", "/app/server.py"]
