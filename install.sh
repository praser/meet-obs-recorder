#!/bin/zsh
# Instala o Meet → OBS Recorder: liga o WebSocket do OBS e registra o ajudante local no Chrome.
set -euo pipefail

ROOT=${0:A:h}
HOST_NAME=dev.local.meet_obs_recorder
OBS_CONFIG="$HOME/Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json"
CHROME_HOSTS="$HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts"
LAUNCHER="$ROOT/host/meet-obs-host"

if pgrep -x OBS >/dev/null; then
  print "Feche o OBS e rode de novo."
  exit 1
fi

PYTHON=$(command -v python3) || { print "python3 não encontrado."; exit 1; }
command -v node >/dev/null || { print "node não encontrado."; exit 1; }

# 1. Liga o servidor WebSocket do OBS, mantendo a senha existente (ou criando uma).
mkdir -p "${OBS_CONFIG:h}"
"$PYTHON" - "$OBS_CONFIG" <<'PY'
import json, secrets, string, sys
from pathlib import Path
path = Path(sys.argv[1])
cfg = json.loads(path.read_text()) if path.exists() else {}
new = dict(cfg)
new["server_enabled"] = True
new.setdefault("server_port", 4455)
if not new.get("server_password"):
    alphabet = string.ascii_letters + string.digits
    new["server_password"] = "".join(secrets.choice(alphabet) for _ in range(16))
    new["auth_required"] = True
if new != cfg:
    path.write_text(json.dumps(new, indent=4))
PY

# 2. Lançador do ajudante com caminho absoluto do Python (o Chrome usa PATH mínimo).
print -r -- "#!$PYTHON
import runpy
runpy.run_path('$ROOT/host/meet_obs_host.py', run_name='__main__')" > "$LAUNCHER"
chmod +x "$LAUNCHER"

# 3. Registra o ajudante no Chrome, liberado só para esta extensão.
EXT_ID=$(node "$ROOT/scripts/extension-id.mjs" "$ROOT/extension/manifest.json")
mkdir -p "$CHROME_HOSTS"
"$PYTHON" - "$CHROME_HOSTS/$HOST_NAME.json" "$HOST_NAME" "$LAUNCHER" "$EXT_ID" <<'PY'
import json, sys
path, name, launcher, ext_id = sys.argv[1:]
manifest = {
    "name": name,
    "description": "Meet → OBS Recorder: abre/fecha o OBS e renomeia gravações",
    "path": launcher,
    "type": "stdio",
    "allowed_origins": [f"chrome-extension://{ext_id}/"],
}
open(path, "w").write(json.dumps(manifest, indent=2))
PY

# 4. Configuração do serviço de transcrição (formato OpenAI). Nunca sobrescreve.
STT_ENV="$HOME/.config/meet-obs-recorder/stt.env"
if [[ ! -e $STT_ENV ]]; then
  mkdir -p "${STT_ENV:h}"
  (umask 077; cat > "$STT_ENV" <<'CFG'
# Serviço de transcrição: qualquer API no formato OpenAI (/v1/audio/transcriptions).
# Exemplos no README. Variáveis de ambiente com o mesmo nome têm prioridade.
STT_URL=https://stt.praser.nl/v1/audio/transcriptions
STT_MODEL=Systran/faster-whisper-large-v3
# Chave da API (vazio = sem autenticação).
STT_API_KEY=
# true = resposta em stream (SSE); false = texto de uma vez (ex.: Groq, whisper-1 da OpenAI).
STT_STREAM=true
# Vazio = o serviço detecta o idioma. Ex.: pt, en.
STT_LANGUAGE=
CFG
  )
  chmod 600 "$STT_ENV"
fi

# 5. Webhooks e armazenamento S3 (vazios). Nunca sobrescreve.
HOOKS="$HOME/.config/meet-obs-recorder/webhooks.json"
if [[ ! -e $HOOKS ]]; then
  (umask 077; print -r -- '{"storage": null, "webhooks": []}' > "$HOOKS")
  chmod 600 "$HOOKS"
fi

# 6. Serviço na nuvem (opcional). Só cria cloud.env se não existir; nunca sobrescreve.
# A chave nunca passa por argv nem é impressa: vem do ambiente ou de `read -s` no terminal.
CLOUD_ENV="$HOME/.config/meet-obs-recorder/cloud.env"
CLOUD_MSG="Serviço na nuvem: desativado (pós-processamento local). Veja o README."
if [[ -e $CLOUD_ENV ]]; then
  CLOUD_MSG="Serviço na nuvem: $CLOUD_ENV (mantido)"
else
  CLOUD_URL=${MEET_CLOUD_URL:-}
  CLOUD_KEY=${MEET_CLOUD_KEY:-}
  if [[ -z $CLOUD_URL && -z $CLOUD_KEY && -t 0 ]]; then
    read "CLOUD_URL?Endereço do serviço (vazio para usar só no Mac): "
    if [[ -n $CLOUD_URL ]]; then
      read -s "CLOUD_KEY?Chave de envio (não aparece enquanto você digita): "
      print
    fi
  fi
  if [[ -n $CLOUD_URL && -n $CLOUD_KEY ]]; then
    if [[ $CLOUD_URL == *[[:space:]]* || $CLOUD_KEY == *[[:space:]]* ]]; then
      CLOUD_MSG="Serviço na nuvem: endereço ou chave com espaços/quebra de linha; cloud.env não criado."
    else
      mkdir -p "${CLOUD_ENV:h}"
      (umask 077; print -r -- "MEET_CLOUD_URL=$CLOUD_URL
MEET_CLOUD_KEY=$CLOUD_KEY" > "$CLOUD_ENV")
      CLOUD_MSG="Serviço na nuvem: $CLOUD_ENV criado (600). Enquanto existir, stt.env e webhooks.json locais são ignorados."
    fi
  fi
  unset CLOUD_KEY
fi

print "Instalado. Próximos passos:
  1. Chrome → chrome://extensions → ative o Modo do desenvolvedor → Carregar sem compactação → $ROOT/extension
     (o ID mostrado deve ser $EXT_ID)
  2. No OBS, crie a cena \"Reunião\" (veja o README).
  3. Serviço de transcrição: $STT_ENV
  4. Webhooks e armazenamento S3: $HOOKS
  5. $CLOUD_MSG"
