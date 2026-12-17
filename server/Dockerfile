# Imagem do serviço (web e worker usam a mesma). Contexto de build: a RAIZ do repositório,
# porque o serviço importa host/ (s3, pipeline, webhooks):
#   docker compose -f server/docker-compose.yml build
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/host

# ffmpeg: extrai o áudio; curl: o host/pipeline.py chama o STT por curl.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY host/ /app/host/
COPY server/ /app/server/
# Instala o serviço com as dependências do server/pyproject.toml.
RUN pip install /app/server

# Sem root. /data (SQLite) e /work (temporários do worker) são volumes: o Docker
# copia o dono destas pastas para o volume novo.
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin meet \
    && install -d -o meet -g meet /data /work
USER meet

ENV DB_PATH=/data/meetcloud.db \
    TMP_DIR=/work

EXPOSE 8080
# Sobrescrito pelo compose (web e worker).
CMD ["python", "-m", "meetcloud.worker"]
