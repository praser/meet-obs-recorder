"""Mac-side client for the cloud post-processing service. Stdlib only (Python 3.9).

Resumable multipart upload of the recorded video, events with an on-disk outbox.
The API key lives only in cloud.env (mode 600) and in the Authorization header: never in argv, logs, URLs
or exception messages.

CLI (detached by the host):
  cloud.py upload <video> --meeting-json J
  cloud.py event <name>        (event data JSON on stdin)
  cloud.py flush
"""
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import ssl
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

OUTBOX_LOCK_TIMEOUT = 60
RETRY_DELAYS = [5, 15, 60, 300]  # 5 attempts in total
POLL_INTERVAL = 30
POLL_MAX_SECONDS = 3 * 3600
OUTBOX_MAX_AGE = timedelta(days=7)
READ_CHUNK = 1024 * 1024
HTTP_TIMEOUT = 120
LOCAL_HOSTS = ("localhost", "127.0.0.1")
CONFIG_KEYS = ("MEET_CLOUD_URL", "MEET_CLOUD_KEY")


class ConfigError(Exception):
    pass


class UploadFailed(Exception):
    pass


class LocalFileError(Exception):
    """The video itself is missing, unreadable or changed: no point in network backoff."""


class _KeyRefused(Exception):
    pass


class _Transient(Exception):
    """Gave up on this attempt; state is kept for the next flush."""


class _Permanent(Exception):
    def __init__(self, reason, notify=True):
        super().__init__(reason)
        self.notify = notify


# Paths are resolved at call time (never at import) so tests can point HOME at a temp dir.
def config_path():
    return Path(os.environ.get("MEET_CLOUD_CONFIG") or Path.home() / ".config/meet-obs-recorder/cloud.env")


def _support_dir():
    return Path.home() / "Library/Application Support/meet-obs-recorder"


def outbox_dir():
    return _support_dir() / "outbox"


def state_dir():
    return _support_dir() / "state"


def log_path():
    return Path.home() / "Library/Logs/meet-obs-recorder/cloud.log"


def _config_mtime():
    try:
        return config_path().stat().st_mtime
    except OSError:
        return 0


def log_line(message):
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.chmod(path, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}\n")


