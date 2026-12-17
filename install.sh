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

print "Instalado. Próximos passos:
  1. Chrome → chrome://extensions → ative o Modo do desenvolvedor → Carregar sem compactação → $ROOT/extension
     (o ID mostrado deve ser $EXT_ID)
  2. No OBS, crie a cena \"Reunião\" (veja o README)."
