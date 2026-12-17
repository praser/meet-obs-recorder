import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from meetcloud import crypto, db, links
from meetcloud.app import create_app

NOW = 1_800_000_000
DAY = 86400
NAME = "2026-12-17 Reunião (2).mov"
DATA = b"0123456789abcdef"


class Clock:
    def __init__(self):
        self.now = float(NOW)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def client(settings, conn, fake_s3, clock):
    return TestClient(create_app(settings, conn_factory=lambda: db.connect(settings.DB_PATH),
                                 s3=fake_s3, mailer=None, clock=clock))


def add_user(conn, email):
    return conn.execute("INSERT INTO users(email, created_at) VALUES (?,0)", (email,)).lastrowid


def add_meeting(conn, fake_s3, uid, mid="m1", status="done", name=NAME, with_extras=True):
    conn.execute("INSERT INTO meetings(id, user_id, status, created_at) VALUES (?,?,?,0)", (mid, uid, status))
    key = f"u/{uid}/{mid}/{name}"
    conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, status, updated_at) "
                 "VALUES (?,?,?,?,?,?,'complete',0)", (uid, mid, key, "x", len(DATA), 8))
    fake_s3.objects[key] = DATA
    if with_extras:
        stem = name.rsplit(".", 1)[0]
        fake_s3.objects[f"u/{uid}/{mid}/{stem}.m4a"] = b"audio-bytes"
        fake_s3.objects[f"u/{uid}/{mid}/{stem}.txt"] = "olá transcrição".encode()
    return key


def login(client, conn, uid, token="sess-token"):
    conn.execute("INSERT INTO sessions(user_id, token_hash, csrf, expires_at) VALUES (?,?,?,?)",
                 (uid, crypto.hash_token(token), "c", NOW + DAY))
    client.cookies.set("session", token)


@pytest.fixture
def lk(settings):
    return links.Links(settings)


def test_link_roundtrip(lk, settings):
    url = lk.make(7, "u/7/m/a.mov", now=NOW)
    assert url.startswith(settings.BASE_URL + "/d/")
    token = url.rsplit("/", 1)[1]
    assert lk.verify(token, now=NOW + 6 * DAY) == (7, "u/7/m/a.mov")


def test_link_tampered_404(client, conn, fake_s3, lk):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    token = lk.make(uid, key, now=NOW).rsplit("/", 1)[1]
    with pytest.raises(links.InvalidLink):
        lk.verify(token[:-2] + ("AA" if not token.endswith("AA") else "BB"), now=NOW)
    for bad in (token[:-3] + "xyz", "lixo", token.split(".")[0], ""):
        assert client.get(f"/d/{bad}").status_code == 404
    other = links.Links(type(lk.settings)(**{**lk.settings.__dict__, "LINK_KEY": "outra"}))
    assert client.get("/d/" + other.make(uid, key, now=NOW).rsplit("/", 1)[1]).status_code == 404


def test_link_expired_404(client, conn, fake_s3, lk, clock):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    clock.now = NOW + 7 * DAY - 1
    assert client.get(path).status_code == 200
    clock.now = NOW + 7 * DAY + 1
    assert client.get(path).status_code == 404


def test_link_of_deleted_meeting_404(client, conn, fake_s3, lk):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    assert client.get(path).status_code == 200
    conn.execute("DELETE FROM meetings WHERE id='m1'")
    assert client.get(path).status_code == 404


def test_link_of_deactivated_user_404(client, conn, fake_s3, lk):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    conn.execute("UPDATE users SET active=0 WHERE id=?", (uid,))
    assert client.get(path).status_code == 404


def test_link_of_missing_object_404(client, conn, fake_s3, lk):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    del fake_s3.objects[key]
    assert client.get(path).status_code == 404


def test_link_for_foreign_key_404(client, conn, fake_s3, lk):
    a, b = add_user(conn, "a@x.com"), add_user(conn, "b@x.com")
    add_meeting(conn, fake_s3, a)
    key_b = add_meeting(conn, fake_s3, b, mid="m2")
    # token assinado para o usuário a, mas com o objeto de b
    path = lk.make(a, key_b, now=NOW).replace("http://testserver", "")
    assert client.get(path).status_code == 404


def test_range_passthrough_206(client, conn, fake_s3, lk):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    full = client.get(path)
    assert full.status_code == 200 and full.content == DATA
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["content-length"] == str(len(DATA))
    part = client.get(path, headers={"Range": "bytes=2-5"})
    assert part.status_code == 206
    assert part.content == DATA[2:6]
    assert part.headers["content-range"] == f"bytes 2-5/{len(DATA)}"
    assert part.headers["content-length"] == "4"
    bad = client.get(path, headers={"Range": "bytes=999-"})
    assert bad.status_code == 416
    assert bad.headers["content-range"] == f"bytes */{len(DATA)}"


def test_s3_failure_is_502_without_details(client, conn, fake_s3, lk, monkeypatch):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")

    def boom(*a, **k):
        raise fake_s3.S3Error("HTTP 500: segredo-interno", 500)
    monkeypatch.setattr(fake_s3, "get_object", boom)
    r = client.get(path)
    assert r.status_code == 502
    assert "segredo" not in r.text


