#!/bin/zsh
# Tests transcribe.sh with fake ffmpeg, curl and osascript on PATH.
set -uo pipefail
ROOT=${0:A:h:h}
fail() { print -u2 "FAIL: $1"; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf $TMP' EXIT
mkdir -p $TMP/bin $TMP/rec
LOG=$TMP/calls.log

cat > $TMP/bin/ffmpeg <<'SH'
#!/bin/sh
echo "ffmpeg $*" >> "$CALLS"
for last; do :; done
echo audio > "$last"
SH
cat > $TMP/bin/curl <<'SH'
#!/bin/sh
echo "curl $*" >> "$CALLS"
prev=""
stream=0
verbose=0
for a in "$@"; do
  if [ "$prev" = "-H" ]; then
    case "$a" in @*) echo "header: $(cat "${a#@}")" >> "$CALLS" ;; *) echo "header: $a" >> "$CALLS" ;; esac
  fi
  [ "$prev" = "-K" ] && echo "config: $(cat "$a")" >> "$CALLS"
  [ "$a" = "stream=true" ] && stream=1
  [ "$a" = "response_format=verbose_json" ] && verbose=1
  prev=$a
done
[ "${FAKE_CURL_FAIL:-0}" = 1 ] && { echo "HTTP 502 Bad Gateway" >&2; exit 22; }
if [ $verbose = 1 ]; then
  printf '{"language":"portuguese","text":"amostra"}'
elif [ $stream = 1 ]; then
  printf 'data: {"type":"transcript.text.delta","delta":" Olá, pessoal."}\n\n'
  printf 'data: {"type":"transcript.text.done","text":""}\n\n'
else
  printf 'Texto direto.\n'
fi
SH
cat > $TMP/bin/osascript <<'SH'
#!/bin/sh
echo "osascript $*" >> "$CALLS"
SH
chmod +x $TMP/bin/*

mkdir -p $TMP/home
run() { env HOME=$TMP/home CALLS=$LOG FAKE_CURL_FAIL=${FAKE_CURL_FAIL:-0} PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$@" >/dev/null 2>&1 }

run_lang() { env HOME=$TMP/home CALLS=$LOG STT_LANGUAGE=$STT_LANGUAGE PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$@" >/dev/null 2>&1 }

VIDEO="$TMP/rec/2026-12-17 14-03 Meet abc-defg-hij (2).mov"
echo video > "$VIDEO"
BASE="${VIDEO%.*}"

run "$VIDEO" || fail "success run exited non-zero"
[[ -f "$BASE.m4a" ]] || fail "m4a missing"
[[ "$(cat "$BASE.txt")" == "Olá, pessoal." ]] || fail "txt content: $(cat "$BASE.txt" 2>&1)"
[[ ! -e "$BASE.txt.part" ]] || fail "part file left behind"
grep -q -- "-vn -ac 1 -c:a aac -b:a 48k" $LOG || fail "ffmpeg args"
grep -q -- "model=Systran/faster-whisper-large-v3" $LOG && grep -q -- "stream=true" $LOG || fail "curl args"
grep -q -- "response_format=verbose_json" $LOG || fail "language detection sample missing"
grep -q -- "-t 30" $LOG || fail "sample must be 30 s"
grep "^curl" $LOG | grep -v verbose_json | grep -q -- "language=pt" || fail "detected language not used"
grep -q -- '^config: url = "https://stt.praser.nl/v1/audio/transcriptions"' $LOG || fail "default URL"
grep "^curl" $LOG | grep -q "https://" && fail "URL visible in curl argv"
grep -q "^header:" $LOG && fail "no auth header without key"
grep -q "Transcrição pronta" $LOG || fail "success notification"

: > $LOG
run "$VIDEO" || fail "rerun exited non-zero"
grep -q "^curl" $LOG && fail "rerun should skip when txt exists"

rm "$BASE.txt"; : > $LOG
FAKE_CURL_FAIL=1 run "$VIDEO" && fail "curl failure should exit non-zero"
[[ ! -e "$BASE.txt" && ! -e "$BASE.txt.part" ]] || fail "txt created on failure"
grep -q "502" "$BASE.log" || fail "log missing error"
grep -q "Falha na transcrição" $LOG || fail "failure notification"

rm -f "$BASE.txt" "$BASE.log"; : > $LOG
STT_LANGUAGE=en run_lang "$VIDEO" || fail "run with STT_LANGUAGE failed"
grep -q -- "language=en" $LOG || fail "STT_LANGUAGE not forwarded"
grep -q -- "verbose_json" $LOG && fail "fixed language must skip detection"

# Config file: URL, model, key, stream off; key must not appear in curl's argv.
CFG_DIR=$TMP/home/.config/meet-obs-recorder
mkdir -p $CFG_DIR
cat > $CFG_DIR/stt.env <<'CFG'
# provedor de teste
STT_URL=https://api.example.com/v1/audio/transcriptions
STT_MODEL="whisper-1"
STT_API_KEY=sk-segredo-123   # comentário
STT_STREAM=false
NOT_STT=ignored
CFG
rm -f "$BASE.txt"; : > $LOG
mkdir -p $TMP/tmpd
TMPDIR=$TMP/tmpd env HOME=$TMP/home CALLS=$LOG PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$VIDEO" >/dev/null 2>&1 || fail "config run failed"
[[ -z "$(ls -A $TMP/tmpd)" ]] || fail "header file with key left behind"
grep -q -- "https://api.example.com/v1/audio/transcriptions" $LOG || fail "config URL not used"
grep -q -- "model=whisper-1 " $LOG || fail "config model not used"
grep -q "^header: Authorization: Bearer sk-segredo-123$" $LOG || fail "auth header missing"
grep "^curl" $LOG | grep -q "sk-segredo" && fail "key visible in curl argv"
grep -q -- "response_format=text" $LOG || fail "non-stream must ask for text"
grep -q -- "stream=true" $LOG && fail "stream should be off"
[[ "$(cat "$BASE.txt")" == "Texto direto." ]] || fail "non-stream txt: $(cat "$BASE.txt")"

# Environment overrides the file.
rm -f "$BASE.txt"; : > $LOG
env HOME=$TMP/home CALLS=$LOG STT_MODEL=outro STT_STREAM=true PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$VIDEO" >/dev/null 2>&1 || fail "override run failed"
grep -q -- "model=outro " $LOG && grep -q -- "stream=true" $LOG || fail "env did not override file"
[[ "$(cat "$BASE.txt")" == "Olá, pessoal." ]] || fail "override txt"

# STT_CONFIG points to another file.
print 'STT_URL=https://outro.example/v1/audio/transcriptions' > $TMP/alt.env
rm -f "$BASE.txt"; : > $LOG
env HOME=$TMP/home CALLS=$LOG STT_CONFIG=$TMP/alt.env PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$VIDEO" >/dev/null 2>&1 || fail "STT_CONFIG run failed"
grep -q -- "https://outro.example" $LOG || fail "STT_CONFIG ignored"
rm -rf $CFG_DIR

run; [[ $? == 2 ]] || fail "no-arg should exit 2"

print PASS
