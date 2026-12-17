"""Worker de pós-processamento: um job por vez (áudio, idioma, transcrição, bucket, eventos).

Processo único e síncrono (`python -m meetcloud.worker`). É o único que chama `hooks.run_due`
(numa thread própria com conexão própria): as entregas não são reivindicadas, dois chamadores
entregariam duas vezes. Logs só com tipo de erro e ids, nunca URLs com segredo, chaves ou texto.
"""
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import threading
import time
from pathlib import Path

import pipeline  # host/pipeline.py (no sys.path via meetcloud/__init__.py)

from . import api, crypto, db, hooks
from . import links as links_module

log = logging.getLogger("meetcloud.worker")

MAX_ATTEMPTS = 3
RETRY_DELAYS = {1: 60, 2: 600}  # espera depois da tentativa N falha
POLL_SECONDS = 2
CLEANUP_EVERY = 3600
HOOKS_EVERY = 1
CHUNK = 1 << 20
ACCOUNT_STT_MAX_TIME = 7200  # s, total por chamada ao STT próprio


@contextlib.contextmanager
def _tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _at(now):
    return int(now() if callable(now) else now)


def _fail_job(conn, job_id, user_id, meeting_id, attempts, error, now, delay=0):
    """Conta a tentativa: volta à fila (só depois de `delay` s) ou, na 3ª, encerra como failed (job e reunião)."""
    final = attempts >= MAX_ATTEMPTS
    with _tx(conn):
        conn.execute("UPDATE jobs SET status=?, attempts=?, error=?, updated_at=?, next_at=? WHERE id=?",
                     ("failed" if final else "queued", attempts, error, now, now + delay, job_id))
        conn.execute("UPDATE meetings SET status=? WHERE user_id=? AND id=?",
                     ("failed" if final else "queued", user_id, meeting_id))


def recover(conn, *, now):
    """Na partida: job 'processing' de uma queda volta à fila contando uma tentativa (nunca fica preso)."""
    for row in conn.execute("SELECT * FROM jobs WHERE status='processing'").fetchall():
        _fail_job(conn, row["id"], row["user_id"], row["meeting_id"], row["attempts"] + 1,
                  "interrompido por reinício do worker", _at(now))


def claim(conn, *, now):
    """Pega atomicamente o job `queued` mais antigo e o marca 'processing'; None se não há."""
    with _tx(conn):
        job = conn.execute("SELECT j.* FROM jobs j LEFT JOIN meetings m ON m.user_id=j.user_id AND m.id=j.meeting_id "
                           "WHERE j.status='queued' AND j.next_at<=? AND COALESCE(m.deleting, 0)=0 "
                           "ORDER BY j.id LIMIT 1", (_at(now),)).fetchone()
        if job is None:
            return None
        conn.execute("UPDATE jobs SET status='processing', updated_at=? WHERE id=?", (_at(now), job["id"]))
        conn.execute("UPDATE meetings SET status='processing' WHERE user_id=? AND id=?",
                     (job["user_id"], job["meeting_id"]))
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()


class _Stage(Exception):
    """Falha numa etapa; carrega o evento *.failed a emitir e (opcional) o arquivo de upload."""

    def __init__(self, event, message, extra=None):
        super().__init__(message)
        self.event, self.message, self.extra = event, message, extra or {}


def _download(s3, storage, key, target):
    resp = s3.get_object(storage, key)
    try:
        with open(target, "wb") as out:
            for chunk in resp.iter(CHUNK):
                out.write(chunk)
    finally:
        resp.close()


def _own_steps(stt):
    return pipeline.Steps(stt, None, lambda message: None)


def _account_stt(settings, user):
    """STT próprio da conta como dict de `pipeline.Steps`. Checa a URL a cada uso (o DNS pode ter mudado) e
    prende o curl ao IP checado (`--resolve`); só https (http só no ajuste de teste); sem redirecionamentos."""
    url = user["stt_url"]
    allow = settings.ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS
    if not hooks.valid_model(user["stt_model"]):  # o painel já recusa; o banco pode ser de antes da regra
        raise ValueError("modelo inválido")
    hooks.validate_account_url(url)
    ips = hooks.check_url(url, allow_private=allow)
    parts, port = hooks._parse(url)
    ip = f"[{ips[0]}]" if ":" in ips[0] else ips[0]
    key = crypto.open_(settings.DATA_KEY, user["stt_key_enc"]) if user["stt_key_enc"] else ""
    headers = json.loads(crypto.open_(settings.DATA_KEY, user["stt_headers_enc"])) if user["stt_headers_enc"] else {}
    return {"STT_URL": url, "STT_MODEL": user["stt_model"], "STT_API_KEY": key, "STT_STREAM": "true",
            "STT_LANGUAGE": "", "STT_HEADERS": headers, "STT_RESOLVE": f"{parts.hostname}:{port}:{ip}",
            "STT_PROTO": "=http,https" if allow else "=https",
            "STT_NOPROXY": True, "STT_MAX_TIME": str(ACCOUNT_STT_MAX_TIME), "STT_MINIMAL_ENV": True}


