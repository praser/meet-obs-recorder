import json
import re

import pytest
from fastapi.testclient import TestClient

from meetcloud import crypto, db
from test_auth import add_user, clock, client, csrf_from, login, mailer, page_csrf  # noqa: F401

PUBLIC = "https://93.184.216.34/hook"


def as_user(client, conn, outbox, email, owner=False):
    uid = add_user(conn, email, owner=owner)
    other = TestClient(client.app)
    login(other, outbox, email)
    return uid, other


def add_meeting(conn, uid, mid="m1", status="done", with_upload=True, upload_status="complete", fake_s3=None, room="abc-defg-hij"):
    conn.execute("INSERT INTO meetings(id, user_id, room, status, created_at, language) VALUES (?,?,?,?,1800000000,'pt')",
                 (mid, uid, room, status))
    key = f"u/{uid}/{mid}/video.mov"
    if with_upload:
        conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, status, updated_at) "
                     "VALUES (?,?,?,?,10,10,?,0)", (uid, mid, key, "up-open", upload_status))
        conn.execute("INSERT INTO jobs(user_id, meeting_id, status, updated_at) VALUES (?,?, 'queued', 0)", (uid, mid))
    if fake_s3 is not None:
        fake_s3.objects[key] = b"video"
        fake_s3.objects[f"u/{uid}/{mid}/video.m4a"] = b"audio"
        fake_s3.objects[f"u/{uid}/{mid}/video.txt"] = b"texto"
    return key


def post(c, path, data=None, page="/webhooks"):
    return c.post(path, data={**(data or {}), "csrf": page_csrf(c, page)}, follow_redirects=False)


def hook_form(**over):
    form = {"url": PUBLIC, "method": "POST", "events": ["*"], "headers": ""}
    form.update(over)
    return form


# ---------- reuniões ----------

