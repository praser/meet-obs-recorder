import hmac
import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from meetcloud import crypto

log = logging.getLogger("meetcloud.auth")

LOGIN_TTL = 15 * 60
INVITE_TTL = 7 * 86400
SESSION_TTL = 30 * 86400
EMAIL_LIMIT = (5, 3600)
IP_LIMIT = (20, 3600)
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
SESSION_COOKIE = "session"
PRE_CSRF_COOKIE = "csrf_pre"

router = APIRouter()


class NeedsLogin(Exception):
    pass


async def needs_login_handler(request, exc):
    if request.url.path.startswith("/api"):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return RedirectResponse("/entrar", status_code=303)


def now_of(request):
    return int(request.app.state.clock())


async def get_conn(request: Request):
    conn = request.app.state.conn_factory()
    try:
        yield conn
    finally:
        conn.close()


def _eq(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


# ---------- limites ----------

def rate_limited(conn, kind, subject, limit, window_s, now):
    """True se o limite já foi atingido; caso contrário registra o evento e devolve False."""
    conn.execute("DELETE FROM rate_events WHERE at < ?", (now - 86400,))
    count = conn.execute(
        "SELECT count(*) FROM rate_events WHERE kind=? AND subject=? AND at > ?",
        (kind, subject, now - window_s)).fetchone()[0]
    if count >= limit:
        return True
    conn.execute("INSERT INTO rate_events(kind, subject, at) VALUES (?,?,?)", (kind, subject, now))
    return False


# ---------- usuário atual ----------

async def current_user(request: Request, conn=Depends(get_conn)):
    cookie = request.cookies.get(SESSION_COOKIE)
    if not cookie:
        raise NeedsLogin()
    digest = crypto.hash_token(cookie)
    row = conn.execute(
        "SELECT u.*, s.id AS session_id, s.csrf AS csrf, s.token_hash AS session_hash "
        "FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.active=1",
        (digest, now_of(request))).fetchone()
    if row is None or not _eq(row["session_hash"], digest):
        raise NeedsLogin()
    request.state.csrf = row["csrf"]
    return row


async def api_user(request: Request, conn=Depends(get_conn)):
    header = request.headers.get("authorization", "")
    scheme, _, key = header.partition(" ")
    if scheme.lower() != "bearer" or not key.strip():
        raise NeedsLogin()
    digest = crypto.hash_token(key.strip())
    row = conn.execute(
        "SELECT u.*, k.id AS key_id, k.key_hash AS key_hash FROM api_keys k JOIN users u ON u.id=k.user_id "
        "WHERE k.key_hash=? AND k.revoked_at IS NULL AND u.active=1", (digest,)).fetchone()
    if row is None or not _eq(row["key_hash"], digest):
        raise NeedsLogin()
    return row


async def require_owner(user=Depends(current_user)):
    if not user["is_owner"]:
        raise HTTPException(404)
    return user


def check_csrf(request, form):
    sent = form.get("csrf")
    expected = getattr(request.state, "csrf", None) or request.cookies.get(PRE_CSRF_COOKIE)
    if not isinstance(sent, str) or not expected or not _eq(sent, expected):
        raise HTTPException(403, "token CSRF inválido")


# ---------- respostas ----------

def render(request, name, *, status=200, user=None, **ctx):
    """Renderiza o template; páginas anônimas ganham o cookie de CSRF (double submit)."""
    settings = request.app.state.settings
    new_pre = None
    if user is not None:
        csrf = user["csrf"]
    else:
        csrf = request.cookies.get(PRE_CSRF_COOKIE)
        if not csrf:
            csrf = new_pre = crypto.token()
    response = request.app.state.templates.TemplateResponse(
        request, name, {"csrf": csrf, "user": user, **ctx}, status_code=status)
    if new_pre:
        response.set_cookie(PRE_CSRF_COOKIE, new_pre, httponly=True, samesite="lax",
                            secure=settings.SECURE_COOKIES, path="/")
    return response


def invalid_link(request, what="link"):
    return render(request, "erro.html", status=400,
                  title=f"{what.capitalize()} inválido ou expirado",
                  message=f"Motivo: {what} inválido ou expirado. Peça um novo para continuar.")


def _base(request):
    return request.app.state.settings.BASE_URL.rstrip("/")


def _client_ip(request):
    return request.client.host if request.client else "desconhecido"


def _send_login_mail(app, email, link):
    try:
        app.state.mailer.send_login(email, link)
    except Exception as exc:
        detail = str(exc) if exc.__class__.__name__ == "MailError" else ""
        log.error("falha ao enviar o e-mail de login (%s) %s", type(exc).__name__, detail)


def _normalize(value):
    email = (value or "").strip().lower() if isinstance(value, str) else ""
    return email if len(email) <= 254 and EMAIL_RE.fullmatch(email) else ""


def _issue_login_token(conn, email, now, *, deliver, invite_id=None):
    """Sempre gera, faz o hash e grava o token; para quem não vai receber ele nasce já usado."""
    raw = crypto.token()
    conn.execute(
        "INSERT INTO login_tokens(email, token_hash, expires_at, used_at, invite_id) VALUES (?,?,?,?,?)",
        (email, crypto.hash_token(raw), now + LOGIN_TTL, None if deliver else now, invite_id))
    conn.execute("DELETE FROM login_tokens WHERE expires_at < ?", (now - 86400,))
    return raw


def _limits_exceeded(conn, request, email, now):
    by_email = rate_limited(conn, "login_email", crypto.hash_token(email), *EMAIL_LIMIT, now)
    by_ip = rate_limited(conn, "login_ip", _client_ip(request), *IP_LIMIT, now)
    return by_email or by_ip


def _find_invite(conn, raw, now):
    digest = crypto.hash_token(raw)
    row = conn.execute("SELECT * FROM invites WHERE token_hash=?", (digest,)).fetchone()
    if row is None or not _eq(row["token_hash"], digest) or row["used_at"] is not None or row["expires_at"] < now:
        return None
    return row


# ---------- login ----------

@router.get("/entrar", response_class=HTMLResponse)
async def entrar_form(request: Request):
    return render(request, "entrar.html")


@router.post("/entrar", response_class=HTMLResponse)
async def entrar_post(request: Request, background: BackgroundTasks, conn=Depends(get_conn)):
    form = await request.form()
    check_csrf(request, form)
    now = now_of(request)
    email = _normalize(form.get("email"))
    limited = _limits_exceeded(conn, request, email, now)
    user = conn.execute("SELECT id FROM users WHERE email=? AND active=1", (email,)).fetchone() if email else None
    deliver = user is not None and not limited
    raw = _issue_login_token(conn, email, now, deliver=deliver)
    if deliver:
        background.add_task(_send_login_mail, request.app, email, f"{_base(request)}/entrar/{raw}")
    return render(request, "entrar_enviado.html")


@router.get("/entrar/{token}", response_class=HTMLResponse)
async def entrar_confirmar(request: Request, token: str):
    return render(request, "entrar_confirmar.html", action=f"/entrar/{quote(token, safe='')}")


def consume_login(conn, raw, now):
    """Consome o link de login (uso único). Devolve o id do usuário ou None."""
    digest = crypto.hash_token(raw)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM login_tokens WHERE token_hash=?", (digest,)).fetchone()
        if (row is None or not _eq(row["token_hash"], digest) or row["used_at"] is not None
                or row["expires_at"] < now):
            conn.execute("ROLLBACK")
            return None
        conn.execute("UPDATE login_tokens SET used_at=? WHERE id=?", (now, row["id"]))
        user = conn.execute("SELECT id, active FROM users WHERE email=?", (row["email"],)).fetchone()
        if user is not None:
            uid = user["id"] if user["active"] else None
        else:
            invite = None
            if row["invite_id"] is not None:
                invite = conn.execute("SELECT * FROM invites WHERE id=? AND used_at IS NULL AND expires_at >= ?",
                                      (row["invite_id"], now)).fetchone()
            uid = None
            if invite is not None:
                uid = conn.execute("INSERT INTO users(email, created_at) VALUES (?,?)",
                                   (row["email"], now)).lastrowid
                conn.execute("UPDATE invites SET used_at=? WHERE id=?", (now, invite["id"]))
        conn.execute("COMMIT")
        return uid
    except Exception:
        conn.execute("ROLLBACK")
        raise


@router.post("/entrar/{token}")
async def entrar_consumir(request: Request, token: str, conn=Depends(get_conn)):
    form = await request.form()
    check_csrf(request, form)
    now = now_of(request)
    uid = consume_login(conn, token, now)
    if uid is None:
        return invalid_link(request)
    raw = crypto.token()
    conn.execute("INSERT INTO sessions(user_id, token_hash, csrf, expires_at) VALUES (?,?,?,?)",
                 (uid, crypto.hash_token(raw), crypto.token(), now + SESSION_TTL))
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now - 86400,))
    response = RedirectResponse("/chaves", status_code=303)
    response.set_cookie(SESSION_COOKIE, raw, max_age=SESSION_TTL, httponly=True, samesite="lax",
                        secure=request.app.state.settings.SECURE_COOKIES, path="/")
    response.delete_cookie(PRE_CSRF_COOKIE, path="/")
    return response


