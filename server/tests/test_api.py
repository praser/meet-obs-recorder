import json
import threading

import pytest
from fastapi.testclient import TestClient

from meetcloud import api, crypto, db
from meetcloud.app import create_app

NOW = 1_800_000_000.0
PART = 8  # tamanho de parte pequeno nos testes (api.PART_SIZE é trocado)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def small_parts(monkeypatch):
    monkeypatch.setattr(api, "PART_SIZE", PART)


@pytest.fixture
def clock():
    return Clock()


def make_app(settings, s3, clock):
    return create_app(settings, conn_factory=lambda: db.connect(settings.DB_PATH), s3=s3,
                      mailer=None, clock=clock)


@pytest.fixture
def client(settings, conn, fake_s3, clock):
    return TestClient(make_app(settings, fake_s3, clock))


def add_user(conn, email, key):
    uid = conn.execute("INSERT INTO users(email, created_at) VALUES (?,0)", (email,)).lastrowid
    conn.execute("INSERT INTO api_keys(user_id, key_hash, created_at) VALUES (?,?,0)",
                 (uid, crypto.hash_token(key), ))
    return uid


@pytest.fixture
def alice(conn):
    return add_user(conn, "a@x.com", "key-a")


@pytest.fixture
def bob(conn):
    return add_user(conn, "b@x.com", "key-b")


def auth(key="key-a"):
    return {"Authorization": f"Bearer {key}"}


def body(**over):
    data = {"filename": "2026-12-17 14-03 Meet abc (1).mov", "size": 20, "mac_path": "/Users/me/Movies/x.mov",
            "meeting": {"id": "abc_2026", "room": "abc-defg-hij", "url": "https://meet.google.com/abc-defg-hij"}}
    data.update(over)
    return data


def start(client, key="key-a", **over):
    r = client.post("/api/uploads", json=body(**over), headers=auth(key))
    assert r.status_code == 200, r.text
    return r.json()


def put(client, uid, n, data, key="key-a"):
    return client.put(f"/api/uploads/{uid}/parts/{n}", content=data, headers=auth(key))


def test_no_key_401(client):
    assert client.post("/api/uploads", json=body()).status_code == 401
    assert client.put("/api/uploads/1/parts/1", content=b"x").status_code == 401
    assert client.get("/api/uploads/1").status_code == 401
    assert client.post("/api/uploads/1/complete").status_code == 401
    assert client.post("/api/events", json={"event": "meeting.started"}).status_code == 401
    assert client.post("/api/uploads", json=body(), headers=auth("wrong")).status_code == 401


def test_upload_full_flow_creates_job(client, conn, alice, fake_s3):
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (alice,))
    r = start(client)
    assert r["part_size"] == PART and r["parts"] == []
    uid = r["upload_id"]
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "uploading"
    payload = bytes(range(20))
    assert put(client, uid, 1, payload[:8]).json() == {"n": 1, "etag": '"etag-1-8"'}
    put(client, uid, 3, payload[16:])
    put(client, uid, 2, payload[8:16])
    st = client.get(f"/api/uploads/{uid}", headers=auth()).json()
    assert st == {"status": "open", "parts": [1, 2, 3], "meeting_status": "uploading"}
    done = client.post(f"/api/uploads/{uid}/complete", headers=auth())
    assert done.status_code == 200
    key = f"u/{alice}/abc_2026/2026-12-17 14-03 Meet abc (1).mov"
    assert fake_s3.objects[key] == payload
    assert conn.execute("SELECT status FROM uploads").fetchone()[0] == "complete"
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "queued"
    job = conn.execute("SELECT user_id, meeting_id, status FROM jobs").fetchall()
    assert [tuple(j) for j in job] == [(alice, "abc_2026", "queued")]
    events = [(d["event"], json.loads(d["body"])) for d in conn.execute("SELECT * FROM deliveries ORDER BY id")]
    assert [e for e, _ in events] == ["upload.started", "upload.finished"]
    started = events[0][1]
    assert started["upload"] == {"file": "video"}
    assert started["meeting"] == {"id": "abc_2026", "room": "abc-defg-hij", "url": "https://meet.google.com/abc-defg-hij"}
    assert started["files"]["video"] == {"path": "/Users/me/Movies/x.mov", "url": None}
    assert started["files"]["audio"]["path"] is None
    # completar de novo não cria outro trabalho
    assert client.post(f"/api/uploads/{uid}/complete", headers=auth()).status_code == 200
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_upload_start_idempotent(client, conn, alice):
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (alice,))
    first = start(client)
    put(client, first["upload_id"], 2, b"12345678")
    second = start(client)
    assert second["upload_id"] == first["upload_id"] and second["parts"] == [2]
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
    other_size = start(client, size=30)
    assert other_size["upload_id"] != first["upload_id"]


