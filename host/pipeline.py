"""Post-processing of a recording: mono audio, language, transcription, S3 uploads and webhook events.

Usage: pipeline.py <video> [--meeting-json JSON]
Exit codes: 0 ok (or transcript already exists), 1 extraction/transcription failed, 2 usage.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import s3  # noqa: E402
import sse_to_text  # noqa: E402
import webhooks  # noqa: E402

STT_DEFAULTS = {
    "STT_URL": "https://stt.praser.nl/v1/audio/transcriptions",
    "STT_MODEL": "Systran/faster-whisper-large-v3",
    "STT_API_KEY": "",
    "STT_STREAM": "true",
    "STT_LANGUAGE": "",
    "STT_HEADERS": {},
}
TOKEN_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# The API key has its own setting (STT_API_KEY); these must never be set through STT_HEADERS.
FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "content-type", "authorization"}
MAX_HEADER_VALUE = 1000
MAX_TIME = 7200  # seconds, whole curl call
STT_CONFIG = Path.home() / ".config/meet-obs-recorder/stt.env"
SAMPLE_SECONDS = 30
LANGUAGES = {
    "portuguese": "pt", "english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it",
    "dutch": "nl", "japanese": "ja", "chinese": "zh", "korean": "ko", "russian": "ru", "arabic": "ar",
    "hindi": "hi", "turkish": "tr", "polish": "pl", "ukrainian": "uk", "swedish": "sv", "catalan": "ca",
    "galician": "gl", "hebrew": "he", "greek": "el", "czech": "cs", "danish": "da", "finnish": "fi",
    "norwegian": "no", "romanian": "ro", "hungarian": "hu", "indonesian": "id", "vietnamese": "vi", "thai": "th",
}
NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2})-(\d{2}) Meet ([a-z]{3}-[a-z]{4}-[a-z]{3})")
LINE_RE = re.compile(r"^\s*(STT_[A-Z_]+)=(.*)$")


# ---------- configuration and small helpers ----------

def validate_headers(headers):
    """Checks a {name: value} dict of extra STT headers; returns it. Raises ValueError (pt-BR) without echoing values."""
    if not isinstance(headers, dict):
        raise ValueError("deve ser um objeto JSON no formato {\"Nome\": \"valor\"}")
    seen = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not TOKEN_RE.fullmatch(name):
            raise ValueError("nome de cabeçalho inválido (só letras, números e símbolos de token)")
        if name.lower() in FORBIDDEN_HEADERS:
            raise ValueError(f"o cabeçalho {name} não pode ser definido aqui")
        if name.lower() in seen:
            raise ValueError(f"o cabeçalho {name} está repetido")
        seen.add(name.lower())
        if not isinstance(value, str) or len(value) > MAX_HEADER_VALUE or any(c in value for c in "\r\n\0"):
            raise ValueError(f"valor inválido para o cabeçalho {name} (texto sem quebra de linha ou caractere nulo)")
    return headers


def parse_headers(text):
    """JSON object text -> validated dict; empty text means no headers. Errors never include header values."""
    if not text or not str(text).strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("JSON inválido") from None
    return validate_headers(data)


def load_stt_config(env=None, path=None):
    """Same rules as before: env > file > defaults; file is read, never executed; only STT_* keys."""
    env = os.environ if env is None else env
    path = Path(path or env.get("STT_CONFIG") or STT_CONFIG)
    from_file = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            m = LINE_RE.match(line)
            if not m:
                continue
            value = m.group(2).strip()
            if m.group(1) == "STT_HEADERS" and value.startswith("{"):
                try:  # a JSON object may itself contain " #"; keep only the object, drop a trailing comment
                    value = value[:json.JSONDecoder().raw_decode(value)[1]]
                except ValueError:
                    pass
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            from_file[m.group(1)] = value
    config = dict(STT_DEFAULTS)
    for key in set(STT_DEFAULTS) | set(from_file):
        if key in env:
            config[key] = env[key]
        elif key in from_file:
            config[key] = from_file[key]
    try:
        config["STT_HEADERS"] = parse_headers(config["STT_HEADERS"]) if isinstance(config["STT_HEADERS"], str) \
            else validate_headers(config["STT_HEADERS"])
    except ValueError as error:
        raise ValueError(f"STT_HEADERS inválido: {error}") from None
    return config


def curl_config_line(name, value):
    """One curl -K config line with the value double-quoted and escaped (\\ \" \t \n \r \v)."""
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t")
               .replace("\n", "\\n").replace("\r", "\\r").replace("\v", "\\v"))
    return f'{name} = "{escaped}"\n'


