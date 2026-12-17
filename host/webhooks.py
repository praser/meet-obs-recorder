"""Configurable webhooks for the meeting lifecycle. Stdlib only.

CLI (used detached by the host and the pipeline):  webhooks.py emit <event>   (data JSON on stdin)
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlsplit
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("MEET_WEBHOOKS_CONFIG") or Path.home() / ".config/meet-obs-recorder/webhooks.json")
LOG_PATH = Path.home() / "Library/Logs/meet-obs-recorder/webhooks.log"
TIMEOUT = 10
RETRY_DELAYS = [2, 8]  # 3 attempts in total


def log_line(message):
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.chmod(LOG_PATH, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}\n")


def load_config(path=None, log=log_line):
    path = Path(path or CONFIG_PATH)
    if not path.exists():
        return {}
    try:
        cfg = json.loads(path.read_text())
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, json.JSONDecodeError) as error:
        log(f"config inválido em {path}: {error}")
        return {}


def build_payload(event, data, *, now=None):
    now = now or datetime.now().astimezone()
    return {"event": event, "timestamp": now.isoformat(timespec="seconds"), **data}


def matching_hooks(config, event):
    hooks = config.get("webhooks") or []
    return [h for h in hooks if h.get("url") and ("*" in (h.get("events") or []) or event in (h.get("events") or []))]


def signed_headers(hook, body):
    headers = {"Content-Type": "application/json", **(hook.get("headers") or {})}
    if hook.get("secret"):
        digest = hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
        headers["X-Meet-Signature"] = f"sha256={digest}"
    return headers


def http_send(method, url, headers, body, timeout):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as error:
        return error.code


def deliver(hook, body, *, event, send=http_send, sleep=time.sleep, log=log_line):
    method = (hook.get("method") or "POST").upper()
    headers = signed_headers(hook, body)
    outcome = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            sleep(RETRY_DELAYS[attempt - 1])
        try:
            status = send(method, hook["url"], headers, body, TIMEOUT)
            if 200 <= status < 300:
                return True
            outcome = f"HTTP {status}"
        except Exception as error:  # network errors, timeouts
            outcome = f"{type(error).__name__}: {error}"
    # Webhook URLs often carry tokens in the path or query (Slack, n8n): log only scheme and host.
    parts = urlsplit(hook["url"])
    safe_url = f"{parts.scheme}://{parts.netloc}"
    outcome = (outcome or "").replace(hook["url"], safe_url)
    log(f"falha ao entregar {event} para {safe_url} após {len(RETRY_DELAYS) + 1} tentativas: {outcome}")
    return False


def emit(event, data, *, config_path=None, now=None, send=http_send, sleep=time.sleep, log=log_line):
    hooks = matching_hooks(load_config(config_path, log=log), event)
    if not hooks:
        return
    body = json.dumps(build_payload(event, data, now=now), ensure_ascii=False).encode("utf-8")
    for hook in hooks:
        deliver(hook, body, event=event, send=send, sleep=sleep, log=log)


def spawn_emit(event, data, *, popen=subprocess.Popen):
    """Delivers in a detached process so callers never wait on webhook receivers."""
    proc = popen([sys.executable, str(Path(__file__).resolve()), "emit", event], start_new_session=True,
                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    proc.stdin.write(json.dumps(data, ensure_ascii=False))
    proc.stdin.close()


def main(argv):
    if len(argv) != 3 or argv[1] != "emit":
        print("uso: webhooks.py emit <evento>  (dados JSON no stdin)", file=sys.stderr)
        return 2
    raw = sys.stdin.read()
    emit(argv[2], json.loads(raw) if raw.strip() else {})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