def test_part_too_large_rejected_413(client, alice, fake_s3):
    uid = start(client)["upload_id"]
    r = put(client, uid, 1, b"123456789")
    assert r.status_code == 413
    assert fake_s3.multiparts[next(iter(fake_s3.multiparts))]["parts"] == {}


def test_wrong_part_size_rejected_400(client, alice):
    uid = start(client)["upload_id"]
    assert put(client, uid, 1, b"1234").status_code == 400      # parte cheia curta demais
    assert put(client, uid, 3, b"12345").status_code == 400     # última precisa ter 4 bytes
    assert put(client, uid, 4, b"1234").status_code == 400      # número fora do intervalo
    assert put(client, uid, 0, b"12345678").status_code == 400
    assert put(client, uid, 3, b"1234").status_code == 200


def test_part_requires_content_length(client, alice):
    uid = start(client)["upload_id"]
    r = client.put(f"/api/uploads/{uid}/parts/1", headers={**auth(), "Transfer-Encoding": "chunked"},
                   content=iter([b"1234", b"5678"]))
    assert r.status_code == 411


def test_repeat_part_overwrites(client, alice, fake_s3):
    uid = start(client)["upload_id"]
    put(client, uid, 1, b"aaaaaaaa")
    r = put(client, uid, 1, b"bbbbbbbb")
    assert r.status_code == 200
    put(client, uid, 2, b"cccccccc")
    put(client, uid, 3, b"dddd")
    client.post(f"/api/uploads/{uid}/complete", headers=auth())
    assert next(iter(fake_s3.objects.values())) == b"bbbbbbbbccccccccdddd"


def test_complete_with_missing_parts_409(client, conn, alice):
    uid = start(client)["upload_id"]
    put(client, uid, 1, b"aaaaaaaa")
    r = client.post(f"/api/uploads/{uid}/complete", headers=auth())
    assert r.status_code == 409
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM uploads").fetchone()[0] == "open"


def test_upload_other_user_404(client, conn, alice, bob, fake_s3):
    uid = start(client)["upload_id"]
    put(client, uid, 1, b"aaaaaaaa")
    assert client.get(f"/api/uploads/{uid}", headers=auth("key-b")).status_code == 404
    assert put(client, uid, 2, b"bbbbbbbb", key="key-b").status_code == 404
    assert client.post(f"/api/uploads/{uid}/complete", headers=auth("key-b")).status_code == 404
    assert client.get("/api/uploads/9999", headers=auth()).status_code == 404
    # o mesmo meeting.id em outro usuário é outra reunião
    other = start(client, key="key-b")
    assert other["upload_id"] != uid and other["parts"] == []
    keys = {m["key"] for m in fake_s3.multiparts.values()}
    assert keys == {f"u/{alice}/abc_2026/2026-12-17 14-03 Meet abc (1).mov",
                    f"u/{bob}/abc_2026/2026-12-17 14-03 Meet abc (1).mov"}


@pytest.mark.parametrize("filename", ["a/b.mov", "../x.mov", "a\\b.mov", "..", "a\x00b.mov", "", "  ", 3, None])
def test_bad_filename_400(client, alice, filename):
    r = client.post("/api/uploads", json=body(filename=filename), headers=auth())
    assert r.status_code == 400


@pytest.mark.parametrize("over", [
    {"size": 0}, {"size": -1}, {"size": "10"}, {"size": True}, {"size": 1.5},
    {"meeting": {"id": ""}}, {"meeting": {"id": "a/b"}}, {"meeting": {"id": "x" * 201}},
    {"meeting": {"id": 5}}, {"meeting": "abc"}, {"mac_path": 5},
])
def test_bad_fields_400(client, alice, over):
    assert client.post("/api/uploads", json=body(**over), headers=auth()).status_code == 400


def test_not_json_400(client, alice):
    r = client.post("/api/uploads", content=b"nope", headers=auth())
    assert r.status_code == 400


def test_accents_and_parens_kept(client, conn, alice, fake_s3):
    start(client, filename="Reunião (final).mov")
    assert next(iter(fake_s3.multiparts.values()))["key"].endswith("/Reunião (final).mov")
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "uploading"