def safe_url(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


def notify_mac(message):
    script = ['-e', 'on run argv', '-e', 'display notification (item 2 of argv) with title (item 1 of argv)', '-e', 'end run']
    subprocess.run(["osascript", *script, "Gravação do Meet", message],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------- configuration ----------

def _check_url(url):
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in LOCAL_HOSTS:
        return
    raise ConfigError("MEET_CLOUD_URL deve ser https (http só para localhost ou 127.0.0.1)")


def load_config(path=None):
    """None if cloud.env is absent. Raises ConfigError (never quoting the key) if it is unsafe or invalid."""
    path = Path(path or config_path())
    if not path.exists():
        return None
    if path.stat().st_mode & 0o077:
        raise ConfigError(f"{path} legível por grupo/outros; rode: chmod 600 {path}")
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip()
        if name not in CONFIG_KEYS:
            continue
        value = value.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    url, key = values.get("MEET_CLOUD_URL", "").rstrip("/"), values.get("MEET_CLOUD_KEY", "")
    if not url or not key:
        raise ConfigError(f"{path}: MEET_CLOUD_URL e MEET_CLOUD_KEY são obrigatórios")
    _check_url(url)
    return {"url": url, "key": key}


# ---------- HTTP ----------

class PartReader:
    """One part of a file, streamed from disk in chunks (never the whole part in memory)."""

    def __init__(self, path, offset, length, chunk=READ_CHUNK):
        self.path, self.offset, self.length, self.chunk = Path(path), offset, length, chunk

    def chunks(self):
        remaining = self.length
        try:
            f = open(self.path, "rb")
        except OSError:
            raise LocalFileError("não foi possível abrir o arquivo") from None
        with f:
            f.seek(self.offset)
            while remaining > 0:
                try:
                    data = f.read(min(self.chunk, remaining))
                except OSError:
                    raise LocalFileError("falha ao ler o arquivo") from None
                if not data:
                    raise LocalFileError("arquivo mudou durante o envio")
                remaining -= len(data)
                yield data


def make_http(cfg, timeout=HTTP_TIMEOUT):
    """Returns http(method, path, headers, body) -> (status, parsed_json). body: dict/None (JSON) or PartReader."""
    _check_url(cfg["url"])
    parts = urlsplit(cfg["url"])
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    auth = f"Bearer {cfg['key']}"

    def send(method, path, headers=None, body=None):
        if secure:
            conn = http_client_https(parts.hostname, port, timeout)
        else:
            conn = http.client.HTTPConnection(parts.hostname, port, timeout=timeout)
        h = {"Authorization": auth, "Accept": "application/json", **(headers or {})}
        try:
            if isinstance(body, PartReader):
                h["Content-Length"] = str(body.length)
                h["Content-Type"] = "application/octet-stream"
                conn.putrequest(method, path, skip_accept_encoding=True)
                for k, v in h.items():
                    conn.putheader(k, v)
                conn.endheaders()
                for chunk in body.chunks():
                    conn.send(chunk)
            else:
                payload = json.dumps(body).encode("utf-8") if body is not None else b""
                if body is not None:
                    h["Content-Type"] = "application/json"
                conn.request(method, path, body=payload if method != "GET" else None, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                data = json.loads(raw) if raw else {}
            except ValueError:
                data = {}
            return resp.status, data
        finally:
            conn.close()

    return send


def http_client_https(host, port, timeout):
    return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())


_TRANSIENT_ERRORS = (OSError, http.client.HTTPException)


def _request(http, method, path, body, *, sleep, log, delays=RETRY_DELAYS, headers=None):
    """Retries network errors, 5xx and 408 with backoff; returns (status, data) for anything else."""
    last = None
    for attempt in range(len(delays) + 1):
        if attempt:
            sleep(delays[attempt - 1])
        try:
            status, data = http(method, path, headers, body)
        except _TRANSIENT_ERRORS as error:
            last = type(error).__name__
            continue
        if status >= 500 or status == 408:
            last = f"HTTP {status}"
            continue
        return status, data
    log(f"{method} {path.split('?')[0]}: {last} após {len(delays) + 1} tentativa(s)")
    raise _Transient(last)


# ---------- upload ----------

def _state_name(video):
    return hashlib.sha1(str(video).encode("utf-8")).hexdigest()


def _write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _lock(path):
    """Non-blocking exclusive flock; yields False if someone else holds it."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)  # also releases the lock


def _total_parts(size, part_size):
    return -(-size // part_size)


def _check_status(status, data, *, what):
    if status == 200:
        return
    if status == 409:  # meeting being deleted (or upload no longer open): not worth retrying
        raise _Permanent(f"{what}: servidor recusou (409)", notify=False)
    if status in (401, 403):
        raise _KeyRefused(f"{what}: HTTP {status}")
    raise _Permanent(f"{what}: HTTP {status}")


def poll_result(upload_id, name, http, *, sleep, notify, log, interval=POLL_INTERVAL, max_seconds=POLL_MAX_SECONDS):
    for _ in range(max(1, max_seconds // interval)):
        try:
            status, data = http("GET", f"/api/uploads/{upload_id}", None, None)
        except _TRANSIENT_ERRORS:
            status, data = 0, {}
        if status == 404:
            return
        result = data.get("meeting_status") if status == 200 else None
        if result == "done":
            notify(f"Transcrição pronta: {name}")
            return
        if result == "failed":
            notify(f"Falha na transcrição: {name}")
            return
        sleep(interval)
    log(f"acompanhamento de {name} encerrado após {max_seconds // 3600} h")


def upload(video, meeting, cfg, *, http, state_dir, sleep, notify, part_size=None, log=None,
           poll=True, delays=RETRY_DELAYS, config_mtime=None):
    """Opens (idempotent), sends only the missing parts, completes. Returns the upload id, or None if another
    process is already working on this file. Never touches or deletes the video."""
    log = log or log_line
    if config_mtime is None:
        config_mtime = _config_mtime()
    video = Path(video)
    name = video.name
    state_dir = Path(state_dir)
    key = _state_name(video)
    state_path = state_dir / f"{key}.json"
    with _lock(state_dir / f"{key}.lock") as got:
        if not got:
            log(f"envio de {name} já em andamento")
            return None
        try:
            upload_id = _upload_locked(video, name, meeting, http, state_path, sleep, part_size, log, delays,
                                     config_mtime)
        except _Permanent as error:
            state_path.unlink(missing_ok=True)
            log(f"envio de {name} abandonado: {error}")
            if error.notify:
                notify(f"Falha no envio: {name}")
            raise UploadFailed(str(error)) from None
        except _KeyRefused as error:
            log(f"chave recusada pelo servidor ({error}); envio de {name} fica pendente até o cloud.env mudar")
            notify(f"Falha no envio: {name}")
            raise UploadFailed(str(error)) from None
        except LocalFileError as error:
            log(f"envio de {name} interrompido: {error}")
            notify(f"Falha no envio: {name}")
            raise UploadFailed(str(error)) from None
        except _Transient as error:
            log(f"envio de {name} pausado ({error}); será retomado")
            notify(f"Falha no envio: {name}")
            raise UploadFailed(str(error)) from None
    if poll:
        poll_result(upload_id, name, http, sleep=sleep, notify=notify, log=log)
    return upload_id


def _upload_locked(video, name, meeting, http, state_path, sleep, part_size_override, log, delays, config_mtime):
    state = None
    try:
        return _upload_steps(video, name, meeting, http, state_path, sleep, part_size_override, log, delays)
    except _KeyRefused:
        # Never lose a recording: keep (or create) the state, remembering which cloud.env was refused.
        state = _read_json(state_path) or {"path": str(video), "meeting": meeting, "status": "uploading",
                                           "parts_done": []}
        try:
            state["size"] = video.stat().st_size
        except OSError:
            pass
        state["refused_mtime"] = config_mtime
        _write_json(state_path, state)
        raise


def _upload_steps(video, name, meeting, http, state_path, sleep, part_size_override, log, delays):
    try:
        size = video.stat().st_size
    except OSError:
        raise _Permanent("arquivo não encontrado") from None
    if size <= 0:
        raise _Permanent("arquivo vazio")
    state = _read_json(state_path)
    if state is None or state.get("size") != size or state.get("status") == "complete":
        state = {"path": str(video), "meeting": meeting, "size": size, "status": "uploading", "parts_done": []}
    state.pop("refused_mtime", None)
    req = lambda method, path, body=None: _request(http, method, path, body, sleep=sleep, log=log, delays=delays)  # noqa: E731

    body = {"meeting": {**meeting, "mac_path": str(video)}, "filename": video.name, "size": size,
            "mac_path": str(video)}
    status, data = req("POST", "/api/uploads", body)
    _check_status(status, data, what="abrir envio")
    upload_id = data["upload_id"]
    part_size = part_size_override or data["part_size"]
    done = set(data.get("parts", data.get("parts_done", [])))
    state.update(upload_id=upload_id, part_size=part_size, parts_done=sorted(done), meeting=meeting)
    _write_json(state_path, state)

    if data.get("status") != "complete":
        total = _total_parts(size, part_size)
        for _round in range(3):
            for n in range(1, total + 1):
                if n in done:
                    continue
                offset = (n - 1) * part_size
                reader = PartReader(video, offset, min(part_size, size - offset))
                status, pdata = req("PUT", f"/api/uploads/{upload_id}/parts/{n}", reader)
                _check_status(status, pdata, what=f"parte {n}")
                done.add(n)
                state["parts_done"] = sorted(done)
                _write_json(state_path, state)
            status, cdata = req("POST", f"/api/uploads/{upload_id}/complete")
            if status == 409 and isinstance(cdata.get("missing"), list):
                done -= set(cdata["missing"])  # server lost some parts: send them again
                continue
            _check_status(status, cdata, what="completar envio")
            break
        else:
            raise _Transient("partes faltando após 3 rodadas")
    state["status"] = "complete"
    _write_json(state_path, state)
    return upload_id


# ---------- events and outbox ----------

def _iso(now):
    return now.isoformat(timespec="seconds")


@contextlib.contextmanager
def _blocking_lock(path, timeout):
    """Exclusive flock, waiting up to `timeout` seconds; yields False if it could not be taken."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        yield True
    finally:
        os.close(fd)


def _drain_outbox(http, outbox_dir, now, log, lock_timeout=None):
    """Sends queued events in order, oldest first, under the outbox lock (one drain at a time);
    stops at the first retryable failure. True if emptied."""
    outbox_dir = Path(outbox_dir)
    if not outbox_dir.is_dir():
        return True
    with _blocking_lock(outbox_dir / ".lock", OUTBOX_LOCK_TIMEOUT if lock_timeout is None else lock_timeout) as got:
        if not got:
            return False
        return _drain_locked(http, outbox_dir, now, log)


def _drain_locked(http, outbox_dir, now, log):
    for path in sorted(outbox_dir.glob("*.json")):
        try:
            item = json.loads(path.read_text())
            if not isinstance(item, dict):
                item = None
        except FileNotFoundError:
            continue  # already sent by someone else
        except (OSError, ValueError):
            item = None
        try:
            queued = datetime.fromisoformat(item["timestamp"])
            if queued.tzinfo is None:
                queued = queued.astimezone()
            event = item["event"]
        except (TypeError, KeyError, ValueError):
            log(f"item da caixa de saída ilegível descartado: {path.name}")
            path.unlink(missing_ok=True)
            continue
        if now - queued > OUTBOX_MAX_AGE:
            log(f"evento {event} descartado após 7 dias na caixa de saída ({item['timestamp']})")
            path.unlink(missing_ok=True)
            continue
        try:
            status, _ = http("POST", "/api/events", None,
                             {"event": event, "data": item.get("data") or {}, "timestamp": item["timestamp"]})
        except _TRANSIENT_ERRORS:
            return False
        if status == 200:
            path.unlink(missing_ok=True)
        elif status in (400, 404, 413, 422):
            log(f"evento {event} descartado: servidor recusou (HTTP {status})")
            path.unlink(missing_ok=True)
        else:
            return False
    return True


def send_event(event, data, cfg, *, http, outbox_dir, now=None, log=None):
    """Queues the event atomically on disk, then sends the queue in order; a failure stays queued."""
    log = log or log_line
    now = now or datetime.now().astimezone()
    name = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.json"
    _write_json(Path(outbox_dir) / name, {"event": event, "data": data, "timestamp": _iso(now)})
    return _drain_outbox(http, outbox_dir, now, log)


def flush(cfg, *, http, outbox_dir, state_dir, now=None, sleep=time.sleep, notify=notify_mac, log=None,
          config_mtime=None):
    """Resends the outbox and resumes pending uploads. One flush at a time; False if another is running."""
    log = log or log_line
    now = now or datetime.now().astimezone()
    if config_mtime is None:
        config_mtime = _config_mtime()
    state_dir = Path(state_dir)
    finished = []
    with _lock(state_dir / "flush.lock") as got:
        if not got:
            return False
        _drain_outbox(http, outbox_dir, now, log)

        def quiet(message):  # failures were notified when they first happened
            if not message.startswith("Falha no envio"):
                notify(message)

        for path in sorted(state_dir.glob("*.json")):
            state = _read_json(path)
            if state is None:
                continue
            if state.get("status") == "complete":
                if now.timestamp() - path.stat().st_mtime > OUTBOX_MAX_AGE.total_seconds():
                    path.unlink(missing_ok=True)
                continue
            if state.get("refused_mtime") is not None and state["refused_mtime"] == config_mtime:
                continue  # key was refused; wait for cloud.env to change
            video = Path(state.get("path", ""))
            if not video.is_file():
                log(f"envio pendente descartado, arquivo sumiu: {video.name}")
                path.unlink(missing_ok=True)
                continue
            try:
                upload_id = upload(video, state.get("meeting") or {}, cfg, http=http, state_dir=state_dir,
                                   sleep=sleep, notify=quiet, log=log, poll=False, delays=[],
                                   config_mtime=config_mtime)
            except UploadFailed:
                continue
            if upload_id is not None:
                finished.append((upload_id, video.name))
    for upload_id, name in finished:  # watching the result must not hold the flush lock
        poll_result(upload_id, name, http, sleep=sleep, notify=notify, log=log)
    return True


# ---------- detached CLI ----------

def spawn(kind, args, stdin_text, *, popen=subprocess.Popen):
    """Runs the CLI detached so callers (the native host) never wait. The key is not passed: the child reads cloud.env."""
    argv = [sys.executable, str(Path(__file__).resolve()), kind, *args]
    proc = popen(argv, start_new_session=True, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    if stdin_text is not None:
        proc.stdin.write(stdin_text)
        proc.stdin.close()


def main(argv):
    usage = "uso: cloud.py upload <video> --meeting-json J | event <nome> (JSON no stdin) | flush"
    if len(argv) < 2 or argv[1] not in ("upload", "event", "flush"):
        print(usage, file=sys.stderr)
        return 2
    try:
        cfg = load_config()
    except ConfigError as error:
        log_line(f"cloud.env inválido: {error}")
        return 1
    if cfg is None:
        log_line("cloud.env ausente")
        return 1
    http = make_http(cfg)
    kind = argv[1]
    try:
        if kind == "upload":
            video = argv[2]
            meeting = None
            if "--meeting-json" in argv:
                meeting = json.loads(argv[argv.index("--meeting-json") + 1])
            if not meeting:
                import pipeline
                meeting = pipeline.meeting_from_filename(video) or {"id": Path(video).stem, "room": ""}
            upload(video, meeting, cfg, http=http, state_dir=state_dir(), sleep=time.sleep, notify=notify_mac)
        elif kind == "event":
            raw = sys.stdin.read()
            send_event(argv[2], json.loads(raw) if raw.strip() else {}, cfg, http=http, outbox_dir=outbox_dir())
        else:
            flush(cfg, http=http, outbox_dir=outbox_dir(), state_dir=state_dir())
    except UploadFailed:
        return 1
    except (IndexError, ValueError):
        print(usage, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