_SHORT_LANGUAGE = re.compile(r"[a-z-]{1,10}")


def _short_language(code):
    """Só guarda/repassa um código curto: o STT próprio da conta pode devolver qualquer texto como idioma."""
    return code if isinstance(code, str) and _SHORT_LANGUAGE.fullmatch(code) else None


def process(conn, settings, job, *, s3, steps, links, now, make_steps=None):
    """Processa um job já reivindicado. Nunca levanta por falha de etapa: conta a tentativa."""
    make_steps = make_steps or _own_steps
    user_id, meeting_id = job["user_id"], job["meeting_id"]
    work = Path(settings.TMP_DIR) / str(job["id"])
    storage = settings.storage
    files = {"video": {"path": "", "url": None},
             "audio": {"path": None, "url": None}, "transcript": {"path": None, "url": None}}
    info = {}
    transcription = {"language": None, "model": settings.STT_MODEL}

    def fire(event, **extra):
        data = {"meeting": dict(info), "files": {k: dict(v) for k, v in files.items()}, **extra}
        hooks.emit(conn, user_id, event, data, now=_at(now))

    try:
        meeting = conn.execute("SELECT * FROM meetings WHERE user_id=? AND id=?", (user_id, meeting_id)).fetchone()
        user = conn.execute("SELECT language, stt_url, stt_model, stt_key_enc, stt_headers_enc FROM users WHERE id=?",
                            (user_id,)).fetchone()
        if meeting is None or user is None:
            return  # reunião apagada no meio do caminho (o job some junto)
        video_key = links_module.object_key(conn, user_id, meeting_id, "video")
        files["video"]["path"] = meeting["mac_path"]
        info.update({"id": meeting_id, "room": meeting["room"], "url": meeting["url"]})
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        video, audio = str(work / "video"), str(work / "audio.m4a")
        transcript, part = work / "transcript.txt", str(work / "transcript.txt.part")
        if video_key is None:
            raise _Stage("audio_extraction.failed", "vídeo não encontrado")
        files["video"]["url"] = links.make(user_id, video_key, now=_at(now))
        fire("audio_extraction.started")
        try:
            _download(s3, storage, video_key, video)
            steps.extract_audio(video, audio)
        except Exception as error:
            raise _Stage("audio_extraction.failed", "falha ao extrair o áudio") from error
        fire("audio_extraction.finished")

        fire("transcription.started")
        stt_steps, stt_host = steps, None
        try:
            if user["stt_url"]:
                transcription["model"] = user["stt_model"]
                stt_host = hooks._safe_url(user["stt_url"])
                stt_steps = make_steps(_account_stt(settings, user))
            fixed = pipeline.api_language(pipeline.language_code(user["language"]))
            if user["language"] and fixed is None:
                log.warning("idioma fixo não suportado; usando detecção")
            language = fixed or _short_language(pipeline.language_code(stt_steps.detect_language(audio)))
            transcription["language"] = language
            stt_steps.transcribe(audio, part, fixed or pipeline.api_language(language))
            os.replace(part, transcript)
        except Exception as error:
            if stt_host:
                log.warning("STT próprio falhou (%s) em %s", type(error).__name__, stt_host)
            raise _Stage("transcription.failed", "falha na transcrição") from error
        fire("transcription.finished", transcription=dict(transcription))

        for kind, source in (("audio", audio), ("transcript", str(transcript))):
            key = links_module.derived_key(video_key, kind)
            fire("upload.started", upload={"file": kind})
            try:
                s3.put_object(storage, key, source, content_type=links_module.FIXED_TYPE[kind])
            except Exception as error:
                raise _Stage("upload.failed", "falha ao gravar no armazenamento", {"upload": {"file": kind}}) from error
            files[kind]["url"] = links.make(user_id, key, now=_at(now))
            fire("upload.finished", upload={"file": kind})

        with _tx(conn):
            conn.execute("UPDATE meetings SET status='done', language=? WHERE user_id=? AND id=?",
                         (transcription["language"] or "", user_id, meeting_id))
            conn.execute("UPDATE jobs SET status='done', error=NULL, updated_at=? WHERE id=?",
                         (_at(now), job["id"]))
            fire("processing.finished", transcription=dict(transcription))
    except Exception as error:
        stage = error if isinstance(error, _Stage) else None
        cause = (stage.__cause__ or stage) if stage else error
        log.warning("job %s falhou (%s)", job["id"], type(cause).__name__)
        if stage is not None:
            with contextlib.suppress(Exception):
                fire(stage.event, error={"message": stage.message}, **stage.extra)
        _fail_job(conn, job["id"], user_id, meeting_id, job["attempts"] + 1,
                  type(cause).__name__, _at(now), RETRY_DELAYS.get(job["attempts"] + 1, 0))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_once(conn, settings, *, s3, steps, links, now):
    job = claim(conn, now=now)
    if job is None:
        return False
    try:
        process(conn, settings, job, s3=s3, steps=steps, links=links, now=now)
    except Exception as error:  # nunca deixa o job preso em 'processing' nem derruba o laço
        log.error("job %s: erro inesperado (%s)", job["id"], type(error).__name__)
        with contextlib.suppress(Exception):
            _fail_job(conn, job["id"], job["user_id"], job["meeting_id"], job["attempts"] + 1,
                      type(error).__name__, _at(now), RETRY_DELAYS.get(job["attempts"] + 1, 0))
    return True


