"""Painel web (pt-BR): reuniões, webhooks, conta e área do dono.

Rotas async (as conexões SQLite pertencem ao laço de eventos); o S3 e o DNS, bloqueantes, rodam
em thread. Todo POST confere o CSRF e toda consulta é escopada por user_id (id alheio = 404).
Nada aqui registra URLs de webhook, segredos, cabeçalhos ou links /d/ em log.
"""
import contextlib
import http.client
import json
import logging
import re
import time
from urllib.parse import urlsplit

import pipeline  # host/pipeline.py
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from . import auth, crypto, hooks, links

log = logging.getLogger("meetcloud.panel")

router = APIRouter()

METHODS = ("POST", "PUT", "PATCH", "GET", "DELETE")
EVENTS = ("meeting.started", "meeting.finished", "recording.started", "recording.finished", "recording.failed",
          "upload.started", "upload.finished", "upload.failed",
          "audio_extraction.started", "audio_extraction.finished", "audio_extraction.failed",
          "transcription.started", "transcription.finished", "transcription.failed",
          "processing.finished")
STATUS = {"uploading": "Enviando", "queued": "Na fila", "processing": "Processando",
          "done": "Concluída", "failed": "Falhou"}
KIND_LABEL = {"video": "Vídeo", "audio": "Áudio", "transcript": "Transcrição"}
TOKEN_CHARS = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
MAX_HEADERS = 20
MAX_HEADER_VALUE = 1000
MAX_URL = 2000
STALE_DELETE_S = 900
MASK = "••••••••"


class Refused(Exception):
    """Ação recusada com mensagem pt-BR e status HTTP."""

    def __init__(self, message, status=409):
        super().__init__(message)
        self.message, self.status = message, status


def _page(request, name, user, *, status=200, **ctx):
    return auth.render(request, name, status=status, user=user, nav=True, statuses=STATUS,
                       kind_label=KIND_LABEL, **ctx)


def _error(request, user, title, message, status):
    return _page(request, "erro.html", user, status=status, title=title, message=message)


@contextlib.contextmanager
def _tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _human_size(size):
    size = size or 0
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            text = f"{size:.0f}" if unit == "B" else f"{size:.1f}".replace(".", ",")
            return f"{text} {unit}"
        size /= 1024


# ---------- reuniões ----------

def _available(conn, user_id, meeting_id):
    return [k for k in links.KINDS if links.object_key(conn, user_id, meeting_id, k)]


def _own_meeting(conn, user_id, meeting_id):
    row = conn.execute("SELECT * FROM meetings WHERE user_id=? AND id=?", (user_id, meeting_id)).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