@router.post("/sair")
async def sair(request: Request, user=Depends(current_user), conn=Depends(get_conn)):
    check_csrf(request, await request.form())
    conn.execute("UPDATE sessions SET revoked_at=? WHERE id=?", (now_of(request), user["session_id"]))
    response = RedirectResponse("/entrar", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@router.post("/sair-de-todos")
async def sair_de_todos(request: Request, user=Depends(current_user), conn=Depends(get_conn)):
    check_csrf(request, await request.form())
    conn.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                 (now_of(request), user["id"]))
    response = RedirectResponse("/entrar", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ---------- convites ----------

@router.get("/convite/{token}", response_class=HTMLResponse)
async def convite_form(request: Request, token: str, conn=Depends(get_conn)):
    if _find_invite(conn, token, now_of(request)) is None:
        return invalid_link(request, "convite")
    return render(request, "convite.html", action=f"/convite/{quote(token, safe='')}")


@router.post("/convite/{token}", response_class=HTMLResponse)
async def convite_post(request: Request, token: str, background: BackgroundTasks, conn=Depends(get_conn)):
    form = await request.form()
    check_csrf(request, form)
    now = now_of(request)
    invite = _find_invite(conn, token, now)
    if invite is None:
        return invalid_link(request, "convite")
    email = _normalize(form.get("email"))
    limited = _limits_exceeded(conn, request, email, now)
    deliver = bool(email) and not limited
    raw = _issue_login_token(conn, email, now, deliver=deliver, invite_id=invite["id"])
    if deliver:
        background.add_task(_send_login_mail, request.app, email, f"{_base(request)}/entrar/{raw}")
    return render(request, "entrar_enviado.html")


@router.post("/dono/convites", response_class=HTMLResponse)
async def criar_convite(request: Request, user=Depends(require_owner), conn=Depends(get_conn)):
    check_csrf(request, await request.form())
    now = now_of(request)
    raw = crypto.token()
    conn.execute("INSERT INTO invites(token_hash, created_by, expires_at) VALUES (?,?,?)",
                 (crypto.hash_token(raw), user["id"], now + INVITE_TTL))
    return render(request, "convite_criado.html", user=user, nav=True, link=f"{_base(request)}/convite/{raw}")


@router.post("/dono/usuarios/{user_id}/desativar")
async def desativar(request: Request, user_id: int, user=Depends(require_owner), conn=Depends(get_conn)):
    check_csrf(request, await request.form())
    target = conn.execute("SELECT id FROM users WHERE id=? AND is_owner=0", (user_id,)).fetchone()
    if target is None:
        raise HTTPException(404)
    conn.execute("UPDATE users SET active=0 WHERE id=?", (user_id,))
    conn.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                 (now_of(request), user_id))
    return RedirectResponse("/dono", status_code=303)


