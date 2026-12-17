"""API do Mac: envio do vídeo em partes e eventos (tudo com chave de envio Bearer).

Rotas async; o que bloqueia (S3) roda em thread do pool e o SQLite só é tocado na
thread do laço de eventos (a conexão é daquela thread). O corpo de cada parte é lido
de `request.stream()` e repassado ao `s3.upload_part` por um pipe com fila limitada:
nunca mais que alguns blocos em memória, e o laço fica livre durante o envio.
"""
import asyncio
import contextlib
import json
import logging
import queue
import threading

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import auth, hooks

log = logging.getLogger("meetcloud.api")

PART_SIZE = 64 * 1024 * 1024
MAX_PARTS = 10000
STALE_AFTER = 7 * 86400
PART_IDLE_TIMEOUT = 60  # s sem chegar byte do corpo; sem limite total (uplinks lentos precisam terminar)
CLIENT_EVENTS = {"meeting.started", "meeting.finished", "recording.started", "recording.finished",
                 "recording.failed"}

router = APIRouter()


def _bad(message):
    return HTTPException(400, message)


@contextlib.contextmanager
def _tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _total_parts(size, part_size):
    return -(-size // part_size)


async def _json(request):
    try:
        data = await request.json()
    except ValueError:
        raise _bad("corpo JSON inválido") from None
    if not isinstance(data, dict):
        raise _bad("corpo JSON inválido")
    return data


def _text(value, field, *, required=False, limit=2000):
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit or "\x00" in value:
        raise _bad(f"campo inválido: {field}")
    return value


def _filename(value):
    name = _text(value, "filename", required=True, limit=255)
    if "/" in name or "\\" in name or name.strip() in ("", ".", "..") or ".." in name.split("/"):
        raise _bad("filename deve ser só o nome do arquivo")
    return name


def _upload_row(conn, user, upload_id):
    row = conn.execute("SELECT * FROM uploads WHERE id=? AND user_id=?", (upload_id, user["id"])).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


def _upload_data(meeting_row, kind="video"):
    files = {"video": {"path": meeting_row["mac_path"], "url": None},
             "audio": {"path": None, "url": None}, "transcript": {"path": None, "url": None}}
    return {"meeting": {"id": meeting_row["id"], "room": meeting_row["room"], "url": meeting_row["url"]},
            "files": files, "upload": {"file": kind}}


def _refuse_if_deleting(conn, user_id, meeting_id):
    """Reunião em remoção (painel) conta como inexistente para novos envios."""
    row = conn.execute("SELECT deleting FROM meetings WHERE user_id=? AND id=?", (user_id, meeting_id)).fetchone()
    if row is not None and row["deleting"]:
        raise HTTPException(409, "reunião está sendo apagada")


CONFLICT = "esta reunião já tem outro arquivo enviado ou em processamento"


def _conflicts(conn, user_id, meeting_id, key, size):
    """Um envio NOVO disputaria a reunião: já há outro vídeo completo (outro nome ou tamanho) ou um job na fila/rodando."""
    other = conn.execute("SELECT 1 FROM uploads WHERE user_id=? AND meeting_id=? AND status='complete' "
                         "AND (key<>? OR size<>?) LIMIT 1", (user_id, meeting_id, key, size)).fetchone()
    job = conn.execute("SELECT 1 FROM jobs WHERE user_id=? AND meeting_id=? AND status IN ('queued', 'processing') "
                       "LIMIT 1", (user_id, meeting_id)).fetchone()
    return other is not None or job is not None


def _complete_conflicts(conn, user_id, meeting_id, upload_id):
    """Concluir este envio disputaria a reunião: outro envio já completou ou há job na fila/rodando."""
    other = conn.execute("SELECT 1 FROM uploads WHERE user_id=? AND meeting_id=? AND status='complete' AND id<>? "
                         "LIMIT 1", (user_id, meeting_id, upload_id)).fetchone()
    job = conn.execute("SELECT 1 FROM jobs WHERE user_id=? AND meeting_id=? AND status IN ('queued', 'processing') "
                       "LIMIT 1", (user_id, meeting_id)).fetchone()
    return other is not None or job is not None


async def _drop_upload(conn, s3, settings, row, *, completed):
    """Recusa um envio que perdeu a disputa: marca abortado e libera o S3 (fora de transação)."""
    with _tx(conn):
        conn.execute("UPDATE uploads SET status='aborted' WHERE id=? AND status='open'", (row["id"],))
        shared = conn.execute("SELECT 1 FROM uploads WHERE key=? AND status='complete' AND id<>? LIMIT 1",
                              (row["key"], row["id"])).fetchone()
    with contextlib.suppress(Exception):
        if not completed:
            await run_in_threadpool(s3.abort_multipart, settings.storage, row["key"], row["s3_upload_id"])
        elif shared is None:  # nunca apaga o objeto de outro envio concluído
            await run_in_threadpool(s3.delete_object, settings.storage, row["key"])
    raise HTTPException(409, CONFLICT)


def _status_of(row):
    return sorted(int(n) for n in json.loads(row["parts_json"]))


@router.post("/api/uploads")
async def start_upload(request: Request, user=Depends(auth.api_user), conn=Depends(auth.get_conn)):
    data = await _json(request)
    filename = _filename(data.get("filename"))
    size = data.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise _bad("size deve ser um inteiro positivo")
    if _total_parts(size, PART_SIZE) > MAX_PARTS:
        raise _bad("arquivo grande demais")
    mac_path = _text(data.get("mac_path"), "mac_path")
    meeting = data.get("meeting")
    if not isinstance(meeting, dict):
        raise _bad("meeting inválido")
    meeting_id = _text(meeting.get("id"), "meeting.id", required=True, limit=200)
    if "/" in meeting_id or "\\" in meeting_id or meeting_id in (".", "..") or meeting_id != meeting_id.strip():
        raise _bad("meeting.id inválido")
    room = _text(meeting.get("room"), "meeting.room")
    url = _text(meeting.get("url"), "meeting.url")
    key = f"u/{user['id']}/{meeting_id}/{filename}"
    s3, settings, now = request.app.state.s3, request.app.state.settings, auth.now_of(request)
    _refuse_if_deleting(conn, user["id"], meeting_id)

    def find_open():
        return conn.execute("SELECT * FROM uploads WHERE user_id=? AND meeting_id=? AND key=? AND size=? "
                            "AND status='open'", (user["id"], meeting_id, key, size)).fetchone()

    existing = find_open()
    if existing is None:
        done = conn.execute("SELECT * FROM uploads WHERE user_id=? AND meeting_id=? AND key=? AND size=? "
                            "AND status='complete' ORDER BY id DESC LIMIT 1",
                            (user["id"], meeting_id, key, size)).fetchone()
        if done is not None:  # reinício depois de completo: nada novo (sem multipart, job ou evento)
            return {"upload_id": done["id"], "part_size": done["part_size"], "status": "complete",
                    "parts": _status_of(done)}
        if _conflicts(conn, user["id"], meeting_id, key, size):
            raise HTTPException(409, CONFLICT)
    if existing is None:
        try:
            s3_upload_id = await run_in_threadpool(s3.create_multipart, settings.storage, key)
        except s3.S3Error as error:
            log.warning("create_multipart falhou: %s", error)
            raise HTTPException(502, "falha no armazenamento") from None
        existing = find_open()  # outra requisição pode ter aberto enquanto esperávamos o S3
        if existing is not None:
            with contextlib.suppress(Exception):
                await run_in_threadpool(s3.abort_multipart, settings.storage, key, s3_upload_id)
        else:
            refused = None
            with _tx(conn):
                try:
                    _refuse_if_deleting(conn, user["id"], meeting_id)
                except HTTPException as error:
                    refused = error.detail
                if refused is None and _conflicts(conn, user["id"], meeting_id, key, size):
                    refused = CONFLICT  # outro envio completou no meio tempo
                if refused is None:
                    # Nunca devolve a 'uploading' uma reunião já na fila, em processamento ou concluída.
                    conn.execute(
                        "INSERT INTO meetings(id, user_id, room, url, mac_path, status, created_at) "
                        "VALUES (?,?,?,?,?, 'uploading', ?) ON CONFLICT(user_id, id) DO UPDATE SET "
                        "room=excluded.room, url=excluded.url, mac_path=excluded.mac_path, status=CASE "
                        "WHEN meetings.status IN ('queued', 'processing', 'done') THEN meetings.status "
                        "ELSE 'uploading' END",
                        (meeting_id, user["id"], room, url, mac_path, now))
                    cur = conn.execute(
                        "INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, updated_at) "
                        "VALUES (?,?,?,?,?,?,?)", (user["id"], meeting_id, key, s3_upload_id, size, PART_SIZE, now))
                    row = conn.execute("SELECT * FROM meetings WHERE user_id=? AND id=?",
                                       (user["id"], meeting_id)).fetchone()
                    hooks.emit(conn, user["id"], "upload.started", _upload_data(row), now=now)
            if refused:  # fora da transação: o S3 não roda com o bloqueio de escrita
                with contextlib.suppress(Exception):
                    await run_in_threadpool(s3.abort_multipart, settings.storage, key, s3_upload_id)
                raise HTTPException(409, refused)
            return {"upload_id": cur.lastrowid, "part_size": PART_SIZE, "status": "open", "parts": []}
    return {"upload_id": existing["id"], "part_size": existing["part_size"], "status": "open",
            "parts": _status_of(existing)}


_EOF = object()


class _BodyPipe:
    """Ponte entre o corpo async da requisição e um leitor síncrono (`read(n)`) para o s3."""

    def __init__(self):
        self._queue = queue.Queue(maxsize=4)
        self._buffer = b""
        self._eof = False
        self.closed = threading.Event()

    async def feed(self, item):
        """Só async (não usa thread do pool, que as leituras do s3 já ocupam): espera o consumidor abrir espaço."""
        while not self.closed.is_set():
            try:
                self._queue.put_nowait(item)
                return
            except queue.Full:
                await asyncio.sleep(0.005)

    def read(self, n):
        out = []
        need = n
        while need > 0:
            if self._buffer:
                piece, self._buffer = self._buffer[:need], self._buffer[need:]
                out.append(piece)
                need -= len(piece)
                continue
            if self._eof:
                break
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self.closed.is_set():
                    raise OSError("envio interrompido")
                continue
            if item is _EOF:
                self._eof = True
            else:
                self._buffer = item
        return b"".join(out)


@router.put("/api/uploads/{upload_id}/parts/{n}")
async def put_part(upload_id: int, n: int, request: Request, user=Depends(auth.api_user),
                   conn=Depends(auth.get_conn)):
    row = _upload_row(conn, user, upload_id)
    if row["status"] != "open":
        raise HTTPException(409, "envio não está aberto")
    _refuse_if_deleting(conn, user["id"], row["meeting_id"])
    part_size = row["part_size"]  # o do próprio envio (o mesmo que o complete usa), não a constante atual
    total = _total_parts(row["size"], part_size)
    if not 1 <= n <= total:
        raise _bad("número de parte fora do intervalo")
    length = request.headers.get("content-length")
    if length is None:
        raise HTTPException(411, "Content-Length obrigatório")
    if not (length.isascii() and length.isdigit()):  # '²'.isdigit() é True mas int('²') falha
        raise _bad("Content-Length inválido")
    length = int(length)
    if length > part_size:
        raise HTTPException(413, "parte maior que o tamanho permitido")
    expected = part_size if n < total else row["size"] - (total - 1) * part_size
    if length != expected:
        raise _bad(f"a parte {n} deve ter {expected} bytes")

    s3, settings = request.app.state.s3, request.app.state.settings
    pipe = _BodyPipe()
    upload = asyncio.ensure_future(run_in_threadpool(s3.upload_part, settings.storage, row["key"], row["s3_upload_id"], n, pipe, expected))
    upload.add_done_callback(lambda _t: pipe.closed.set())
    received = 0
    reached_end = overrun = disconnected = timed_out = False
    try:
        stream = request.stream().__aiter__()
        while True:
            try:
                async with asyncio.timeout(PART_IDLE_TIMEOUT):  # reinicia a cada bloco
                    chunk = await stream.__anext__()
            except StopAsyncIteration:
                await pipe.feed(_EOF)
                reached_end = True
                break
            received += len(chunk)
            if received > expected:
                overrun = True
                break
            if upload.done():
                break
            if chunk:
                await pipe.feed(chunk)
    except TimeoutError:
        timed_out = True
    except ClientDisconnect:
        disconnected = True
    finally:
        if not reached_end:  # toda saída sem EOF solta a thread presa em read()
            pipe.closed.set()
    etag = None
    try:
        etag = await upload
    except s3.S3Error as error:
        log.warning("upload_part falhou: %s", error)
        raise HTTPException(502, "falha no armazenamento") from None
    except OSError:
        pass
    if timed_out:
        raise HTTPException(408, "corpo parado por tempo demais")
    if disconnected:
        raise _bad("conexão interrompida")
    if overrun:
        raise _bad("corpo maior que o Content-Length")
    if etag is None or received != expected:
        raise _bad("corpo diferente do Content-Length")

    now = auth.now_of(request)
    with _tx(conn):  # relê: partes concorrentes do mesmo envio gravam no mesmo JSON
        _refuse_if_deleting(conn, user["id"], row["meeting_id"])
        current = _upload_row(conn, user, upload_id)
        parts = json.loads(current["parts_json"])
        parts[str(n)] = etag
        conn.execute("UPDATE uploads SET parts_json=?, updated_at=? WHERE id=?",
                     (json.dumps(parts), now, upload_id))
    return {"n": n, "etag": etag}


@router.get("/api/uploads/{upload_id}")
async def upload_status(upload_id: int, user=Depends(auth.api_user), conn=Depends(auth.get_conn)):
    row = _upload_row(conn, user, upload_id)
    meeting = conn.execute("SELECT status FROM meetings WHERE user_id=? AND id=?",
                           (user["id"], row["meeting_id"])).fetchone()
    return {"status": row["status"], "parts": _status_of(row),
            "meeting_status": meeting["status"] if meeting else None}


@router.post("/api/uploads/{upload_id}/complete")
async def complete_upload(upload_id: int, request: Request, user=Depends(auth.api_user),
                          conn=Depends(auth.get_conn)):
    row = _upload_row(conn, user, upload_id)
    if row["status"] == "complete":
        return {"status": "complete"}
    if row["status"] != "open":
        raise HTTPException(409, "envio não está aberto")
    _refuse_if_deleting(conn, user["id"], row["meeting_id"])
    parts = json.loads(row["parts_json"])
    total = _total_parts(row["size"], row["part_size"])
    missing = [n for n in range(1, total + 1) if str(n) not in parts]
    if missing:
        return _missing(missing)
    s3, settings, now = request.app.state.s3, request.app.state.settings, auth.now_of(request)
    if _complete_conflicts(conn, user["id"], row["meeting_id"], upload_id):
        await _drop_upload(conn, s3, settings, row, completed=False)
    try:
        await run_in_threadpool(s3.complete_multipart, settings.storage, row["key"], row["s3_upload_id"],
                                [(int(n), etag) for n, etag in parts.items()])
    except s3.S3Error as error:
        log.warning("complete_multipart falhou: %s", error)
        raise HTTPException(502, "falha no armazenamento") from None
    with _tx(conn):
        _refuse_if_deleting(conn, user["id"], row["meeting_id"])
        current = _upload_row(conn, user, upload_id)
        if current["status"] == "complete":
            return {"status": "complete"}
        lost = _complete_conflicts(conn, user["id"], row["meeting_id"], upload_id)
        if not lost:
            conn.execute("UPDATE uploads SET status='complete', updated_at=? WHERE id=?", (now, upload_id))
            conn.execute("UPDATE meetings SET status='queued' WHERE user_id=? AND id=?",
                         (user["id"], row["meeting_id"]))
            conn.execute("INSERT INTO jobs(user_id, meeting_id, status, updated_at) VALUES (?,?, 'queued', ?)",
                         (user["id"], row["meeting_id"], now))
            meeting = conn.execute("SELECT * FROM meetings WHERE user_id=? AND id=?",
                                   (user["id"], row["meeting_id"])).fetchone()
            hooks.emit(conn, user["id"], "upload.finished", _upload_data(meeting), now=now)
    if lost:  # outro envio venceu enquanto o S3 concluía este
        await _drop_upload(conn, s3, settings, row, completed=True)
    return {"status": "complete"}


def _missing(missing):
    return JSONResponse({"error": "faltam partes", "missing": missing}, status_code=409)


@router.post("/api/events")
async def client_event(request: Request, user=Depends(auth.api_user), conn=Depends(auth.get_conn)):
    data = await _json(request)
    event = data.get("event")
    if not isinstance(event, str) or event not in CLIENT_EVENTS:
        raise _bad("evento não aceito")
    payload = data.get("data", {})
    if not isinstance(payload, dict):
        raise _bad("data inválido")
    payload = dict(payload)
    timestamp = data.get("timestamp")
    if timestamp is not None:
        if not isinstance(timestamp, str) or not timestamp or len(timestamp) > 64:
            raise _bad("timestamp inválido")
        payload["timestamp"] = timestamp
    with _tx(conn):
        hooks.emit(conn, user["id"], event, payload, now=auth.now_of(request))
    return {"ok": True}


def cleanup_stale_uploads(conn, s3, *, now, storage):
    """Aborta no S3 os envios abertos parados há mais de 7 dias e os marca como 'aborted'.

    `storage` (obrigatório) é o dict de `settings.storage`.
    Se o S3 falhar o envio continua 'open' e é tentado de novo na próxima passada."""
    rows = conn.execute("SELECT * FROM uploads WHERE status='open' AND updated_at < ?",
                        (now - STALE_AFTER,)).fetchall()
    for row in rows:
        try:
            s3.abort_multipart(storage, row["key"], row["s3_upload_id"])
        except Exception as error:  # noqa: BLE001 - uma falha não pode travar a limpeza dos demais
            log.warning("abort_multipart de envio parado falhou: %s", error)
            continue
        with _tx(conn):
            conn.execute("UPDATE uploads SET status='aborted', updated_at=? WHERE id=?", (now, row["id"]))
            conn.execute("UPDATE meetings SET status='failed' WHERE user_id=? AND id=? AND status='uploading'",
                         (row["user_id"], row["meeting_id"]))