@router.get("/", response_class=HTMLResponse)
async def home(request: Request, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    rows = conn.execute("SELECT * FROM meetings WHERE user_id=? ORDER BY created_at DESC, id DESC LIMIT 200",
                        (user["id"],)).fetchall()
    meetings = [{"row": r, "files": _available(conn, user["id"], r["id"])} for r in rows]
    return _page(request, "reunioes.html", user, meetings=meetings)


@router.get("/reunioes/{meeting_id}", response_class=HTMLResponse)
async def meeting_detail(request: Request, meeting_id: str, user=Depends(auth.current_user),
                         conn=Depends(auth.get_conn)):
    meeting = _own_meeting(conn, user["id"], meeting_id)
    job = conn.execute("SELECT status, attempts FROM jobs WHERE user_id=? AND meeting_id=? ORDER BY id DESC LIMIT 1",
                       (user["id"], meeting_id)).fetchone()
    return _page(request, "reuniao.html", user, meeting=meeting, job=job,
                 files=_available(conn, user["id"], meeting_id))


def _delete_one(conn, s3, storage, user_id, meeting_id, now):
    """Apaga uma reunião (objetos e depois linhas), síncrono, numa conexão da thread atual.

    tx1 marca `deleting=1` (a API recusa novos envios e o worker não pega o job) e tira o job da fila;
    o S3 roda sem bloqueio de escrita; tx3 apaga as linhas. Se o S3 falha, desfaz a marca e devolve o job."""
    with _tx(conn):
        meeting = conn.execute("SELECT status, deleting FROM meetings WHERE user_id=? AND id=?",
                               (user_id, meeting_id)).fetchone()
        if meeting is None:
            return
        if meeting["status"] == "processing":
            raise Refused("A reunião está em processamento. Aguarde terminar para apagar.")
        if _fresh_flag(meeting["deleting"], now):
            raise Refused("Esta reunião já está sendo apagada.")
        conn.execute("UPDATE meetings SET deleting=? WHERE user_id=? AND id=?", (now, user_id, meeting_id))
        job = conn.execute("SELECT attempts, next_at, error FROM jobs WHERE user_id=? AND meeting_id=? "
                           "AND status='queued' ORDER BY id LIMIT 1", (user_id, meeting_id)).fetchone()
        conn.execute("DELETE FROM jobs WHERE user_id=? AND meeting_id=? AND status='queued'", (user_id, meeting_id))
        uploads = conn.execute("SELECT * FROM uploads WHERE user_id=? AND meeting_id=?",
                               (user_id, meeting_id)).fetchall()
    try:
        for upload in uploads:
            if upload["status"] == "open":
                _ignore_404(s3.abort_multipart, s3, storage, upload["key"], upload["s3_upload_id"])
            for key in sorted({upload["key"], links.derived_key(upload["key"], "audio"),
                               links.derived_key(upload["key"], "transcript")}):
                _ignore_404(s3.delete_object, s3, storage, key)
        with _tx(conn):
            conn.execute("DELETE FROM jobs WHERE user_id=? AND meeting_id=?", (user_id, meeting_id))
            conn.execute("DELETE FROM uploads WHERE user_id=? AND meeting_id=?", (user_id, meeting_id))
            conn.execute("DELETE FROM deliveries WHERE user_id=? AND meeting_id=?", (user_id, meeting_id))
            conn.execute("DELETE FROM meetings WHERE user_id=? AND id=?", (user_id, meeting_id))
    except Exception as exc:  # qualquer falha: solta a marca e devolve o job (a remoção é idempotente)
        log.error("falha ao apagar reunião (%s)", type(exc).__name__)
        with _tx(conn):
            if conn.execute("SELECT 1 FROM meetings WHERE user_id=? AND id=?", (user_id, meeting_id)).fetchone():
                conn.execute("UPDATE meetings SET deleting=0 WHERE user_id=? AND id=?", (user_id, meeting_id))
                if job is not None and conn.execute("SELECT 1 FROM jobs WHERE user_id=? AND meeting_id=?",
                                                    (user_id, meeting_id)).fetchone() is None:
                    conn.execute("INSERT INTO jobs(user_id, meeting_id, status, attempts, next_at, error, updated_at) "
                                 "VALUES (?,?, 'queued', ?,?,?,?)",
                                 (user_id, meeting_id, job["attempts"], job["next_at"], job["error"], now))
        raise Refused("A remoção dos arquivos no armazenamento não foi concluída (alguns podem já ter sido "
                      "removidos). Tente de novo.", 502) from None


def _fresh_flag(deleting, now):
    """A marca `deleting` guarda o instante em que foi posta; com 15 min ou mais está velha (queda no meio)."""
    return bool(deleting) and now - deleting < STALE_DELETE_S


def _delete_meetings_sync(conn_factory, s3, storage, user_id, meeting_ids, now):
    conn = conn_factory()
    try:
        for meeting_id in meeting_ids:  # confere todas antes de apagar qualquer uma
            row = conn.execute("SELECT status, deleting FROM meetings WHERE user_id=? AND id=?",
                               (user_id, meeting_id)).fetchone()
            if row is not None and row["status"] == "processing":
                raise Refused("A reunião está em processamento. Aguarde terminar para apagar.")
            if row is not None and _fresh_flag(row["deleting"], now):
                raise Refused("Uma das reuniões já está sendo apagada.")
        for meeting_id in meeting_ids:  # uma transação curta por reunião
            _delete_one(conn, s3, storage, user_id, meeting_id, now)
    finally:
        conn.close()


async def _delete_meetings(request, user_id, meeting_ids):
    """Tudo (banco e S3) numa única thread, com conexão própria: o laço de eventos nunca espera o S3."""
    app = request.app
    await run_in_threadpool(_delete_meetings_sync, app.state.conn_factory, app.state.s3,
                            app.state.settings.storage, user_id, meeting_ids, auth.now_of(request))


def _ignore_404(func, s3, *args):
    try:
        func(*args)
    except s3.S3Error as exc:
        if getattr(exc, "status", None) != 404:
            raise


@router.post("/reunioes/{meeting_id}/apagar")
async def delete_meeting(request: Request, meeting_id: str, user=Depends(auth.current_user),
                         conn=Depends(auth.get_conn)):
    auth.check_csrf(request, await request.form())
    _own_meeting(conn, user["id"], meeting_id)
    try:
        await _delete_meetings(request, user["id"], [meeting_id])
    except Refused as refused:
        return _error(request, user, "Não foi possível apagar", refused.message, refused.status)
    return RedirectResponse("/", status_code=303)


# ---------- webhooks ----------

def _parse_headers(text, forbidden=hooks.FORBIDDEN_HEADERS):
    """Linhas 'Nome: valor' -> dict. Levanta ValueError com mensagem pt-BR (nunca com o valor)."""
    headers, seen = {}, set()
    for line in (text or "").split("\n"):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        name, sep, value = line.partition(":")
        name, value = name.strip(" \t"), value.strip(" \t")
        if not sep or not TOKEN_CHARS.fullmatch(name):
            raise ValueError("Cabeçalho inválido: use o formato Nome: valor, com o nome só com letras, números e símbolos permitidos.")
        if name.lower() in forbidden:
            raise ValueError(f"O cabeçalho {name} não pode ser definido.")
        if any(c in value for c in "\r\n\0") or len(value) > MAX_HEADER_VALUE:
            raise ValueError("Valor de cabeçalho inválido (sem quebra de linha ou caracteres nulos).")
        if name.lower() in seen:
            raise ValueError(f"O cabeçalho {name} está repetido.")
        seen.add(name.lower())
        headers[name] = value
    if len(headers) > MAX_HEADERS:
        raise ValueError(f"No máximo {MAX_HEADERS} cabeçalhos.")
    return headers


async def _read_hook_form(request, form):
    """Valida o formulário; devolve (campos, erro). A URL nunca vai para o log."""
    url = str(form.get("url") or "").strip()
    method = str(form.get("method") or "POST").strip().upper()
    events = [e for e in form.getlist("events") if isinstance(e, str)]
    try:
        if not url or len(url) > MAX_URL:
            raise ValueError("Informe uma URL válida (http ou https).")
        try:
            await run_in_threadpool(lambda: hooks.check_url(
                url, allow_private=request.app.state.settings.ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS))
        except hooks.BlockedURL as blocked:
            raise ValueError(f"URL recusada: {blocked}.") from None
        if method not in METHODS:
            raise ValueError("Método inválido.")
        if not events or ("*" not in events and any(e not in EVENTS for e in events)) or len(set(events)) != len(events):
            raise ValueError("Escolha ao menos um evento válido.")
        headers = _parse_headers(form.get("headers"))
    except ValueError as error:
        return None, str(error)
    return {"url": url, "method": method, "events": ["*"] if "*" in events else events,
            "headers": headers}, None


def _own_hook(conn, user_id, hook_id):
    row = conn.execute("SELECT * FROM webhooks WHERE id=? AND user_id=?", (hook_id, user_id)).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


def _masked_headers(settings, row):
    """Só os nomes dos cabeçalhos; os valores nunca saem do banco."""
    if not row["headers_enc"]:
        return []
    try:
        return list(json.loads(crypto.open_(settings.DATA_KEY, row["headers_enc"])))
    except (InvalidToken, ValueError):
        return []


def _hooks_page(request, conn, user, *, new_secret=None, error=None, form=None, status=200):
    settings = request.app.state.settings
    rows = conn.execute("SELECT * FROM webhooks WHERE user_id=? ORDER BY id", (user["id"],)).fetchall()
    items = [{"row": r, "events": json.loads(r["events_json"] or "[]"), "header_names": _masked_headers(settings, r),
              "has_secret": bool(r["secret_enc"])} for r in rows]
    return _page(request, "webhooks.html", user, status=status, hooks=items, new_secret=new_secret, error=error,
                 form=form or {}, methods=METHODS, events=EVENTS, mask=MASK)


def _new_secret(settings):
    secret = "whsec_" + crypto.token()
    return secret, crypto.seal(settings.DATA_KEY, secret)


def _seal_headers(settings, headers):
    return crypto.seal(settings.DATA_KEY, json.dumps(headers)) if headers else ""


@router.get("/webhooks", response_class=HTMLResponse)
async def webhooks_list(request: Request, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    return _hooks_page(request, conn, user)


@router.post("/webhooks", response_class=HTMLResponse)
async def webhook_create(request: Request, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    form = await request.form()
    auth.check_csrf(request, form)
    fields, error = await _read_hook_form(request, form)
    if error:
        return _hooks_page(request, conn, user, error=error, status=400,
                           form={"url": str(form.get("url") or ""), "method": str(form.get("method") or "POST")})
    settings = request.app.state.settings
    secret, sealed = _new_secret(settings)
    conn.execute("INSERT INTO webhooks(user_id, url, method, headers_enc, events_json, secret_enc) VALUES (?,?,?,?,?,?)",
                 (user["id"], fields["url"], fields["method"], _seal_headers(settings, fields["headers"]),
                  json.dumps(fields["events"]), sealed))
    return _hooks_page(request, conn, user, new_secret=secret)


@router.get("/webhooks/{hook_id}", response_class=HTMLResponse)
async def webhook_edit_form(request: Request, hook_id: int, user=Depends(auth.current_user),
                            conn=Depends(auth.get_conn)):
    row = _own_hook(conn, user["id"], hook_id)
    return _page(request, "webhook.html", user, hook=row, events_selected=json.loads(row["events_json"] or "[]"),
                 header_names=_masked_headers(request.app.state.settings, row), methods=METHODS, events=EVENTS,
                 mask=MASK, error=None)


@router.post("/webhooks/{hook_id}", response_class=HTMLResponse)
async def webhook_edit(request: Request, hook_id: int, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    form = await request.form()
    auth.check_csrf(request, form)
    row = _own_hook(conn, user["id"], hook_id)
    settings = request.app.state.settings
    fields, error = await _read_hook_form(request, form)
    if error:
        return _page(request, "webhook.html", user, status=400, hook=row,
                     events_selected=json.loads(row["events_json"] or "[]"),
                     header_names=_masked_headers(settings, row), methods=METHODS, events=EVENTS, mask=MASK,
                     error=error)
    if fields["headers"]:
        headers_enc = _seal_headers(settings, fields["headers"])
    elif form.get("clear_headers"):
        headers_enc = ""
    else:
        headers_enc = row["headers_enc"]
    conn.execute("UPDATE webhooks SET url=?, method=?, headers_enc=?, events_json=? WHERE id=? AND user_id=?",
                 (fields["url"], fields["method"], headers_enc, json.dumps(fields["events"]), hook_id, user["id"]))
    return RedirectResponse("/webhooks", status_code=303)


@router.post("/webhooks/{hook_id}/segredo", response_class=HTMLResponse)
async def webhook_rotate(request: Request, hook_id: int, user=Depends(auth.current_user),
                         conn=Depends(auth.get_conn)):
    auth.check_csrf(request, await request.form())
    _own_hook(conn, user["id"], hook_id)
    secret, sealed = _new_secret(request.app.state.settings)
    conn.execute("UPDATE webhooks SET secret_enc=? WHERE id=? AND user_id=?", (sealed, hook_id, user["id"]))
    return _hooks_page(request, conn, user, new_secret=secret)


@router.post("/webhooks/{hook_id}/apagar")
async def webhook_delete(request: Request, hook_id: int, user=Depends(auth.current_user),
                         conn=Depends(auth.get_conn)):
    auth.check_csrf(request, await request.form())
    _own_hook(conn, user["id"], hook_id)
    with _tx(conn):
        conn.execute("DELETE FROM deliveries WHERE webhook_id=? AND user_id=?", (hook_id, user["id"]))
        conn.execute("DELETE FROM webhooks WHERE id=? AND user_id=?", (hook_id, user["id"]))
    return RedirectResponse("/webhooks", status_code=303)


# ---------- conta ----------

def _origin(url):
    parts = urlsplit(url)
    return (parts.scheme, (parts.hostname or "").lower(), parts.port or (443 if parts.scheme == "https" else 80))


def _account_page(request, user, *, status=200, error=None, form=None, notice=None):
    settings = request.app.state.settings
    own = bool(user["stt_url"])
    stt = {"own": own, "url": user["stt_url"] or "", "model": user["stt_model"] or "",
           "has_key": bool(user["stt_key_enc"]),
           "header_names": _masked_headers(settings, {"headers_enc": user["stt_headers_enc"]}) if own else []}
    if form:
        stt.update(url=form.get("url", stt["url"]), model=form.get("model", stt["model"]))
    return _page(request, "conta.html", user, status=status, error=error, notice=notice, stt=stt, mask=MASK)


@router.get("/conta", response_class=HTMLResponse)
async def account(request: Request, user=Depends(auth.current_user)):
    return _account_page(request, user)


@router.post("/conta/idioma", response_class=HTMLResponse)
async def set_language(request: Request, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    form = await request.form()
    auth.check_csrf(request, form)
    raw = str(form.get("language") or "").strip()
    code = ""
    if raw:
        code = pipeline.language_code(raw) or ""
        if len(raw) > 40 or pipeline.api_language(code) is None:
            return _account_page(request, user, status=400,
                                 error="Idioma não reconhecido. Use um código de 2 ou 3 letras (por exemplo pt ou en) "
                                       "ou deixe vazio para detectar automaticamente.")
    conn.execute("UPDATE users SET language=? WHERE id=?", (code, user["id"]))
    return RedirectResponse("/conta", status_code=303)


async def _read_stt_form(request, form):
    """Valida o STT próprio; devolve (campos, erro). A URL, a chave e os cabeçalhos nunca vão para o log."""
    settings = request.app.state.settings
    url = str(form.get("url") or "").strip()
    model = str(form.get("model") or "").strip()
    key = str(form.get("key") or "").strip()
    try:
        if not url or len(url) > MAX_URL:
            raise ValueError("Informe a URL do seu serviço de transcrição.")
        if not model or len(model) > 200:
            raise ValueError("Informe o modelo.")
        if not hooks.valid_model(model):
            raise ValueError("Modelo inválido: use só letras, números e . _ : / + - (começando por letra ou número).")
        if len(key) > 1000 or any(c in key for c in "\r\n\0"):
            raise ValueError("Chave inválida (sem quebra de linha ou caracteres nulos).")
        allow = settings.ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS
        try:
            if not allow and url[:8].lower() != "https://":
                raise hooks.BlockedURL("use uma URL https")
            hooks.validate_account_url(url)
            await run_in_threadpool(lambda: hooks.check_url(url, allow_private=allow))
        except hooks.BlockedURL as blocked:
            raise ValueError(f"URL recusada: {blocked}.") from None
        headers = _parse_headers(form.get("headers"), pipeline.FORBIDDEN_HEADERS)
    except ValueError as error:
        return None, str(error)
    return {"url": url, "model": model, "key": key, "headers": headers}, None


@router.post("/conta/stt", response_class=HTMLResponse)
async def set_stt(request: Request, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    form = await request.form()
    auth.check_csrf(request, form)
    fields, error = await _read_stt_form(request, form)
    if error:
        return _account_page(request, user, status=400, error=error,
                             form={"url": str(form.get("url") or "")[:MAX_URL], "model": str(form.get("model") or "")[:200]})
    settings = request.app.state.settings
    moved = bool(user["stt_url"]) and _origin(user["stt_url"]) != _origin(fields["url"])
    dropped = False
    if fields["key"]:
        key_enc = crypto.seal(settings.DATA_KEY, fields["key"])
    elif form.get("clear_key"):
        key_enc = ""
    else:
        key_enc = "" if moved else ((user["stt_key_enc"] or "") if user["stt_url"] else "")
        dropped = dropped or (moved and bool(user["stt_key_enc"]))
    if fields["headers"]:
        headers_enc = _seal_headers(settings, fields["headers"])
    elif form.get("clear_headers"):
        headers_enc = ""
    else:
        headers_enc = "" if moved else ((user["stt_headers_enc"] or "") if user["stt_url"] else "")
        dropped = dropped or (moved and bool(user["stt_headers_enc"]))
    conn.execute("UPDATE users SET stt_url=?, stt_model=?, stt_key_enc=?, stt_headers_enc=? WHERE id=?",
                 (fields["url"], fields["model"], key_enc, headers_enc, user["id"]))
    if dropped:
        fresh = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        merged = {**dict(fresh), "csrf": user["csrf"]}
        return _account_page(request, merged, notice="O servidor mudou: a chave e os cabeçalhos guardados foram "
                             "removidos por segurança. Informe-os de novo se o novo servidor precisar deles.")
    return RedirectResponse("/conta", status_code=303)


@router.post("/conta/stt/servico")
async def reset_stt(request: Request, user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    auth.check_csrf(request, await request.form())
    conn.execute("UPDATE users SET stt_url=NULL, stt_model=NULL, stt_key_enc=NULL, stt_headers_enc=NULL WHERE id=?",
                 (user["id"],))
    return RedirectResponse("/conta", status_code=303)


# ---------- dono ----------

def _owner_page(request, conn, user, **ctx):
    rows = conn.execute(
        "SELECT u.id, u.email, u.is_owner, u.active, u.created_at, "
        "COALESCE((SELECT sum(size) FROM uploads WHERE user_id=u.id AND status='complete'), 0) AS used, "
        "(SELECT count(*) FROM meetings WHERE user_id=u.id) AS meetings "
        "FROM users u ORDER BY u.id").fetchall()
    users = [{"row": r, "used": _human_size(r["used"])} for r in rows]
    return _page(request, "dono.html", user, users=users, **ctx)


@router.get("/dono", response_class=HTMLResponse)
async def owner_page(request: Request, user=Depends(auth.require_owner), conn=Depends(auth.get_conn)):
    return _owner_page(request, conn, user)


@router.post("/dono/usuarios/{user_id}/reativar")
async def reactivate(request: Request, user_id: int, user=Depends(auth.require_owner), conn=Depends(auth.get_conn)):
    auth.check_csrf(request, await request.form())
    cur = conn.execute("UPDATE users SET active=1 WHERE id=?", (user_id,))
    if cur.rowcount == 0:
        raise HTTPException(404)
    return RedirectResponse("/dono", status_code=303)


@router.post("/dono/usuarios/{user_id}/apagar-dados")
async def delete_user_data(request: Request, user_id: int, user=Depends(auth.require_owner),
                           conn=Depends(auth.get_conn)):
    auth.check_csrf(request, await request.form())
    if conn.execute("SELECT id FROM users WHERE id=? AND is_owner=0", (user_id,)).fetchone() is None:
        raise HTTPException(404)
    ids = [r["id"] for r in conn.execute("SELECT id FROM meetings WHERE user_id=?", (user_id,)).fetchall()]
    try:
        await _delete_meetings(request, user_id, ids)
    except Refused as refused:
        return _error(request, user, "Não foi possível apagar", refused.message, refused.status)
    conn.execute("DELETE FROM deliveries WHERE user_id=?", (user_id,))  # inclusive as sem reunião (eventos do Mac)
    return RedirectResponse("/dono", status_code=303)