def language_code(name):
    if not name:
        return None
    return LANGUAGES.get(name.strip().lower(), name.strip().lower())


def api_language(code):
    """Only ISO-like codes are sent to the STT service; anything else lets the service auto-detect."""
    return code if code and re.fullmatch(r"[a-z]{2,3}", code) else None


def meeting_from_filename(path):
    m = NAME_RE.match(Path(path).stem)
    if not m:
        return None
    day, hh, mm, room = m.groups()
    return {"id": f"{room}_{day}T{hh}:{mm}", "room": room, "url": f"https://meet.google.com/{room}"}


def notify(message):
    script = ['-e', 'on run argv', '-e', 'display notification (item 2 of argv) with title (item 1 of argv)', '-e', 'end run']
    subprocess.run(["osascript", *script, "Gravação do Meet", message],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------- real steps (ffmpeg, STT service, S3) ----------

class Steps:
    def __init__(self, stt, storage, log):
        self.stt, self.storage, self.log = stt, storage, log

    def _run(self, argv, **kwargs):
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, **kwargs)
        if result.stderr:
            self.log(result.stderr.rstrip())
        if result.returncode != 0:
            raise RuntimeError(f"{argv[0]} saiu com código {result.returncode}: {(result.stderr or '').strip()[:300]}")
        return result

    def extract_audio(self, video, audio, extra=()):
        self._run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", video, *extra,
                   "-vn", "-ac", "1", "-c:a", "aac", "-b:a", "48k", audio])

    def _curl_args(self, audio, header_file, config_file):
        # -q first: ignore any .curlrc (an explicit -K still works). -g: no URL globbing ({a,b}, [1-3]) that
        # would dodge the checked --resolve. The URL comes from the -K file, never argv. Text fields go as
        # --form-string: with -F a value starting with @ or < would make curl upload a local file.
        args = ["curl", "-q", "-K", config_file, "-NsS", "-g", "--fail-with-body", "--connect-timeout", "10",
                "--max-time", str(self.stt.get("STT_MAX_TIME") or MAX_TIME),
                "--speed-limit", "1", "--speed-time", "300"]
        if self.stt.get("STT_NOPROXY"):
            args += ["--noproxy", "*"]
        if self.stt.get("STT_PROTO"):
            args += ["--proto", self.stt["STT_PROTO"]]
        if self.stt.get("STT_RESOLVE"):
            args += ["--resolve", self.stt["STT_RESOLVE"]]
        args += ["-F", f"file=@{audio}", "--form-string", f"model={self.stt['STT_MODEL']}"]
        if header_file:
            args += ["-H", f"@{header_file}"]
        return args

    def _curl_env(self):
        """An account's own STT gets a minimal environment (nothing of the worker's secrets); others keep it."""
        if self.stt.get("STT_MINIMAL_ENV"):
            return {"env": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}}
        return {}

    def _with_auth(self, fn):
        """Calls fn(header_file, config_file). The API key and extra headers go to one 0600 temp file (curl -H
        @file) and the URL to a 0600 curl config file (-K): never in argv or logs. Both are removed afterwards."""
        lines = []
        if self.stt.get("STT_API_KEY"):
            lines.append(f"Authorization: Bearer {self.stt['STT_API_KEY']}")
        extra = validate_headers(dict(self.stt.get("STT_HEADERS") or {}))
        lines += [f"{name}: {value}" for name, value in extra.items()]
        created = []
        try:
            fd, config_file = tempfile.mkstemp()
            created.append(config_file)
            with os.fdopen(fd, "w") as f:
                f.write(curl_config_line("url", self.stt["STT_URL"]))
            header_file = None
            if lines:
                fd, header_file = tempfile.mkstemp()
                created.append(header_file)
                with os.fdopen(fd, "w") as f:
                    f.write("\n".join(lines) + "\n")
            return fn(header_file, config_file)
        finally:
            for path in created:
                os.unlink(path)

    def detect_language(self, audio):
        try:
            with tempfile.TemporaryDirectory() as d:
                sample = str(Path(d) / "sample.m4a")
                self.extract_audio(audio, sample, extra=("-t", str(SAMPLE_SECONDS)))
                result = self._with_auth(lambda h, k: self._run(
                    self._curl_args(sample, h, k) + ["--form-string", "response_format=verbose_json"],
                    stdout=subprocess.PIPE, **self._curl_env()))
                return language_code(json.loads(result.stdout).get("language"))
        except Exception as error:  # detection is best-effort
            self.log(f"detecção de idioma falhou: {error}")
            return None

    def transcribe(self, audio, part, language):
        def call(header_file, config_file):
            args = self._curl_args(audio, header_file, config_file)
            if language:
                args += ["--form-string", f"language={language}"]
            with open(part, "w") as out:
                if self.stt["STT_STREAM"] == "true":
                    proc = subprocess.Popen(args + ["--form-string", "stream=true"], stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                            **self._curl_env())
                    parsed = sse_to_text.main(proc.stdout, out)
                    if parsed != 0:
                        proc.kill()  # error event: stop curl instead of waiting for the rest of the stream
                    stderr = proc.stderr.read()
                    code = proc.wait()
                    if stderr:
                        self.log(stderr.rstrip())
                    if code != 0 or parsed != 0:
                        raise RuntimeError(f"transcrição falhou (curl {code}): {stderr.strip()[:300]}")
                else:
                    self._run(args + ["--form-string", "response_format=text"], stdout=out, **self._curl_env())
        self._with_auth(call)

    def upload(self, path):
        key = s3.object_key(self.storage, Path(path).name)
        s3.put_object(self.storage, key, path)
        return s3.presign_get(self.storage, key)


