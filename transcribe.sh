#!/bin/zsh
# Gera, ao lado do vídeo e com o mesmo nome, o áudio mono (.m4a) e a transcrição (.txt).
# Uso: transcribe.sh <video>
set -uo pipefail

ROOT=${0:A:h}
# O Chrome inicia o ajudante com PATH mínimo; o Homebrew vai no fim para não sobrepor o PATH existente.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
STT_URL=${STT_URL:-https://stt.praser.nl/v1/audio/transcriptions}
# Sem STT_LANGUAGE o servidor detecta o idioma; defina (ex.: pt, en) para forçar.
LANG_ARGS=()
[[ -n ${STT_LANGUAGE:-} ]] && LANG_ARGS=(-F "language=$STT_LANGUAGE")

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
  curl -NsS --fail-with-body "$STT_URL" \
    -F "file=@$BASE.m4a" \
    -F model=Systran/faster-whisper-large-v3 \
    "${LANG_ARGS[@]}" \
    -F stream=true \
    | python3 "$ROOT/host/sse_to_text.py" > "$BASE.txt.part" || exit 1
) 2>> "$LOGFILE" > /dev/null || fail

mv "$BASE.txt.part" "$BASE.txt"
rm -f "$LOGFILE"
notify "Transcrição pronta: $NAME"
