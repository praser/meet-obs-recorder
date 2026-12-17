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
[ "${FAKE_CURL_FAIL:-0}" = 1 ] && { echo "HTTP 502 Bad Gateway" >&2; exit 22; }
printf 'data: {"type":"transcript.text.delta","delta":" Olá, pessoal."}\n\n'
printf 'data: {"type":"transcript.text.done","text":""}\n\n'
SH
cat > $TMP/bin/osascript <<'SH'
#!/bin/sh
echo "osascript $*" >> "$CALLS"
SH
chmod +x $TMP/bin/*

run() { env CALLS=$LOG FAKE_CURL_FAIL=${FAKE_CURL_FAIL:-0} PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$@" >/dev/null 2>&1 }

run_lang() { env CALLS=$LOG STT_LANGUAGE=$STT_LANGUAGE PATH="$TMP/bin:$PATH" zsh "$ROOT/transcribe.sh" "$@" >/dev/null 2>&1 }

VIDEO="$TMP/rec/2026-12-17 14-03 Meet abc-defg-hij (2).mov"
echo video > "$VIDEO"
BASE="${VIDEO%.*}"

run "$VIDEO" || fail "success run exited non-zero"
[[ -f "$BASE.m4a" ]] || fail "m4a missing"
[[ "$(cat "$BASE.txt")" == "Olá, pessoal." ]] || fail "txt content: $(cat "$BASE.txt" 2>&1)"
[[ ! -e "$BASE.txt.part" ]] || fail "part file left behind"
grep -q -- "-vn -ac 1 -c:a aac -b:a 48k" $LOG || fail "ffmpeg args"
grep -q -- "model=Systran/faster-whisper-large-v3" $LOG && grep -q -- "stream=true" $LOG || fail "curl args"
grep -q -- "language=" $LOG && fail "language must be auto-detected by default"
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

run; [[ $? == 2 ]] || fail "no-arg should exit 2"

print PASS