def test_disposition_utf8_name(client, conn, fake_s3, lk):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    r = client.get(lk.make(uid, key, now=NOW).replace("http://testserver", ""))
    disp = r.headers["content-disposition"]
    assert disp.startswith("attachment;")
    assert f"filename*=UTF-8''{quote(NAME, safe='')}" in disp
    assert "Reuni%C3%A3o%20%282%29.mov" in disp
    assert 'filename="2026-12-17 Reuni_o (2).mov"' in disp
    disp.encode("ascii")


def test_panel_download_kinds(client, conn, fake_s3):
    uid = add_user(conn, "a@x.com")
    add_meeting(conn, fake_s3, uid)
    login(client, conn, uid)
    v = client.get("/reunioes/m1/arquivo/video")
    assert (v.status_code, v.content) == (200, DATA)
    assert v.headers["content-type"] == "application/octet-stream"
    a = client.get("/reunioes/m1/arquivo/audio")
    assert a.content == b"audio-bytes" and a.headers["content-type"] == "audio/mp4"
    assert "Reuni%C3%A3o%20%282%29.m4a" in a.headers["content-disposition"]
    t = client.get("/reunioes/m1/arquivo/transcript")
    assert t.headers["content-type"] == "text/plain; charset=utf-8"
    assert "Reuni%C3%A3o%20%282%29.txt" in t.headers["content-disposition"]
    assert client.get("/reunioes/m1/arquivo/outro").status_code == 404
    assert client.get("/reunioes/m1/arquivo/video", headers={"Range": "bytes=0-3"}).status_code == 206


def test_panel_video_content_type_from_s3(client, conn, fake_s3):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    fake_s3.content_types[key] = "video/quicktime"
    login(client, conn, uid)
    assert client.get("/reunioes/m1/arquivo/video").headers["content-type"] == "video/quicktime"


def test_panel_audio_transcript_only_when_done(client, conn, fake_s3):
    uid = add_user(conn, "a@x.com")
    add_meeting(conn, fake_s3, uid, status="processing")
    login(client, conn, uid)
    assert client.get("/reunioes/m1/arquivo/video").status_code == 200
    assert client.get("/reunioes/m1/arquivo/audio").status_code == 404
    assert client.get("/reunioes/m1/arquivo/transcript").status_code == 404


def test_panel_requires_login(client, conn, fake_s3):
    uid = add_user(conn, "a@x.com")
    add_meeting(conn, fake_s3, uid)
    r = client.get("/reunioes/m1/arquivo/video", follow_redirects=False)
    assert r.status_code == 303


def test_panel_download_other_user_404(client, conn, fake_s3):
    a, b = add_user(conn, "a@x.com"), add_user(conn, "b@x.com")
    add_meeting(conn, fake_s3, a)
    login(client, conn, b)
    for kind in ("video", "audio", "transcript"):
        assert client.get(f"/reunioes/m1/arquivo/{kind}").status_code == 404


def test_object_key_single_source(conn, fake_s3):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid, name="gravação.final.mov")
    assert links.object_key(conn, uid, "m1", "video") == key
    assert links.object_key(conn, uid, "m1", "audio") == f"u/{uid}/m1/gravação.final.m4a"
    assert links.object_key(conn, uid, "m1", "transcript") == f"u/{uid}/m1/gravação.final.txt"
    assert links.object_key(conn, uid, "nope", "video") is None
    assert links.object_key(conn, uid + 1, "m1", "video") is None
    conn.execute("UPDATE meetings SET status='failed'")
    assert links.object_key(conn, uid, "m1", "audio") is None
    assert links.object_key(conn, uid, "m1", "video") == key


def test_unreachable_storage_is_502_without_leaks(client, conn, fake_s3, lk, monkeypatch, caplog):
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    import http.client
    for exc in (ConnectionRefusedError("s3.test:9000 recusou"), http.client.RemoteDisconnected("s3.test")):
        def boom(*a, **k):
            raise exc
        monkeypatch.setattr(fake_s3, "get_object", boom)
        caplog.clear()
        r = client.get(path)
        assert r.status_code == 502
        assert "s3.test" not in r.text and "s3.test" not in caplog.text and key not in caplog.text


@pytest.mark.parametrize("fail_on", ["http.response.start", "http.response.body"])
def test_s3_response_closed_when_send_fails(settings, conn, fake_s3, lk, clock, monkeypatch, fail_on):
    import asyncio
    uid = add_user(conn, "a@x.com")
    key = add_meeting(conn, fake_s3, uid)
    path = lk.make(uid, key, now=NOW).replace("http://testserver", "")
    closed = []
    real_get = fake_s3.get_object

    def tracking(*a, **k):
        resp = real_get(*a, **k)
        original = resp.close
        resp.close = lambda: (closed.append(1), original())[1]
        return resp
    monkeypatch.setattr(fake_s3, "get_object", tracking)
    app = create_app(settings, conn_factory=lambda: db.connect(settings.DB_PATH), s3=fake_s3,
                     mailer=None, clock=clock)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "path": path, "raw_path": path.encode(), "query_string": b"", "headers": [],
             "server": ("testserver", 80), "client": ("1.2.3.4", 1), "scheme": "http"}

    async def receive():
        await asyncio.sleep(3600)

    async def send(message):
        if message["type"] == fail_on:
            raise OSError("cliente foi embora")

    async def drive():
        with pytest.raises(OSError):
            await app(scope, receive, send)
        return list(closed)  # antes de o laço encerrar (sem ajuda de GC de gerador)

    assert asyncio.run(drive())
