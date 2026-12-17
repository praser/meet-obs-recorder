#!/bin/zsh
# Gera, ao lado do vídeo e com o mesmo nome, o áudio mono (.m4a) e a transcrição (.txt).
# Uso: transcribe.sh <video>
set -uo pipefail
setopt extendedglob

ROOT=${0:A:h}
# O Chrome inicia o ajudante com PATH mínimo; o Homebrew vai no fim para não sobrepor o PATH existente.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
# Configuração do serviço (qualquer API no formato OpenAI). Prioridade: ambiente > arquivo > padrão.
STT_CONFIG=${STT_CONFIG:-$HOME/.config/meet-obs-recorder/stt.env}
if [[ -r $STT_CONFIG ]]; then
  # Lido linha a linha (não executado): só chaves STT_*, comentários com #, aspas opcionais.
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ '^[[:space:]]*(STT_[A-Z_]+)=(.*)$' ]] || continue
    key=${match[1]}
    value=${match[2]}
    value=${value%%[[:space:]]##\#*}
    value=${${value##[[:space:]]##}%%[[:space:]]##}
    [[ $value == \"*\" || $value == \'*\' ]] && value=${value:1:-1}
    [[ -z ${(P)key+set} ]] && typeset -g "$key=$value"
  done < "$STT_CONFIG"
fi
STT_URL=${STT_URL:-https://stt.praser.nl/v1/audio/transcriptions}
STT_MODEL=${STT_MODEL:-Systran/faster-whisper-large-v3}
STT_STREAM=${STT_STREAM:-true}
STT_API_KEY=${STT_API_KEY:-}
STT_LANGUAGE=${STT_LANGUAGE:-}

notify() {
  osascript -e 'on run argv' -e 'display notification (item 2 of argv) with title (item 1 of argv)' -e 'end run' \
    "Gravação do Meet" "$1" >/dev/null 2>&1 || true
}

if (( $# != 1 )); then
  print -u2 "Uso: transcribe.sh <video>"
  exit 2
fi

VIDEO=$1
BASE=${VIDEO%.*}
NAME=${BASE:t}
LOGFILE="$BASE.log"

if [[ -e "$BASE.txt" ]]; then
  print "Transcrição já existe: $BASE.txt"
  exit 0
fi

fail() {
  rm -f "$BASE.txt.part"
  notify "Falha na transcrição: $NAME"
  exit 1
}

(
  print "== $(date '+%F %T') $VIDEO"
  ffmpeg -nostdin -v error -y -i "$VIDEO" -vn -ac 1 -c:a aac -b:a 48k "$BASE.m4a" || exit 1
  CURL_ARGS=(-NsS --fail-with-body "$STT_URL" -F "file=@$BASE.m4a" -F "model=$STT_MODEL")
  # Idioma vazio = o serviço detecta.
  [[ -n $STT_LANGUAGE ]] && CURL_ARGS+=(-F "language=$STT_LANGUAGE")
  # A chave vai por arquivo (-H @...) para não aparecer na lista de processos.
  if [[ -n $STT_API_KEY ]]; then
    HEADER_FILE=$(mktemp) || exit 1  # mktemp cria com permissão 600
    trap 'rm -f "$HEADER_FILE"' EXIT
    print -r -- "Authorization: Bearer $STT_API_KEY" > "$HEADER_FILE"
    CURL_ARGS+=(-H "@$HEADER_FILE")
  fi
  if [[ $STT_STREAM == true ]]; then
    curl "${CURL_ARGS[@]}" -F stream=true | python3 "$ROOT/host/sse_to_text.py" > "$BASE.txt.part" || exit 1
  else
    curl "${CURL_ARGS[@]}" -F response_format=text > "$BASE.txt.part" || exit 1
  fi
) 2>> "$LOGFILE" > /dev/null || fail

mv "$BASE.txt.part" "$BASE.txt"
rm -f "$LOGFILE"
notify "Transcrição pronta: $NAME"
