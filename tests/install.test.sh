#!/bin/zsh
# Runs install.sh against a fake HOME and fake pgrep.
set -uo pipefail
ROOT=${0:A:h:h}
fail() { print -u2 "FAIL: $1"; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf $TMP' EXIT
FAKE_HOME=$TMP/home
CFG_DIR="$FAKE_HOME/Library/Application Support/obs-studio/plugin_config/obs-websocket"
mkdir -p "$CFG_DIR" $TMP/bin
print '{"alerts_enabled": false, "auth_required": true, "first_load": false, "server_enabled": false, "server_password": "segredo", "server_port": 4455}' > "$CFG_DIR/config.json"
print '#!/bin/sh\nexit ${FAKE_PGREP:-1}' > $TMP/bin/pgrep && chmod +x $TMP/bin/pgrep

run_install() { env HOME=$FAKE_HOME FAKE_PGREP=${FAKE_PGREP:-1} PATH="$TMP/bin:$PATH" zsh "$ROOT/install.sh" >/dev/null 2>&1 </dev/null }

run_install || fail "install exited non-zero"

python3 -c "import json,sys; c=json.load(open(sys.argv[1])); assert c['server_enabled'] is True and c['server_password']=='segredo' and c['server_port']==4455, c" "$CFG_DIR/config.json" || fail "config not updated correctly"

MANIFEST="$FAKE_HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts/dev.local.meet_obs_recorder.json"
[[ -f $MANIFEST ]] || fail "host manifest missing"
ID=$(node "$ROOT/scripts/extension-id.mjs" "$ROOT/extension/manifest.json")
python3 -c "import json,sys,os; m=json.load(open(sys.argv[1])); assert m['allowed_origins']==['chrome-extension://'+sys.argv[2]+'/'], m; assert m['type']=='stdio' and m['name']=='dev.local.meet_obs_recorder'; assert os.access(m['path'], os.X_OK), m['path']" "$MANIFEST" "$ID" || fail "host manifest wrong"

LAUNCHER=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['path'])" "$MANIFEST")
RESP=$(python3 -c "import json,struct,sys; d=json.dumps({'cmd':'get-config'}).encode(); sys.stdout.buffer.write(struct.pack('<I',len(d))+d)" | HOME=$FAKE_HOME "$LAUNCHER" | tail -c +5)
[[ $RESP == *'"password": "segredo"'* ]] || fail "launcher did not answer get-config: $RESP"

STT_ENV="$FAKE_HOME/.config/meet-obs-recorder/stt.env"
[[ -f $STT_ENV ]] || fail "stt.env not created"
[[ $(stat -f %Lp "$STT_ENV") == 600 ]] || fail "stt.env must be 600"
grep -q "^STT_URL=https://stt.praser.nl/v1/audio/transcriptions$" "$STT_ENV" || fail "stt.env default URL"
grep -q "^STT_STREAM=true$" "$STT_ENV" || fail "stt.env default stream"

HOOKS="$FAKE_HOME/.config/meet-obs-recorder/webhooks.json"
[[ -f $HOOKS ]] || fail "webhooks.json not created"
[[ $(stat -f %Lp "$HOOKS") == 600 ]] || fail "webhooks.json must be 600"
python3 -c "import json,sys; c=json.load(open(sys.argv[1])); assert c=={'storage': None, 'webhooks': []}, c" "$HOOKS" || fail "webhooks.json default content"

BEFORE=$(cat "$CFG_DIR/config.json" "$MANIFEST" | shasum)
run_install || fail "second install failed"
AFTER=$(cat "$CFG_DIR/config.json" "$MANIFEST" | shasum)
[[ $BEFORE == $AFTER ]] || fail "second install changed files"
print 'STT_MODEL=meu-modelo' > "$STT_ENV"
run_install || fail "third install failed"
[[ "$(cat "$STT_ENV")" == "STT_MODEL=meu-modelo" ]] || fail "install overwrote stt.env"
print '{"webhooks": [{"url": "x"}]}' > "$HOOKS"
run_install || fail "fourth install failed"
[[ "$(cat "$HOOKS")" == '{"webhooks": [{"url": "x"}]}' ]] || fail "install overwrote webhooks.json"

# Modo nuvem: sem cloud.env e sem variáveis/TTY, nada é criado.
CLOUD_ENV="$FAKE_HOME/.config/meet-obs-recorder/cloud.env"
[[ ! -e $CLOUD_ENV ]] || fail "cloud.env must not be created without URL and key"
MEET_CLOUD_URL=https://meet.exemplo.com run_install || fail "install with URL only failed"
[[ ! -e $CLOUD_ENV ]] || fail "cloud.env must not be created without the key"

# Com URL e chave no ambiente: cria 600 com as duas linhas; a chave não aparece na saída.
OUT=$(env HOME=$FAKE_HOME PATH="$TMP/bin:$PATH" MEET_CLOUD_URL=https://meet.exemplo.com MEET_CLOUD_KEY=chave-super-secreta zsh "$ROOT/install.sh" 2>&1 </dev/null) || fail "install with cloud env failed"
[[ -f $CLOUD_ENV ]] || fail "cloud.env not created"
[[ $(stat -f %Lp "$CLOUD_ENV") == 600 ]] || fail "cloud.env must be 600"
[[ "$(cat "$CLOUD_ENV")" == $'MEET_CLOUD_URL=https://meet.exemplo.com\nMEET_CLOUD_KEY=chave-super-secreta' ]] || fail "cloud.env content"
[[ $OUT != *chave-super-secreta* ]] || fail "installer printed the key"
python3 -c "import sys; sys.path.insert(0,sys.argv[1]); import cloud; c=cloud.load_config(sys.argv[2]); assert c=={'url':'https://meet.exemplo.com','key':'chave-super-secreta'}, c" "$ROOT/host" "$CLOUD_ENV" || fail "cloud.py cannot load cloud.env"

# Nunca sobrescreve um cloud.env existente.
print 'MEET_CLOUD_URL=https://outro\nMEET_CLOUD_KEY=minha' > "$CLOUD_ENV"
MEET_CLOUD_URL=https://meet.exemplo.com MEET_CLOUD_KEY=outra run_install || fail "install over existing cloud.env failed"
[[ "$(cat "$CLOUD_ENV")" == $'MEET_CLOUD_URL=https://outro\nMEET_CLOUD_KEY=minha' ]] || fail "install overwrote cloud.env"
rm -f "$CLOUD_ENV"
# Valores com quebra de linha ou espaço são recusados (nada é criado).
MEET_CLOUD_URL=$'https://x\nFOO=1' MEET_CLOUD_KEY=k run_install || fail "install with bad URL failed"
[[ ! -e $CLOUD_ENV ]] || fail "cloud.env created from invalid URL"

print '{"server_enabled": false, "server_password": "", "server_port": 4455, "auth_required": false}' > "$CFG_DIR/config.json"
run_install || fail "install with empty password failed"
python3 -c "import json,sys; c=json.load(open(sys.argv[1])); assert len(c['server_password'])==16 and c['auth_required'] is True, c" "$CFG_DIR/config.json" || fail "password not generated"

FAKE_PGREP=0 run_install && fail "install should refuse while OBS runs"

print "PASS"