# ---------- orchestration ----------

def run(video, meeting, *, stt, steps, storage_enabled, emit, notify):
    video = str(video)
    base = str(Path(video).with_suffix(""))
    name = Path(base).name
    audio, txt, part, logfile = f"{base}.m4a", f"{base}.txt", f"{base}.txt.part", f"{base}.log"
    if Path(txt).exists():
        print(f"Transcrição já existe: {txt}")
        return 0

    files = {"video": {"path": video, "url": None}, "audio": {"path": None, "url": None},
             "transcript": {"path": None, "url": None}}
    transcription = {"language": None, "model": stt.get("STT_MODEL")}

    def fire(event, **extra):
        data = {"meeting": meeting, "files": json.loads(json.dumps(files)), **extra}
        try:
            emit(event, data)
        except Exception:
            pass

    def log(message):
        with open(logfile, "a") as f:
            f.write(message + "\n")

    def fail(event, error):
        log(f"{event}: {error}")
        fire(event, error={"message": str(error)})
        Path(part).unlink(missing_ok=True)
        notify(f"Falha na transcrição: {name}")
        return 1

    log(f"== {datetime.now():%Y-%m-%d %H:%M:%S} {video}")
    fire("audio_extraction.started")
    try:
        steps.extract_audio(video, audio)
    except Exception as error:
        return fail("audio_extraction.failed", error)
    files["audio"]["path"] = audio
    fire("audio_extraction.finished")

    fire("transcription.started")
    try:
        language = language_code(stt.get("STT_LANGUAGE")) or language_code(steps.detect_language(audio))
        transcription["language"] = language
        steps.transcribe(audio, part, api_language(language) if not stt.get("STT_LANGUAGE") else language)
    except Exception as error:
        return fail("transcription.failed", error)
    os.replace(part, txt)
    files["transcript"]["path"] = txt
    fire("transcription.finished", transcription=transcription)
    Path(logfile).unlink(missing_ok=True)
    notify(f"Transcrição pronta: {name}")

    if storage_enabled:
        # Smallest first so the transcript is available before the (large) video finishes uploading.
        for kind in ("audio", "transcript", "video"):
            fire("upload.started", upload={"file": kind})
            try:
                files[kind]["url"] = steps.upload(files[kind]["path"])
                fire("upload.finished", upload={"file": kind})
            except Exception as error:
                webhooks.log_line(f"envio de {files[kind]['path']} falhou: {error}")
                fire("upload.failed", upload={"file": kind}, error={"message": str(error)})

    fire("processing.finished", transcription=transcription)
    return 0


def main(argv):
    args = argv[1:]
    meeting = None
    if "--meeting-json" in args:
        i = args.index("--meeting-json")
        meeting = json.loads(args[i + 1])
        del args[i:i + 2]
    if len(args) != 1:
        print("Uso: transcribe.sh <video> [--meeting-json JSON]", file=sys.stderr)
        return 2
    video = args[0]
    meeting = meeting or meeting_from_filename(video)
    try:
        stt = load_stt_config()
    except ValueError as error:
        print(str(error), file=sys.stderr)
        notify(str(error))
        return 2
    storage = webhooks.load_config().get("storage") or None
    base = str(Path(video).with_suffix(""))

    def log(message):
        with open(f"{base}.log", "a") as f:
            f.write(message + "\n")

    return run(video, meeting, stt=stt, steps=Steps(stt, storage, log), storage_enabled=bool(storage),
               emit=webhooks.spawn_emit, notify=notify)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