def test_meetings_list_only_own(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    b = add_user(conn, "b@example.com")
    add_meeting(conn, a, "mine", room="sala-minha")
    add_meeting(conn, b, "theirs", room="sala-alheia")
    page = ca.get("/")
    assert page.status_code == 200
    assert "sala-minha" in page.text and "sala-alheia" not in page.text
    assert "/reunioes/mine/arquivo/video" in page.text


def test_meeting_other_user_404(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    b = add_user(conn, "b@example.com")
    key = add_meeting(conn, b, "theirs", fake_s3=fake_s3)
    assert ca.get("/reunioes/theirs").status_code == 404
    assert post(ca, "/reunioes/theirs/apagar", page="/").status_code == 404
    assert key in fake_s3.objects
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (b,)).fetchone()[0] == 1


def test_meeting_detail_shows_own(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    page = ca.get("/reunioes/m1")
    assert page.status_code == 200 and "abc-defg-hij" in page.text
    assert "/reunioes/m1/arquivo/transcript" in page.text


def test_delete_meeting_removes_objects(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    b = add_user(conn, "b@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    add_meeting(conn, b, "m1", fake_s3=fake_s3)
    resp = post(ca, "/reunioes/m1/apagar", page="/reunioes/m1")
    assert resp.status_code == 303
    assert sorted(fake_s3.objects) == [f"u/{b}/m1/video.m4a", f"u/{b}/m1/video.mov", f"u/{b}/m1/video.txt"]
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (a,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM jobs WHERE user_id=?", (a,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM uploads WHERE user_id=?", (a,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (b,)).fetchone()[0] == 1


def test_delete_meeting_refused_while_processing(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="processing", fake_s3=fake_s3)
    resp = post(ca, "/reunioes/m1/apagar", page="/reunioes/m1")
    assert resp.status_code == 409 and "processamento" in resp.text
    assert len(fake_s3.objects) == 3
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 1


def test_delete_uploading_meeting_aborts_open_upload(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="uploading", upload_status="open")
    fake_s3.multiparts["up-open"] = {"key": f"u/{a}/m1/video.mov", "parts": {1: b"x"}}
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 303
    assert "up-open" not in fake_s3.multiparts
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0


def test_delete_meeting_storage_failure_keeps_rows(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)

    def boom(*args, **kwargs):
        raise fake_s3.S3Error("HTTP 500: x", 500)
    fake_s3.delete_object = boom
    resp = post(ca, "/reunioes/m1/apagar", page="/reunioes/m1")
    assert resp.status_code == 502
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 1


# ---------- webhooks ----------

def test_webhook_private_url_rejected_with_message(client, conn, outbox_mail, caplog):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    caplog.set_level("DEBUG")
    resp = post(ca, "/webhooks", hook_form(url="http://127.0.0.1:8080/segredo-na-url"))
    assert resp.status_code == 400
    assert "não é permitido" in resp.text or "interna" in resp.text
    assert conn.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 0
    assert "segredo-na-url" not in caplog.text


def test_webhook_invalid_url_rejected(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    for url in ("ftp://example.com/x", "isso nao e url", ""):
        assert post(ca, "/webhooks", hook_form(url=url)).status_code == 400
    assert conn.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 0


@pytest.mark.parametrize("over", [
    {"method": "TRACE"},
    {"events": ["nao.existe"]},
    {"events": []},
    {"headers": "Host: x"},
    {"headers": "content-LENGTH: 1"},
    {"headers": "Transfer-Encoding: chunked"},
    {"headers": "Connection: close"},
    {"headers": "Bad Name: x"},
    {"headers": "X-A: a\x00b"},
    {"headers": "X-A: a\rb: c"},
    {"headers": "sem-dois-pontos"},
    {"headers": "X-A: 1\nx-a: 2"},
])
def test_webhook_validation_rejects(client, conn, outbox_mail, over):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert post(ca, "/webhooks", hook_form(**over)).status_code == 400
    assert conn.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 0


def test_webhook_allow_private_for_tests(client, conn, outbox_mail, settings):
    import dataclasses
    client.app.state.settings = dataclasses.replace(settings, ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=True)
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert post(ca, "/webhooks", hook_form(url="http://127.0.0.1:9/x")).status_code == 200


def test_webhook_secret_stored_encrypted_not_shown(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    resp = post(ca, "/webhooks", hook_form(method="put", events=["upload.finished", "meeting.started"],
                                           headers="Authorization: Bearer tok-123\nX-Extra: valor-secreto"))
    assert resp.status_code == 200
    secret = re.search(r"whsec_[\w-]+", resp.text).group(0)
    row = conn.execute("SELECT * FROM webhooks").fetchone()
    assert row["method"] == "PUT"
    assert json.loads(row["events_json"]) == ["upload.finished", "meeting.started"]
    assert secret not in row["secret_enc"] and crypto.open_(settings.DATA_KEY, row["secret_enc"]) == secret
    assert "tok-123" not in row["headers_enc"]
    assert json.loads(crypto.open_(settings.DATA_KEY, row["headers_enc"])) == {
        "Authorization": "Bearer tok-123", "X-Extra": "valor-secreto"}
    assert "tok-123" not in resp.text and "valor-secreto" not in resp.text
    for path in ("/webhooks", f"/webhooks/{row['id']}"):
        page = ca.get(path)
        assert secret not in page.text and "tok-123" not in page.text and "valor-secreto" not in page.text
        assert "definido" in page.text and "Authorization" in page.text


def test_webhook_secret_rotation_shown_once(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    first = re.search(r"whsec_[\w-]+", post(ca, "/webhooks", hook_form()).text).group(0)
    hid = conn.execute("SELECT id FROM webhooks").fetchone()[0]
    resp = post(ca, f"/webhooks/{hid}/segredo")
    second = re.search(r"whsec_[\w-]+", resp.text).group(0)
    assert second != first
    assert crypto.open_(settings.DATA_KEY, conn.execute("SELECT secret_enc FROM webhooks").fetchone()[0]) == second
    assert second not in ca.get("/webhooks").text


def test_webhook_edit_keeps_secret_and_headers_when_blank(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    post(ca, "/webhooks", hook_form(headers="X-Token: abc"))
    before = conn.execute("SELECT * FROM webhooks").fetchone()
    resp = post(ca, f"/webhooks/{before['id']}", hook_form(url="https://93.184.216.34/novo", method="PATCH",
                                                            events=["*"], headers=""), page=f"/webhooks/{before['id']}")
    assert resp.status_code == 303
    after = conn.execute("SELECT * FROM webhooks").fetchone()
    assert after["url"].endswith("/novo") and after["method"] == "PATCH"
    assert after["secret_enc"] == before["secret_enc"] and after["headers_enc"] == before["headers_enc"]
    post(ca, f"/webhooks/{before['id']}", hook_form(headers="X-Novo: 1"), page=f"/webhooks/{before['id']}")
    assert json.loads(crypto.open_(settings.DATA_KEY, conn.execute("SELECT headers_enc FROM webhooks").fetchone()[0])) == {"X-Novo": "1"}
    post(ca, f"/webhooks/{before['id']}", hook_form(clear_headers="1"), page=f"/webhooks/{before['id']}")
    assert conn.execute("SELECT headers_enc FROM webhooks").fetchone()[0] == ""


def test_webhook_edit_validates(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    post(ca, "/webhooks", hook_form())
    hid = conn.execute("SELECT id FROM webhooks").fetchone()[0]
    resp = post(ca, f"/webhooks/{hid}", hook_form(url="http://10.0.0.1/x"), page=f"/webhooks/{hid}")
    assert resp.status_code == 400
    assert conn.execute("SELECT url FROM webhooks").fetchone()[0] == PUBLIC


def test_webhook_delete(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    post(ca, "/webhooks", hook_form())
    hid = conn.execute("SELECT id FROM webhooks").fetchone()[0]
    assert post(ca, f"/webhooks/{hid}/apagar").status_code == 303
    assert conn.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 0


def test_webhook_other_user_404(client, conn, outbox_mail, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    b = add_user(conn, "b@example.com")
    hid = conn.execute("INSERT INTO webhooks(user_id, url, secret_enc) VALUES (?,?,?)",
                       (b, PUBLIC, crypto.seal(settings.DATA_KEY, "s"))).lastrowid
    assert ca.get(f"/webhooks/{hid}").status_code == 404
    assert post(ca, f"/webhooks/{hid}", hook_form()).status_code == 404
    assert post(ca, f"/webhooks/{hid}/segredo").status_code == 404
    assert post(ca, f"/webhooks/{hid}/apagar").status_code == 404
    assert "93.184.216.34" not in ca.get("/webhooks").text
    assert conn.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 1


def test_panel_posts_require_csrf(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com", owner=True)
    add_meeting(conn, a, "m1", status="done")
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?,?)", (a, PUBLIC))
    paths = ["/reunioes/m1/apagar", "/webhooks", "/webhooks/1", "/webhooks/1/segredo", "/webhooks/1/apagar",
             "/conta/idioma", "/dono/usuarios/99/reativar", "/dono/usuarios/99/apagar-dados"]
    for path in paths:
        assert ca.post(path, data={"url": PUBLIC}).status_code == 403, path
    assert ca.post("/webhooks", data={"url": PUBLIC, "csrf": "errado"}).status_code == 403


# ---------- conta ----------

def test_language_validation(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")

    def set_lang(value):
        return post(ca, "/conta/idioma", {"language": value}, page="/conta")

    assert set_lang("en").status_code == 303
    assert conn.execute("SELECT language FROM users WHERE id=?", (a,)).fetchone()[0] == "en"
    assert set_lang("").status_code == 303
    assert conn.execute("SELECT language FROM users WHERE id=?", (a,)).fetchone()[0] == ""
    assert set_lang("Portuguese").status_code == 303
    assert conn.execute("SELECT language FROM users WHERE id=?", (a,)).fetchone()[0] == "pt"
    set_lang("en")
    for bad in ("klingon", "e", "e1", "../x", "<script>"):
        assert set_lang(bad).status_code == 400, bad
        assert conn.execute("SELECT language FROM users WHERE id=?", (a,)).fetchone()[0] == "en"
    assert "en" in ca.get("/conta").text


def test_account_page_has_logout_all(client, conn, outbox_mail):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert "/sair-de-todos" in ca.get("/conta").text


# ---------- dono ----------

def test_owner_page_404_for_non_owner(client, conn, outbox_mail):
    owner = add_user(conn, "dono@example.com", owner=True)
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert ca.get("/dono").status_code == 404
    for path in (f"/dono/usuarios/{a}/reativar", f"/dono/usuarios/{owner}/apagar-dados", "/dono/convites"):
        assert post(ca, path).status_code == 404, path


def test_owner_page_lists_users_and_space(client, conn, outbox_mail):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    b = add_user(conn, "b@example.com")
    add_meeting(conn, b, "m1")
    conn.execute("UPDATE uploads SET size=? WHERE user_id=?", (5 * 1024 * 1024, b))
    page = co.get("/dono")
    assert page.status_code == 200 and "b@example.com" in page.text and "5,0 MB" in page.text
    assert f"/dono/usuarios/{b}/desativar" in page.text
    assert f"/dono/usuarios/{o}/desativar" not in page.text
    assert "/dono/convites" in page.text


def test_owner_deactivate_and_reactivate(client, conn, outbox_mail):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    b = add_user(conn, "b@example.com")
    assert post(co, f"/dono/usuarios/{b}/desativar", page="/dono").status_code == 303
    assert conn.execute("SELECT active FROM users WHERE id=?", (b,)).fetchone()[0] == 0
    assert f"/dono/usuarios/{b}/reativar" in co.get("/dono").text
    assert post(co, f"/dono/usuarios/{b}/reativar", page="/dono").status_code == 303
    assert conn.execute("SELECT active FROM users WHERE id=?", (b,)).fetchone()[0] == 1
    assert post(co, f"/dono/usuarios/{o}/desativar", page="/dono").status_code == 404
    assert post(co, "/dono/usuarios/9999/reativar", page="/dono").status_code == 404


def test_owner_creates_invite_from_panel(client, conn, outbox_mail):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    resp = post(co, "/dono/convites", page="/dono")
    assert resp.status_code == 200 and "/convite/" in resp.text


def test_owner_deletes_user_data(client, conn, outbox_mail, fake_s3):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    b = add_user(conn, "b@example.com")
    add_meeting(conn, b, "m1", fake_s3=fake_s3)
    add_meeting(conn, b, "m2", fake_s3=fake_s3)
    add_meeting(conn, o, "own", fake_s3=fake_s3)
    resp = post(co, f"/dono/usuarios/{b}/apagar-dados", page="/dono")
    assert resp.status_code == 303
    assert all(not k.startswith(f"u/{b}/") for k in fake_s3.objects) and len(fake_s3.objects) == 3
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (b,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM users WHERE id=?", (b,)).fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (o,)).fetchone()[0] == 1
    assert post(co, f"/dono/usuarios/{o}/apagar-dados", page="/dono").status_code == 404


def test_owner_delete_user_data_refused_while_processing(client, conn, outbox_mail, fake_s3):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    b = add_user(conn, "b@example.com")
    add_meeting(conn, b, "m1", fake_s3=fake_s3)
    add_meeting(conn, b, "m2", status="processing", fake_s3=fake_s3)
    resp = post(co, f"/dono/usuarios/{b}/apagar-dados", page="/dono")
    assert resp.status_code == 409
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (b,)).fetchone()[0] == 2
    assert len(fake_s3.objects) == 6


def test_keys_page_restyled_and_nav(client, conn, outbox_mail):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    page = co.get("/chaves").text
    assert "/static/style.css" in page and 'href="/webhooks"' in page and 'href="/dono"' in page
    assert co.get("/static/style.css").status_code == 200
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    assert 'href="/dono"' not in ca.get("/chaves").text


# ---------- correções da revisão ----------

def test_delete_does_not_hold_db_lock_during_storage_calls(client, conn, outbox_mail, fake_s3):
    import threading
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    inside, release = threading.Event(), threading.Event()
    original = fake_s3.delete_object

    def slow_delete(*args, **kwargs):
        inside.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    fake_s3.delete_object = slow_delete
    csrf = page_csrf(ca, "/reunioes/m1")
    result = {}
    worker = threading.Thread(target=lambda: result.update(
        resp=ca.post("/reunioes/m1/apagar", data={"csrf": csrf}, follow_redirects=False)))
    worker.start()
    try:
        assert inside.wait(10)
        other = TestClient(client.app)
        login(other, outbox_mail, "a@example.com")  # escreve no banco (sessão) com o delete pausado
        assert other.post("/chaves", data={"label": "x", "csrf": page_csrf(other)}).status_code == 200
        assert worker.is_alive()
    finally:
        release.set()
        worker.join(10)
    assert result["resp"].status_code == 303
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0
    assert fake_s3.objects == {}


def test_delete_storage_failure_message_and_retry(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3, status="queued")
    original = fake_s3.delete_object
    calls = []

    def flaky(storage, key, **kw):
        calls.append(key)
        if len(calls) == 2:
            raise fake_s3.S3Error("HTTP 500: x", 500)
        return original(storage, key, **kw)
    fake_s3.delete_object = flaky
    resp = post(ca, "/reunioes/m1/apagar", page="/reunioes/m1")
    assert resp.status_code == 502 and "Nada foi removido" not in resp.text and "Tente de novo" in resp.text
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1  # job volta à fila
    fake_s3.delete_object = original
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 303
    assert fake_s3.objects == {}


def test_panel_escapes_user_content(client, conn, outbox_mail, settings):
    import dataclasses
    client.app.state.settings = dataclasses.replace(settings, ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS=True)
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m<1>", room="<script>alert(1)</script>")
    conn.execute("UPDATE meetings SET mac_path=? WHERE user_id=?", ("/x/<script>alert(2)</script>.mov", a))
    bad_header = post(ca, "/webhooks", hook_form(url="http://127.0.0.1:9/ok", headers="X-<script>alert(3)</script>: v"))
    assert bad_header.status_code == 400
    assert post(ca, "/webhooks", hook_form(url="http://127.0.0.1:9/<script>alert(4)</script>")).status_code == 200
    hid = conn.execute("SELECT id FROM webhooks").fetchone()[0]
    pages = [ca.get("/"), ca.get("/reunioes/m%3C1%3E"), ca.get("/webhooks"), ca.get(f"/webhooks/{hid}"), bad_header,
             post(ca, "/conta/idioma", {"language": "<script>alert(5)</script>"}, page="/conta")]
    for page in pages:
        assert "<script" not in page.text.lower()
    assert "&lt;script&gt;alert(1)" in pages[0].text
    assert "&lt;script&gt;alert(2)" in pages[1].text
    assert "&lt;script&gt;alert(4)" in pages[2].text and "&lt;script&gt;alert(4)" in pages[3].text


# ---------- janela de apagar (deleting=1) ----------

class PausedDelete:
    """Apaga uma reunião numa thread, pausada dentro de delete_object do S3 falso."""

    def __init__(self, client, c, fake_s3, mid="m1"):
        import threading
        self.threading = threading
        self.inside, self.release = threading.Event(), threading.Event()
        original = fake_s3.delete_object

        def slow(*args, **kwargs):
            self.inside.set()
            assert self.release.wait(10)
            return original(*args, **kwargs)
        fake_s3.delete_object = slow
        self.csrf = page_csrf(c, f"/reunioes/{mid}")
        self.result = {}
        self.thread = threading.Thread(target=lambda: self.result.update(
            resp=c.post(f"/reunioes/{mid}/apagar", data={"csrf": self.csrf}, follow_redirects=False)))

    def __enter__(self):
        self.thread.start()
        assert self.inside.wait(10)
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(10)


def api_key(conn, uid):
    key = "mk_testkey" + str(uid)
    conn.execute("INSERT INTO api_keys(user_id, key_hash, label, created_at) VALUES (?,?,?,0)",
                 (uid, crypto.hash_token(key), ""))
    return {"Authorization": f"Bearer {key}"}


def test_start_upload_refused_while_meeting_is_being_deleted(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="uploading", upload_status="open", fake_s3=fake_s3)
    headers = api_key(conn, a)
    before = dict(fake_s3.multiparts)
    with PausedDelete(client, ca, fake_s3):
        assert conn.execute("SELECT deleting FROM meetings").fetchone()[0] > 0
        api = TestClient(client.app)
        resp = api.post("/api/uploads", headers=headers, json={
            "filename": "video.mov", "size": 11, "mac_path": "", "meeting": {"id": "m1"}})
        assert resp.status_code == 409
        assert fake_s3.multiparts == before
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0


def test_complete_and_put_part_refused_while_meeting_is_being_deleted(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="uploading", upload_status="open", fake_s3=fake_s3)
    conn.execute("UPDATE uploads SET parts_json=?", ('{"1": "\\"etag-1-10\\""}',))
    uid = conn.execute("SELECT id FROM uploads").fetchone()[0]
    headers = api_key(conn, a)
    with PausedDelete(client, ca, fake_s3):
        api = TestClient(client.app)
        assert api.post(f"/api/uploads/{uid}/complete", headers=headers).status_code == 409
        assert api.put(f"/api/uploads/{uid}/parts/1", headers=headers, content=b"0123456789").status_code == 409
        assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0


def test_complete_recheck_inside_transaction(client, conn, outbox_mail, fake_s3, settings):
    """Apagar começa depois da checagem inicial do complete: a transação final não cria job."""
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="uploading", upload_status="open", fake_s3=fake_s3)
    conn.execute("DELETE FROM jobs")
    conn.execute("UPDATE uploads SET parts_json=?", ('{"1": "\\"etag-1-10\\""}',))
    uid = conn.execute("SELECT id FROM uploads").fetchone()[0]
    fake_s3.multiparts["up-open"] = {"key": f"u/{a}/m1/video.mov", "parts": {1: b"0123456789"}}
    original = fake_s3.complete_multipart

    def mark_deleting(*args, **kwargs):
        original(*args, **kwargs)
        other = db.connect(settings.DB_PATH)  # roda em outra thread: conexão própria
        other.execute("UPDATE meetings SET deleting=1")
        other.close()
    fake_s3.complete_multipart = mark_deleting
    resp = TestClient(client.app).post(f"/api/uploads/{uid}/complete", headers=api_key(conn, a))
    assert resp.status_code == 409
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "uploading"


def test_worker_claim_skips_meeting_being_deleted(conn):
    from meetcloud import worker
    uid = add_user(conn, "a@example.com")
    add_meeting(conn, uid, "m1", status="queued")
    conn.execute("UPDATE meetings SET deleting=1")
    assert worker.claim(conn, now=1_800_000_000) is None
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "queued"
    conn.execute("UPDATE meetings SET deleting=0")
    assert worker.claim(conn, now=1_800_000_000) is not None


def test_concurrent_delete_gets_refusal_not_500(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    with PausedDelete(client, ca, fake_s3) as paused:
        second = TestClient(client.app)
        login(second, outbox_mail, "a@example.com")
        resp = post(second, "/reunioes/m1/apagar", page="/")
        assert resp.status_code == 409 and "sendo apagada" in resp.text
    assert paused.result["resp"].status_code == 303
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0


def test_storage_failure_restores_job_and_clears_deleting(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3, status="queued")
    conn.execute("UPDATE jobs SET attempts=2, next_at=123, error='antes'")
    original = fake_s3.delete_object

    def boom(*args, **kwargs):
        raise fake_s3.S3Error("HTTP 500: x", 500)
    fake_s3.delete_object = boom
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 502
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert (job["attempts"], job["next_at"], job["error"], job["status"]) == (2, 123, "antes", "queued")
    assert conn.execute("SELECT deleting FROM meetings").fetchone()[0] == 0
    fake_s3.delete_object = original
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 303
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0


# ---------- flag com carimbo de tempo, rodada 3 ----------

NOW = 1_800_000_000


def test_stale_deleting_flag_is_taken_over(client, conn, outbox_mail, fake_s3, clock):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    conn.execute("UPDATE meetings SET deleting=?", (int(clock.now) - 900,))
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 303
    assert conn.execute("SELECT count(*) FROM meetings").fetchone()[0] == 0 and fake_s3.objects == {}


def test_fresh_deleting_flag_refuses(client, conn, outbox_mail, fake_s3, clock):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    conn.execute("UPDATE meetings SET deleting=?", (int(clock.now) - 899,))
    resp = post(ca, "/reunioes/m1/apagar", page="/reunioes/m1")
    assert resp.status_code == 409 and "sendo apagada" in resp.text
    assert len(fake_s3.objects) == 3


def test_unexpected_error_clears_flag_and_restores_job(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", fake_s3=fake_s3, status="queued")
    conn.execute("UPDATE jobs SET attempts=1, next_at=77, error='e'")

    def boom(*args, **kwargs):
        raise RuntimeError("inesperado")
    fake_s3.delete_object = boom
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 502
    assert conn.execute("SELECT deleting FROM meetings").fetchone()[0] == 0
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert (job["attempts"], job["next_at"], job["error"]) == (1, 77, "e")


def test_user_data_delete_prechecks_fresh_flag(client, conn, outbox_mail, fake_s3, clock):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    b = add_user(conn, "b@example.com")
    add_meeting(conn, b, "m1", fake_s3=fake_s3)
    add_meeting(conn, b, "m2", fake_s3=fake_s3)
    conn.execute("UPDATE meetings SET deleting=? WHERE id='m2'", (int(clock.now),))
    resp = post(co, f"/dono/usuarios/{b}/apagar-dados", page="/dono")
    assert resp.status_code == 409
    assert conn.execute("SELECT count(*) FROM meetings WHERE user_id=?", (b,)).fetchone()[0] == 2
    assert len(fake_s3.objects) == 6


def test_start_upload_flag_set_during_create_aborts_multipart(client, conn, outbox_mail, fake_s3, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="uploading", upload_status="open")
    headers = api_key(conn, a)
    original = fake_s3.create_multipart

    def create_then_flag(*args, **kwargs):
        upload_id = original(*args, **kwargs)
        other = db.connect(settings.DB_PATH)
        other.execute("UPDATE meetings SET deleting=?", (NOW,))
        other.close()
        return upload_id
    fake_s3.create_multipart = create_then_flag
    resp = TestClient(client.app).post("/api/uploads", headers=headers, json={
        "filename": "video.mov", "size": 11, "mac_path": "", "meeting": {"id": "m1"}})
    assert resp.status_code == 409
    assert fake_s3.multiparts == {}
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 1


def test_put_part_flag_set_during_upload_records_nothing(client, conn, outbox_mail, fake_s3, settings):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    add_meeting(conn, a, "m1", status="uploading", upload_status="open")
    fake_s3.multiparts["up-open"] = {"key": f"u/{a}/m1/video.mov", "parts": {}}
    uid = conn.execute("SELECT id FROM uploads").fetchone()[0]
    original = fake_s3.upload_part

    def upload_then_flag(*args, **kwargs):
        etag = original(*args, **kwargs)
        other = db.connect(settings.DB_PATH)
        other.execute("UPDATE meetings SET deleting=?", (NOW,))
        other.close()
        return etag
    fake_s3.upload_part = upload_then_flag
    resp = TestClient(client.app).put(f"/api/uploads/{uid}/parts/1", headers=api_key(conn, a), content=b"0123456789")
    assert resp.status_code == 409
    assert conn.execute("SELECT parts_json FROM uploads").fetchone()[0] == "{}"


# ---------- revisão final: entregas somem com a reunião ----------

def _emit_for(conn, uid, mid, status="pending"):
    from meetcloud import hooks
    before = conn.execute("SELECT coalesce(max(id), 0) FROM deliveries").fetchone()[0]
    hooks.emit(conn, uid, "upload.finished", {"meeting": {"id": mid, "room": "sala", "url": "https://meet.google.com/x"},
                                              "files": {"video": {"path": "/Users/me/segredo.mov"}}}, now=1)
    conn.execute("UPDATE deliveries SET status=? WHERE id>?", (status, before))


def test_emit_records_meeting_id(conn):
    uid = add_user(conn, "a@example.com")
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (uid,))
    _emit_for(conn, uid, "m1")
    from meetcloud import hooks
    hooks.emit(conn, uid, "meeting.started", {"foo": 1}, now=1)
    hooks.emit(conn, uid, "meeting.started", {"meeting": "não é objeto"}, now=1)
    hooks.emit(conn, uid, "meeting.started", {"meeting": {"id": 3}}, now=1)
    rows = [tuple(r) for r in conn.execute("SELECT meeting_id, created_at FROM deliveries ORDER BY id")]
    assert rows == [("m1", 1), (None, 1), (None, 1), (None, 1)]


def test_delete_meeting_removes_its_deliveries(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    b = add_user(conn, "b@example.com")
    for uid in (a, b):
        conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (uid,))
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    add_meeting(conn, a, "m2", fake_s3=fake_s3)
    for status in ("pending", "done", "failed"):
        _emit_for(conn, a, "m1", status)
    _emit_for(conn, a, "m2")
    _emit_for(conn, b, "m1")
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 303
    left = [tuple(r) for r in conn.execute("SELECT user_id, meeting_id FROM deliveries ORDER BY id")]
    assert left == [(a, "m2"), (b, "m1")]


def test_delete_meeting_failure_keeps_deliveries(client, conn, outbox_mail, fake_s3):
    a, ca = as_user(client, conn, outbox_mail, "a@example.com")
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (a,))
    add_meeting(conn, a, "m1", fake_s3=fake_s3)
    _emit_for(conn, a, "m1")

    def boom(*args, **kwargs):
        raise fake_s3.S3Error("HTTP 500")
    fake_s3.delete_object = boom
    assert post(ca, "/reunioes/m1/apagar", page="/reunioes/m1").status_code == 502
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1


def test_owner_delete_user_data_removes_all_their_deliveries(client, conn, outbox_mail, fake_s3):
    o, co = as_user(client, conn, outbox_mail, "dono@example.com", owner=True)
    b = add_user(conn, "b@example.com")
    for uid in (o, b):
        conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (uid,))
    add_meeting(conn, b, "m1", fake_s3=fake_s3)
    _emit_for(conn, b, "m1", "done")
    _emit_for(conn, b, "sem-reuniao")
    from meetcloud import hooks
    hooks.emit(conn, b, "meeting.started", {}, now=1)
    _emit_for(conn, o, "own")
    assert post(co, f"/dono/usuarios/{b}/apagar-dados", page="/dono").status_code == 303
    assert conn.execute("SELECT count(*) FROM deliveries WHERE user_id=?", (b,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM deliveries WHERE user_id=?", (o,)).fetchone()[0] == 1
