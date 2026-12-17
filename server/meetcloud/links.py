"""Links de download assinados (/d/<token>) e entrega em streaming dos arquivos de uma reunião.

O token é base64url de `user_id|key|exp` mais um HMAC-SHA256 (LINK_KEY). `object_key` é a
única fonte das chaves dos objetos de uma reunião (o worker também a usa para gravá-los).
Rotas async; o S3 (bloqueante) roda fora do laço de eventos e a resposta é sempre fechada.
"""
import base64
import binascii
import hashlib
import hmac
import http.client
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from . import auth

log = logging.getLogger("meetcloud.links")

LINK_TTL = 7 * 86400
KINDS = ("video", "audio", "transcript")
_SUFFIX = {"audio": ".m4a", "transcript": ".txt"}
FIXED_TYPE = {"audio": "audio/mp4", "transcript": "text/plain; charset=utf-8"}
_PASS_HEADERS = ("content-range", "content-length", "accept-ranges")

router = APIRouter()


class InvalidLink(Exception):
    pass


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text):
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise InvalidLink() from None


class Links:
    def __init__(self, settings):
        self.settings = settings

    def _mac(self, payload):
        return hmac.new(self.settings.LINK_KEY.encode(), payload, hashlib.sha256).digest()

    def make(self, user_id, key, *, now):
        payload = f"{int(user_id)}|{key}|{int(now) + LINK_TTL}".encode()
        token = f"{_b64(payload)}.{_b64(self._mac(payload))}"
        return f"{self.settings.BASE_URL.rstrip('/')}/d/{token}"

    def verify(self, token, *, now):
        """Devolve (user_id, key) ou levanta InvalidLink (assinatura ruim, formato ruim ou vencido)."""
        encoded, sep, signature = (token or "").partition(".")
        if not sep:
            raise InvalidLink()
        payload = _unb64(encoded)
        if not hmac.compare_digest(self._mac(payload), _unb64(signature)):
            raise InvalidLink()
        try:
            text = payload.decode()
            user, _, rest = text.partition("|")
            key, _, exp = rest.rpartition("|")
            user_id, exp = int(user), int(exp)
        except ValueError:
            raise InvalidLink() from None
        if not key or exp <= now:
            raise InvalidLink()
        return user_id, key


def object_key(conn, user_id, meeting_id, kind):
    """Chave do objeto no bucket: vídeo = upload completo; áudio/transcrição só com a reunião `done`."""
    meeting = conn.execute("SELECT status FROM meetings WHERE user_id=? AND id=?",
                           (user_id, meeting_id)).fetchone()
    if meeting is None:
        return None
    upload = conn.execute("SELECT key FROM uploads WHERE user_id=? AND meeting_id=? AND status='complete' "
                          "ORDER BY id DESC LIMIT 1", (user_id, meeting_id)).fetchone()
    if upload is None:
        return None
    if kind == "video":
        return upload["key"]
    if kind not in _SUFFIX or meeting["status"] != "done":
        return None
    return derived_key(upload["key"], kind)


def derived_key(video_key, kind):
    """Chave do áudio/transcrição: mesmo diretório e nome do vídeo com .m4a/.txt (regra única, usada pelo worker)."""
    directory, _, filename = video_key.rpartition("/")
    stem = filename.rpartition(".")[0] or filename
    return f"{directory}/{stem}{_SUFFIX[kind]}"


def _disposition(filename):
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


class _ClosingStreamingResponse(StreamingResponse):
    """Garante o close() da resposta do S3 mesmo se o envio falhar (cliente caiu) antes do gerador rodar."""

    def __init__(self, s3_response, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._s3_response = s3_response

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await run_in_threadpool(self._s3_response.close)


async def _stream(request, key, kind):
    s3 = request.app.state.s3
    storage = request.app.state.settings.storage
    range_header = request.headers.get("range")
    try:
        resp = await run_in_threadpool(lambda: s3.get_object(storage, key, range_header=range_header))
    except (s3.S3Error, OSError, http.client.HTTPException) as exc:
        status = getattr(exc, "status", None) if isinstance(exc, s3.S3Error) else None
        if status == 404:
            raise HTTPException(404) from None
        if status == 416:
            headers = {k: v for k, v in getattr(exc, "headers", {}).items() if k == "content-range"}
            return Response(status_code=416, headers=headers)
        log.error("falha ao ler objeto do bucket (%s, status %s)", type(exc).__name__, status)
        raise HTTPException(502) from None
    headers = {name: resp.headers[name] for name in _PASS_HEADERS if name in resp.headers}
    headers["Content-Disposition"] = _disposition(key.rpartition("/")[2])
    content_type = FIXED_TYPE.get(kind) or resp.headers.get("content-type") or "application/octet-stream"

    async def body():
        try:
            async for chunk in iterate_in_threadpool(resp.iter(1 << 20)):
                yield chunk
        finally:
            resp.close()

    return _ClosingStreamingResponse(resp, body(), status_code=resp.status, headers=headers,
                                     media_type=content_type)


@router.get("/d/{token}")
async def download_by_token(token: str, request: Request, conn=Depends(auth.get_conn)):
    try:
        user_id, key = Links(request.app.state.settings).verify(token, now=auth.now_of(request))
    except InvalidLink:
        raise HTTPException(404) from None
    if conn.execute("SELECT 1 FROM users WHERE id=? AND active=1", (user_id,)).fetchone() is None:
        raise HTTPException(404)
    parts = key.split("/", 3)
    if len(parts) != 4 or parts[0] != "u" or parts[1] != str(user_id):
        raise HTTPException(404)
    kind = next((k for k in KINDS if object_key(conn, user_id, parts[2], k) == key), None)
    if kind is None:
        raise HTTPException(404)
    return await _stream(request, key, kind)


@router.get("/reunioes/{meeting_id}/arquivo/{kind}")
async def download_from_panel(meeting_id: str, kind: str, request: Request,
                              user=Depends(auth.current_user), conn=Depends(auth.get_conn)):
    key = object_key(conn, user["id"], meeting_id, kind) if kind in KINDS else None
    if key is None:
        raise HTTPException(404)
    return await _stream(request, key, kind)