def test_events_allowlist_and_timestamp_passthrough(client, conn, alice, bob):
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (alice,))
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/y')", (bob,))
    ts = "2026-12-17T14:03:22-03:00"
    data = {"meeting": {"id": "m", "room": "r", "url": "u"}, "files": {}}
    r = client.post("/api/events", json={"event": "recording.finished", "timestamp": ts, "data": data},
                    headers=auth())
    assert r.status_code == 200
    rows = conn.execute("SELECT user_id, event, body FROM deliveries").fetchall()
    assert len(rows) == 1 and rows[0]["user_id"] == alice and rows[0]["event"] == "recording.finished"
    sent = json.loads(rows[0]["body"])
    assert sent["timestamp"] == ts and sent["meeting"]["id"] == "m"
    for ok in ("meeting.started", "meeting.finished", "recording.started", "recording.failed"):
        assert client.post("/api/events", json={"event": ok, "timestamp": ts, "data": data},
                           headers=auth()).status_code == 200
    for bad in ("processing.finished", "upload.started", "transcription.finished", "*", "", 5):
        assert client.post("/api/events", json={"event": bad, "timestamp": ts, "data": data},
                           headers=auth()).status_code == 400
    assert client.post("/api/events", json={"event": "meeting.started", "timestamp": 5, "data": data},
                       headers=auth()).status_code == 400
    assert client.post("/api/events", json={"event": "meeting.started", "data": []},
                       headers=auth()).status_code == 400
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 5


def test_stale_upload_aborted_after_7_days(client, conn, alice, fake_s3):
    old = start(client)["upload_id"]
    put(client, old, 1, b"aaaaaaaa")
    day = 86400
    conn.execute("UPDATE uploads SET updated_at=?", (NOW - 7 * day - 1,))
    fresh = start(client, filename="new.mov")["upload_id"]
    api.cleanup_stale_uploads(conn, fake_s3, now=NOW)
    assert conn.execute("SELECT status FROM uploads WHERE id=?", (old,)).fetchone()[0] == "aborted"
    assert conn.execute("SELECT status FROM uploads WHERE id=?", (fresh,)).fetchone()[0] == "open"
    assert len(fake_s3.multiparts) == 1
    assert put(client, old, 2, b"bbbbbbbb").status_code == 409
    # idempotente
    api.cleanup_stale_uploads(conn, fake_s3, now=NOW)


def test_stale_cleanup_survives_s3_error(conn, alice, fake_s3):
    conn.execute("INSERT INTO meetings(id, user_id, created_at) VALUES ('m', ?, 0)", (alice,))
    conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, updated_at) "
                 "VALUES (?, 'm', 'k', 'gone', 5, 8, 0)", (alice,))

    def boom(*a, **k):
        raise fake_s3.S3Error("HTTP 500")
    fake_s3.abort_multipart = boom
    api.cleanup_stale_uploads(conn, fake_s3, now=NOW)
    assert conn.execute("SELECT status FROM uploads").fetchone()[0] == "open"  # tenta de novo depois


class GateS3:
    """upload_part bloqueia até o teste liberar."""

    def __init__(self, inner):
        self._inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def upload_part(self, storage, key, upload_id, part_number, body, size, **kw):
        self.entered.set()
        assert self.release.wait(10), "teste não liberou"
        return self._inner.upload_part(storage, key, upload_id, part_number, body, size, **kw)


def test_slow_part_upload_does_not_block_other_requests(settings, conn, alice, fake_s3, clock):
    gate = GateS3(fake_s3)
    with TestClient(make_app(settings, gate, clock)) as c:
        uid = start(c)["upload_id"]
        result = {}
        t = threading.Thread(target=lambda: result.update(r=put(c, uid, 1, b"12345678")))
        t.start()
        try:
            assert gate.entered.wait(10)
            ping = []
            p = threading.Thread(target=lambda: ping.append(c.get("/api/ping", headers=auth())))
            p.start()
            p.join(5)
            assert not p.is_alive(), "o laço de eventos ficou preso pelo envio da parte"
            assert ping[0].status_code == 200
        finally:
            gate.release.set()
            t.join(10)
        assert result["r"].status_code == 200


def test_s3_error_on_part_is_502_and_not_recorded(client, conn, alice, fake_s3):
    uid = start(client)["upload_id"]

    def boom(*a, **k):
        raise fake_s3.S3Error("HTTP 500")
    fake_s3.upload_part = boom
    assert put(client, uid, 1, b"12345678").status_code == 502
    assert client.get(f"/api/uploads/{uid}", headers=auth()).json()["parts"] == []
