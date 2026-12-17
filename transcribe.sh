#!/bin/zsh
# Gera, ao lado do vídeo e com o mesmo nome, o áudio mono (.m4a) e a transcrição (.txt); detecta o idioma,
# envia os arquivos para o S3 (se configurado) e dispara os webhooks. Lógica em host/pipeline.py.
# Uso: transcribe.sh <video> [--meeting-json JSON]
ROOT=${0:A:h}
# O Chrome inicia o ajudante com PATH mínimo; o Homebrew vai no fim para não sobrepor o PATH existente.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
for PY in /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  command -v $PY >/dev/null && break
done
exec $PY "$ROOT/host/pipeline.py" "$@"