class State:
    def __init__(self):
        self.last_cleanup = None


def tick(conn, settings, state, *, s3, steps, links, now, cleanup=None):
    """Uma iteração: limpezas (envios parados, entregas antigas) se passou 1 h, depois no máximo um job."""
    cleanup = cleanup or api.cleanup_stale_uploads
    t = _at(now)
    if state.last_cleanup is None or t - state.last_cleanup >= CLEANUP_EVERY:
        state.last_cleanup = t
        try:
            cleanup(conn, s3, now=t, storage=settings.storage)
        except Exception as error:
            log.warning("limpeza de envios falhou (%s)", type(error).__name__)
        try:
            hooks.prune_deliveries(conn, now=t)
        except Exception as error:
            log.warning("limpeza de entregas falhou (%s)", type(error).__name__)
    return run_once(conn, settings, s3=s3, steps=steps, links=links, now=now)


def hooks_pump(settings, stop, *, clock=time.time, run_due=hooks.run_due):
    """Única chamadora de run_due: laço de 1 s com conexão própria."""
    conn = db.connect(settings.DB_PATH)
    try:
        while not stop.is_set():
            try:
                run_due(conn, settings, now=int(clock()))
            except Exception as error:
                log.warning("entrega de webhooks falhou (%s)", type(error).__name__)
            stop.wait(HOOKS_EVERY)
    finally:
        conn.close()


def _stt(settings):
    return {"STT_URL": settings.STT_URL, "STT_MODEL": settings.STT_MODEL,
            "STT_API_KEY": settings.STT_API_KEY, "STT_STREAM": "true", "STT_LANGUAGE": "",
            "STT_HEADERS": dict(settings.STT_HEADERS)}


def loop(settings, *, clock=time.time, sleep=time.sleep, stop=None, s3=None, steps=None, links=None,
         start_hooks=True):
    import s3 as s3_module  # host/s3.py

    s3 = s3 or s3_module
    steps = steps or pipeline.Steps(_stt(settings), None, lambda message: None)
    links = links or links_module.Links(settings)
    stop = stop or threading.Event()
    conn = db.connect(settings.DB_PATH)
    db.migrate(conn)
    os.makedirs(settings.TMP_DIR, exist_ok=True)
    for leftover in Path(settings.TMP_DIR).iterdir():  # sobras de uma queda
        shutil.rmtree(leftover, ignore_errors=True)
    recover(conn, now=clock)
    pump = None
    if start_hooks:
        pump = threading.Thread(target=hooks_pump, args=(settings, stop), kwargs={"clock": clock},
                                name="hooks", daemon=True)
        pump.start()
    state = State()
    log.info("aguardando trabalhos")
    try:
        while not stop.is_set():
            try:
                busy = tick(conn, settings, state, s3=s3, steps=steps, links=links, now=clock)
            except Exception as error:
                log.error("iteração falhou (%s)", type(error).__name__)
                busy = False
            if not busy:
                sleep(POLL_SECONDS)
    finally:
        stop.set()
        if pump is not None:
            pump.join(timeout=5)
        conn.close()


def main():
    from .config import Settings

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env(os.environ)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    loop(settings, stop=stop)


if __name__ == "__main__":
    main()