# ---------- chaves de envio ----------

def _keys_page(request, conn, user, new_key=None):
    keys = conn.execute("SELECT id, label, created_at FROM api_keys WHERE user_id=? AND revoked_at IS NULL "
                        "ORDER BY id", (user["id"],)).fetchall()
    return render(request, "chaves.html", user=user, nav=True, keys=keys, new_key=new_key)


@router.get("/chaves", response_class=HTMLResponse)
async def chaves(request: Request, user=Depends(current_user), conn=Depends(get_conn)):
    return _keys_page(request, conn, user)


@router.post("/chaves", response_class=HTMLResponse)
async def criar_chave(request: Request, user=Depends(current_user), conn=Depends(get_conn)):
    form = await request.form()
    check_csrf(request, form)
    label = str(form.get("label") or "").strip()[:80]
    key = "mk_" + crypto.token()
    conn.execute("INSERT INTO api_keys(user_id, key_hash, label, created_at) VALUES (?,?,?,?)",
                 (user["id"], crypto.hash_token(key), label, now_of(request)))
    return _keys_page(request, conn, user, new_key=key)


@router.post("/chaves/{key_id}/revogar")
async def revogar_chave(request: Request, key_id: int, user=Depends(current_user), conn=Depends(get_conn)):
    check_csrf(request, await request.form())
    cur = conn.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND user_id=? AND revoked_at IS NULL",
                       (now_of(request), key_id, user["id"]))
    if cur.rowcount == 0:
        raise HTTPException(404)
    return RedirectResponse("/chaves", status_code=303)


@router.get("/api/ping")
async def ping(user=Depends(api_user)):
    return {"ok": True}
