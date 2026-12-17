import logging
import re
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from meetcloud import admin, config, crypto, db
from meetcloud.app import create_app


class FakeMailer:
    def __init__(self, outbox):
        self.outbox = outbox
        self.fail = None

    def send_login(self, email, link):
        if self.fail:
            raise self.fail
        self.outbox.append({"email": email, "link": link})


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def mailer(outbox_mail):
    return FakeMailer(outbox_mail)


@pytest.fixture
def client(settings, conn, fake_s3, mailer, clock):
    app = create_app(settings, conn_factory=lambda: db.connect(settings.DB_PATH),
                     s3=fake_s3, mailer=mailer, clock=clock)
    return TestClient(app)


def add_user(conn, email, owner=False, clock=None):
    cur = conn.execute("INSERT INTO users(email, is_owner, created_at) VALUES (?,?,?)",
                       (email, int(owner), 0))
    return cur.lastrowid


def csrf_from(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def request_login(client, email, ip=None):
    page = client.get("/entrar")
    return client.post("/entrar", data={"email": email, "csrf": csrf_from(page.text)})


def login(client, outbox, email):
    request_login(client, email)
    link = outbox[-1]["link"]
    path = link.replace("http://testserver", "")
    page = client.get(path)
    assert page.status_code == 200
    return client.post(path, data={"csrf": csrf_from(page.text)}, follow_redirects=False)


def page_csrf(client, path="/chaves"):
    return csrf_from(client.get(path).text)


def test_login_link_flow(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    resp = request_login(client, "dono@example.com")
    assert resp.status_code == 200
    assert len(outbox_mail) == 1
    link = outbox_mail[0]["link"]
    assert re.fullmatch(r"http://testserver/entrar/[\w-]+", link)
    path = link.replace("http://testserver", "")
    page = client.get(path)
    assert "Entrar" in page.text and page.status_code == 200
    assert client.cookies.get("session") is None  # GET não consome
    resp = client.post(path, data={"csrf": csrf_from(page.text)}, follow_redirects=False)
    assert resp.status_code == 303
    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=2592000" in cookie
    assert client.get("/chaves").status_code == 200
    again = client.post(path, data={"csrf": csrf_from(client.get(path).text)})
    assert "link inválido ou expirado" in again.text
    row = conn.execute("SELECT token_hash FROM login_tokens").fetchone()
    assert row["token_hash"] == crypto.hash_token(path.rsplit("/", 1)[1])
    assert path.rsplit("/", 1)[1] not in str(conn.execute("SELECT * FROM sessions").fetchall())


def test_login_link_expires_after_15_min(client, conn, outbox_mail, clock):
    add_user(conn, "dono@example.com", owner=True)
    request_login(client, "dono@example.com")
    path = outbox_mail[0]["link"].replace("http://testserver", "")
    page = client.get(path)
    clock.now += 15 * 60 + 1
    resp = client.post(path, data={"csrf": csrf_from(page.text)}, follow_redirects=False)
    assert "link inválido ou expirado" in resp.text
    assert client.cookies.get("session") is None


def test_login_link_from_other_email_is_not_transferable(client, conn, outbox_mail):
    add_user(conn, "a@example.com")
    add_user(conn, "b@example.com")
    request_login(client, "a@example.com")
    request_login(client, "b@example.com")
    assert outbox_mail[0]["link"] != outbox_mail[1]["link"]
    path = outbox_mail[0]["link"].replace("http://testserver", "")
    login_resp = client.post(path, data={"csrf": csrf_from(client.get(path).text)}, follow_redirects=False)
    assert login_resp.status_code == 303
    me = conn.execute("SELECT u.email FROM sessions s JOIN users u ON u.id=s.user_id").fetchone()
    assert me["email"] == "a@example.com"


def test_unknown_email_same_response_no_mail(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    known = request_login(client, "dono@example.com")
    unknown = request_login(client, "ninguem@example.com")
    assert len(outbox_mail) == 1
    strip = lambda r: re.sub(r'name="csrf" value="[^"]+"', "", r.text)
    assert known.status_code == unknown.status_code == 200
    assert strip(known) == strip(unknown)
    # trabalho no banco é feito igualmente; o token do desconhecido nasce inutilizável
    dead = conn.execute("SELECT used_at FROM login_tokens WHERE email='ninguem@example.com'").fetchone()
    assert dead is not None and dead["used_at"] is not None


def test_deactivated_email_gets_no_mail(client, conn, outbox_mail):
    uid = add_user(conn, "x@example.com")
    conn.execute("UPDATE users SET active=0 WHERE id=?", (uid,))
    request_login(client, "x@example.com")
    assert outbox_mail == []


def test_login_rate_limits(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    bodies = [request_login(client, "dono@example.com") for _ in range(6)]
    assert len(outbox_mail) == 5
    strip = lambda r: re.sub(r'name="csrf" value="[^"]+"', "", r.text)
    assert len({strip(b) for b in bodies}) == 1
    outbox_mail.clear()
    emails = [f"u{i}@example.com" for i in range(30)]
    for e in emails:
        add_user(conn, e)
    # 6 pedidos acima já contam para o IP (o 6º não passou do limite por e-mail, mas conta o IP)
    for e in emails[:14]:
        request_login(client, e)
    assert len(outbox_mail) == 14
    request_login(client, emails[14])
    assert len(outbox_mail) == 14  # 21º pedido do IP
    request_login(client, emails[15])
    assert len(outbox_mail) == 14


def test_rate_limit_window_slides(client, conn, outbox_mail, clock):
    add_user(conn, "dono@example.com", owner=True)
    for _ in range(6):
        request_login(client, "dono@example.com")
    assert len(outbox_mail) == 5
    clock.now += 3601
    request_login(client, "dono@example.com")
    assert len(outbox_mail) == 6


def test_resend_failure_shows_generic_error_and_logs_without_key(client, conn, mailer, caplog, settings):
    add_user(conn, "dono@example.com", owner=True)
    mailer.fail = RuntimeError("boom " + "token-secreto")
    with caplog.at_level(logging.DEBUG):
        resp = request_login(client, "dono@example.com")
    assert resp.status_code == 200
    assert "Se o e-mail estiver cadastrado" in resp.text  # mesma página genérica
    assert "falha ao enviar" in caplog.text
    assert settings.RESEND_API_KEY not in caplog.text
    assert "token-secreto" not in caplog.text


def test_resend_mailer_error_has_no_key(settings):
    import httpx
    from meetcloud import mail

    def handler(request):
        return httpx.Response(401, json={"message": "bad"})

    m = mail.ResendMailer("re_supersecret", "Meet <meet@rocketcode.sh>",
                          transport=httpx.MockTransport(handler))
    with pytest.raises(mail.MailError) as err:
        m.send_login("a@example.com", "http://x/entrar/t")
    assert "re_supersecret" not in str(err.value) and "401" in str(err.value)


def test_invite_single_use_and_7_days(client, conn, outbox_mail, clock):
    owner_id = add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    resp = client.post("/dono/convites", data={"csrf": page_csrf(client)})
    link = re.search(r"http://testserver/convite/[\w-]+", resp.text).group(0)
    path = link.replace("http://testserver", "")
    assert crypto.hash_token(path.rsplit("/", 1)[1]) == conn.execute("SELECT token_hash FROM invites").fetchone()[0]
    client.post("/sair", data={"csrf": page_csrf(client)})

    anon = TestClient(client.app)
    outbox_mail.clear()
    page = anon.get(path)
    assert page.status_code == 200
    anon.post(path, data={"email": "novo@example.com", "csrf": csrf_from(page.text)})
    assert len(outbox_mail) == 1
    assert conn.execute("SELECT 1 FROM users WHERE email='novo@example.com'").fetchone() is None
    login_path = outbox_mail[0]["link"].replace("http://testserver", "")
    resp = anon.post(login_path, data={"csrf": csrf_from(anon.get(login_path).text)}, follow_redirects=False)
    assert resp.status_code == 303
    assert conn.execute("SELECT 1 FROM users WHERE email='novo@example.com'").fetchone() is not None
    assert conn.execute("SELECT used_at FROM invites").fetchone()["used_at"] is not None
    # reutilizar o convite
    page = anon.get(path)
    assert "inválido ou expirado" in page.text
    again = TestClient(client.app)
    again.cookies.set("csrf_pre", "abc")
    r = again.post(path, data={"email": "outro@example.com", "csrf": "abc"})
    assert "inválido ou expirado" in r.text
    assert len(outbox_mail) == 1


def test_invite_expires_after_7_days(client, conn, outbox_mail, clock):
    owner_id = add_user(conn, "dono@example.com", owner=True)
    token = crypto.token()
    conn.execute("INSERT INTO invites(token_hash, created_by, expires_at) VALUES (?,?,?)",
                 (crypto.hash_token(token), owner_id, int(clock.now) + 7 * 86400))
    clock.now += 7 * 86400 + 1
    anon = client
    page = anon.get(f"/convite/{token}")
    assert "inválido ou expirado" in page.text


def test_invite_expiring_between_request_and_login_creates_no_account(client, conn, outbox_mail, clock):
    owner_id = add_user(conn, "dono@example.com", owner=True)
    token = crypto.token()
    conn.execute("INSERT INTO invites(token_hash, created_by, expires_at) VALUES (?,?,?)",
                 (crypto.hash_token(token), owner_id, int(clock.now) + 60))
    page = client.get(f"/convite/{token}")
    client.post(f"/convite/{token}", data={"email": "novo@example.com", "csrf": csrf_from(page.text)})
    path = outbox_mail[0]["link"].replace("http://testserver", "")
    clock.now += 61
    resp = client.post(path, data={"csrf": csrf_from(client.get(path).text)})
    assert "link inválido ou expirado" in resp.text
    assert conn.execute("SELECT 1 FROM users WHERE email='novo@example.com'").fetchone() is None


def test_invite_for_existing_email_only_logs_in(client, conn, outbox_mail, clock):
    owner_id = add_user(conn, "dono@example.com", owner=True)
    add_user(conn, "ja@example.com")
    token = crypto.token()
    conn.execute("INSERT INTO invites(token_hash, created_by, expires_at) VALUES (?,?,?)",
                 (crypto.hash_token(token), owner_id, int(clock.now) + 1000))
    page = client.get(f"/convite/{token}")
    client.post(f"/convite/{token}", data={"email": "ja@example.com", "csrf": csrf_from(page.text)})
    path = outbox_mail[0]["link"].replace("http://testserver", "")
    resp = client.post(path, data={"csrf": csrf_from(client.get(path).text)}, follow_redirects=False)
    assert resp.status_code == 303
    assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 2
    assert conn.execute("SELECT used_at FROM invites").fetchone()["used_at"] is None


def test_only_owner_creates_invites(client, conn, outbox_mail):
    add_user(conn, "comum@example.com")
    login(client, outbox_mail, "comum@example.com")
    resp = client.post("/dono/convites", data={"csrf": page_csrf(client)})
    assert resp.status_code == 404
    assert conn.execute("SELECT count(*) FROM invites").fetchone()[0] == 0


def test_only_owner_deactivates(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    victim = add_user(conn, "comum@example.com")
    other = add_user(conn, "outro@example.com")
    login(client, outbox_mail, "outro@example.com")
    resp = client.post(f"/dono/usuarios/{victim}/desativar", data={"csrf": page_csrf(client)})
    assert resp.status_code == 404
    assert conn.execute("SELECT active FROM users WHERE id=?", (victim,)).fetchone()[0] == 1


def test_logout_all_revokes_every_session(client, conn, outbox_mail, settings, fake_s3, mailer, clock):
    add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    second = TestClient(client.app)
    login(second, outbox_mail, "dono@example.com")
    assert second.get("/chaves").status_code == 200
    resp = client.post("/sair-de-todos", data={"csrf": page_csrf(client)}, follow_redirects=False)
    assert resp.status_code == 303
    assert second.get("/chaves", follow_redirects=False).status_code == 303
    assert client.get("/chaves", follow_redirects=False).status_code == 303


def test_logout_revokes_only_current(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    second = TestClient(client.app)
    login(second, outbox_mail, "dono@example.com")
    client.post("/sair", data={"csrf": page_csrf(client)})
    assert client.get("/chaves", follow_redirects=False).status_code == 303
    assert second.get("/chaves").status_code == 200


def test_deactivated_user_session_and_keys_rejected(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    victim = add_user(conn, "comum@example.com")
    user = TestClient(client.app)
    login(user, outbox_mail, "comum@example.com")
    key = re.search(r"mk_[\w-]+", user.post("/chaves", data={"label": "mac", "csrf": page_csrf(user)}).text).group(0)
    assert user.get("/api/ping", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    owner = TestClient(client.app)
    login(owner, outbox_mail, "dono@example.com")
    resp = owner.post(f"/dono/usuarios/{victim}/desativar", data={"csrf": page_csrf(owner)}, follow_redirects=False)
    assert resp.status_code == 303
    assert user.get("/chaves", follow_redirects=False).status_code == 303
    assert user.get("/api/ping", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    outbox_mail.clear()
    request_login(client, "comum@example.com")
    assert outbox_mail == []


def test_owner_cannot_deactivate_owner(client, conn, outbox_mail):
    owner_id = add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    resp = client.post(f"/dono/usuarios/{owner_id}/desativar", data={"csrf": page_csrf(client)})
    assert resp.status_code == 404
    assert conn.execute("SELECT active FROM users WHERE id=?", (owner_id,)).fetchone()[0] == 1


def test_api_key_shown_once_hashed_and_revocable(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    resp = client.post("/chaves", data={"label": "meu mac", "csrf": page_csrf(client)})
    key = re.search(r"mk_[\w-]+", resp.text).group(0)
    rows = conn.execute("SELECT * FROM api_keys").fetchall()
    assert len(rows) == 1 and rows[0]["key_hash"] == crypto.hash_token(key)
    assert key not in str(tuple(rows[0]))
    listing = client.get("/chaves")
    assert key not in listing.text and "meu mac" in listing.text
    assert client.get("/api/ping", headers={"Authorization": f"Bearer {key}"}).json() == {"ok": True}
    assert client.get("/api/ping").status_code == 401
    assert client.get("/api/ping", headers={"Authorization": "Bearer mk_errada"}).status_code == 401
    client.post(f"/chaves/{rows[0]['id']}/revogar", data={"csrf": page_csrf(client)})
    assert client.get("/api/ping", headers={"Authorization": f"Bearer {key}"}).status_code == 401


def test_revoke_other_users_key_404(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    other = add_user(conn, "outro@example.com")
    cur = conn.execute("INSERT INTO api_keys(user_id, key_hash, label, created_at) VALUES (?,?,?,0)",
                       (other, "h", "x"))
    login(client, outbox_mail, "dono@example.com")
    resp = client.post(f"/chaves/{cur.lastrowid}/revogar", data={"csrf": page_csrf(client)})
    assert resp.status_code == 404
    assert conn.execute("SELECT revoked_at FROM api_keys").fetchone()[0] is None


def test_csrf_required_on_forms(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    # anônimo
    assert client.post("/entrar", data={"email": "dono@example.com"}).status_code == 403
    assert outbox_mail == []
    login(client, outbox_mail, "dono@example.com")
    for path, data in [("/chaves", {"label": "x"}), ("/dono/convites", {}), ("/sair-de-todos", {}),
                       ("/sair", {}), ("/chaves/1/revogar", {})]:
        assert client.post(path, data=data).status_code == 403, path
        assert client.post(path, data={**data, "csrf": "errado"}).status_code == 403, path
    assert conn.execute("SELECT count(*) FROM api_keys").fetchone()[0] == 0
    assert client.get("/chaves", follow_redirects=False).status_code == 200  # ainda logado


def test_login_consume_requires_csrf(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    request_login(client, "dono@example.com")
    path = outbox_mail[0]["link"].replace("http://testserver", "")
    assert client.post(path, data={}).status_code == 403
    assert client.post(path, data={"csrf": csrf_from(client.get(path).text)}, follow_redirects=False).status_code == 303


def test_unauthenticated_redirects_pages_and_401_api(client):
    resp = client.get("/chaves", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"] == "/entrar"
    assert client.get("/api/ping").status_code == 401


def test_session_expires_after_30_days(client, conn, outbox_mail, clock):
    add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    clock.now += 30 * 86400 + 1
    assert client.get("/chaves", follow_redirects=False).status_code == 303


def test_session_stored_hashed(client, conn, outbox_mail):
    add_user(conn, "dono@example.com", owner=True)
    login(client, outbox_mail, "dono@example.com")
    cookie = client.cookies.get("session")
    assert crypto.hash_token(cookie) == conn.execute("SELECT token_hash FROM sessions").fetchone()[0]


def test_secure_cookie_follows_setting(settings, conn, fake_s3, mailer, clock, outbox_mail):
    from dataclasses import replace
    s = replace(settings, SECURE_COOKIES=True)
    app = create_app(s, conn_factory=lambda: db.connect(s.DB_PATH), s3=fake_s3, mailer=mailer, clock=clock)
    c = TestClient(app, base_url="https://testserver")
    add_user(conn, "dono@example.com", owner=True)
    request_login(c, "dono@example.com")
    path = outbox_mail[0]["link"].replace("http://testserver", "")
    resp = c.post(path, data={"csrf": csrf_from(c.get(path).text)}, follow_redirects=False)
    assert "secure" in resp.headers["set-cookie"].lower()


def test_mail_dry_run_refused_with_https(settings):
    from dataclasses import asdict
    env = {k: str(v) for k, v in asdict(settings).items()}
    env["MAIL_DRY_RUN"] = "1"
    config.Settings.from_env(env)  # http: ok
    env["BASE_URL"] = "https://meet.rocketcode.sh"
    with pytest.raises(SystemExit):
        config.Settings.from_env(env)
    env["MAIL_DRY_RUN"] = "0"
    assert config.Settings.from_env(env).MAIL_DRY_RUN is False


def test_log_mailer_writes_link(caplog):
    from meetcloud import mail
    with caplog.at_level(logging.INFO):
        mail.LogMailer().send_login("a@example.com", "http://x/entrar/abc")
    assert "http://x/entrar/abc" in caplog.text


def test_main_factory_wires_dry_run(settings, monkeypatch):
    from dataclasses import asdict
    from meetcloud import app as app_module, mail
    env = {k: str(v) for k, v in asdict(settings).items()}
    env["MAIL_DRY_RUN"] = "1"
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    application = app_module.main()
    assert isinstance(application.state.mailer, mail.LogMailer)
    assert db.connect(settings.DB_PATH).execute("PRAGMA user_version").fetchone()[0] >= 1
    monkeypatch.setenv("MAIL_DRY_RUN", "0")
    assert isinstance(app_module.main().state.mailer, mail.ResendMailer)


def test_create_owner_cli_once(settings, conn, capsys):
    env = {"DB_PATH": settings.DB_PATH}
    assert admin.main(["create-owner", "Dono@Example.com"], env) == 0
    row = conn.execute("SELECT email, is_owner, active FROM users").fetchone()
    assert tuple(row) == ("dono@example.com", 1, 1)
    assert admin.main(["create-owner", "outro@example.com"], env) == 1
    assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert "já existe" in capsys.readouterr().err


def test_create_owner_cli_module_entrypoint(settings, tmp_path):
    res = subprocess.run([sys.executable, "-m", "meetcloud.admin", "create-owner", "a@example.com"],
                         env={"DB_PATH": str(tmp_path / "x.db"), "PATH": ""}, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def _access_record(path):
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", path, "1.1", 200), None)


@pytest.mark.parametrize("prefix", ["/entrar", "/convite", "/d"])
def test_access_log_filter_redacts_tokens(prefix):
    from meetcloud.app import RedactTokensFilter
    secret = "abcDEF123_-xyzSECRET"
    for suffix in ("", "?x=1"):
        record = _access_record(f"{prefix}/{secret}{suffix}")
        assert RedactTokensFilter().filter(record) is True
        text = record.getMessage()
        assert secret not in text and secret not in repr(record.args)
        assert f"{prefix}/[redacted]" in text
    other = _access_record("/chaves")
    RedactTokensFilter().filter(other)
    assert "/chaves" in other.getMessage()


def test_main_installs_access_log_filter(settings, monkeypatch):
    from dataclasses import asdict
    from meetcloud import app as app_module
    for k, v in asdict(settings).items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setenv("MAIL_DRY_RUN", "1")
    logger = logging.getLogger("uvicorn.access")
    for f in [f for f in logger.filters if isinstance(f, app_module.RedactTokensFilter)]:
        logger.removeFilter(f)
    app_module.main()
    app_module.main()
    added = [f for f in logger.filters if isinstance(f, app_module.RedactTokensFilter)]
    assert len(added) == 1
    for f in added:
        logger.removeFilter(f)
