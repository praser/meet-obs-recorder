"""Native messaging host for the Meet → OBS Recorder Chrome extension.

Reads one length-prefixed JSON request from stdin, writes one response, exits.
"""
import json
import struct
import subprocess
import sys
import time
from pathlib import Path

import cloud
import webhooks

TRANSCRIBE_SCRIPT = Path(__file__).resolve().parents[1] / "transcribe.sh"
CONFIG_PATH = Path.home() / "Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json"


def read_message(stream):
    header = stream.read(4)
    if len(header) < 4:
        return None
    (length,) = struct.unpack("<I", header)
    return json.loads(stream.read(length).decode("utf-8"))


def write_message(stream, obj):
    data = json.dumps(obj).encode("utf-8")
    stream.write(struct.pack("<I", len(data)))
    stream.write(data)
    stream.flush()


def _get_config(config_path):
    cfg = json.loads(Path(config_path).read_text())
    password = cfg.get("server_password", "") if cfg.get("auth_required", True) else ""
    return {"ok": True, "port": cfg.get("server_port", 4455), "password": password, "enabled": bool(cfg.get("server_enabled"))}


def _rename(path, base):
    if not base or "/" in base or base in (".", ".."):
        return {"ok": False, "error": "nome inválido"}
    src = Path(path)
    if not src.is_file():
        return {"ok": False, "error": f"arquivo não encontrado: {path}"}
    target = src.with_name(base + src.suffix)
    n = 2
    while target.exists():
        target = src.with_name(f"{base} ({n}){src.suffix}")
        n += 1
    src.rename(target)
    return {"ok": True, "path": str(target)}


def _obs_running(run):
    return run(["pgrep", "-x", "OBS"], capture_output=True).returncode == 0


QUIT_SCRIPT = ["osascript", "-e", "with timeout of 10 seconds", "-e", 'quit app "OBS"', "-e", "end timeout"]
QUIT_WAIT_S = 15


def _wait_obs_exit(run, sleep, seconds):
    for _ in range(seconds):
        if not _obs_running(run):
            return True
        sleep(1)
    return not _obs_running(run)


def _quit_obs(run, sleep):
    """Asks OBS to quit and waits for it to exit. OBS often answers the quit Apple event with
    "User canceled" (-128) and then closes on its own (OBSBasic::closeEvent ignores the event and
    quits later), so the osascript status alone says nothing: what counts is the process going
    away. If it stays, SIGTERM (OBS handles it like a normal quit)."""
    result = run(QUIT_SCRIPT, capture_output=True, text=True)
    if _wait_obs_exit(run, sleep, QUIT_WAIT_S):
        return {"ok": True}
    run(["pkill", "-TERM", "-x", "OBS"], capture_output=True)
    if _wait_obs_exit(run, sleep, QUIT_WAIT_S):
        return {"ok": True}
    detail = (getattr(result, "stderr", "") or "").strip() or f"osascript saiu com {result.returncode}"
    return {"ok": False, "error": f"o OBS não fechou ({detail})"}


def _clear_stale_sentinels(config_path):
    """OBS 33 can crash while quitting (ScreenCaptureKit audio), leaving run_* markers that make
    the next launch stop at the "not shut down correctly / Safe Mode" dialog. Only call when OBS
    is not running, so every marker is stale."""
    sentinel_dir = Path(config_path).parents[2] / ".sentinel"
    for marker in sentinel_dir.glob("run_*"):
        marker.unlink(missing_ok=True)


def _post_process(path, meeting, popen):
    if not Path(path).is_file():
        return {"ok": False, "error": f"arquivo não encontrado: {path}"}
    # Detached so it outlives this host process (Chrome ends it after the reply).
    argv = [str(TRANSCRIBE_SCRIPT), str(path)]
    if meeting:
        argv += ["--meeting-json", json.dumps(meeting)]
    popen(argv, start_new_session=True,
          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True}


def _cloud_post_process(path, meeting, spawn_cloud):
    if not Path(path).is_file():
        return {"ok": False, "error": f"arquivo não encontrado: {path}"}
    args = [str(path)]
    if meeting:
        args += ["--meeting-json", json.dumps(meeting)]
    spawn_cloud("upload", args, None)
    return {"ok": True}


def handle(msg, *, config_path=CONFIG_PATH, run=subprocess.run, popen=subprocess.Popen, sleep=time.sleep,
           spawn_emit=webhooks.spawn_emit, load_cloud=None, spawn_cloud=None, log=None):
    # Resolved at call time (not bound as defaults) so tests can patch the module attributes.
    load_cloud = load_cloud or cloud.load_config
    spawn_cloud = spawn_cloud or cloud.spawn
    log = log or cloud.log_line
    try:
        cmd = msg.get("cmd")
        cloud_cfg = None
        if cmd in ("emit", "post-process", "cloud-flush"):
            cloud_cfg = load_cloud()
            if cloud_cfg and cmd == "post-process":  # once per recording, not on every emit/flush
                log("cloud.env presente: webhooks.json e stt.env locais ignorados")
        if cmd == "get-config":
            return _get_config(config_path)
        if cmd == "is-obs-running":
            return {"ok": True, "running": _obs_running(run)}
        if cmd == "launch-obs":
            if not _obs_running(run):
                _clear_stale_sentinels(config_path)
            run(["open", "-g", "-a", "OBS", "--args", "--minimize-to-tray", "--disable-shutdown-check"], check=True)
            return {"ok": True}
        if cmd == "quit-obs":
            return _quit_obs(run, sleep)
        if cmd == "rename":
            return _rename(msg.get("path", ""), msg.get("base", ""))
        if cmd == "cloud-flush":
            if cloud_cfg:
                spawn_cloud("flush", [], None)
            return {"ok": True}
        if cmd == "emit" and cloud_cfg:
            spawn_cloud("event", [msg["event"]], json.dumps(msg.get("data") or {}, ensure_ascii=False))
            return {"ok": True}
        if cmd == "post-process" and cloud_cfg:
            return _cloud_post_process(msg.get("path", ""), msg.get("meeting"), spawn_cloud)
        if cmd == "emit":
            spawn_emit(msg["event"], msg.get("data") or {})
            return {"ok": True}
        if cmd == "post-process":
            return _post_process(msg.get("path", ""), msg.get("meeting"), popen)
        return {"ok": False, "error": f"comando desconhecido: {cmd}"}
    except cloud.ConfigError as error:
        return {"ok": False, "error": str(error)}
    except Exception as error:  # report every failure to the extension instead of crashing
        return {"ok": False, "error": str(error)}


def main():
    msg = read_message(sys.stdin.buffer)
    if msg is not None:
        write_message(sys.stdout.buffer, handle(msg))


if __name__ == "__main__":
    main()
