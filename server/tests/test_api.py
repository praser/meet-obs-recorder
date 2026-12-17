import asyncio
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
    {"meeting": {"id": "."}}, {"meeting": {"id": ".."}}, {"meeting": {"id": "a\\b"}},
    {"meeting": {"id": " abc"}}, {"meeting": {"id": "abc "}}, {"meeting": {"id": "a\x00b"}},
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
    api.cleanup_stale_uploads(conn, fake_s3, now=NOW, storage={})
    assert conn.execute("SELECT status FROM uploads WHERE id=?", (old,)).fetchone()[0] == "aborted"
    assert conn.execute("SELECT status FROM uploads WHERE id=?", (fresh,)).fetchone()[0] == "open"
    assert len(fake_s3.multiparts) == 1
    assert put(client, old, 2, b"bbbbbbbb").status_code == 409
    # idempotente
    api.cleanup_stale_uploads(conn, fake_s3, now=NOW, storage={})


def test_stale_cleanup_survives_s3_error(conn, alice, fake_s3):
    conn.execute("INSERT INTO meetings(id, user_id, created_at) VALUES ('m', ?, 0)", (alice,))
    conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, updated_at) "
                 "VALUES (?, 'm', 'k', 'gone', 5, 8, 0)", (alice,))

    def boom(*a, **k):
        raise fake_s3.S3Error("HTTP 500")
    fake_s3.abort_multipart = boom
    api.cleanup_stale_uploads(conn, fake_s3, now=NOW, storage={})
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


def test_cleanup_requires_storage(conn, fake_s3):
    with pytest.raises(TypeError):
        api.cleanup_stale_uploads(conn, fake_s3, now=NOW)


def test_restart_after_complete_returns_it_without_side_effects(client, conn, alice, fake_s3):
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (?, 'https://h.example/x')", (alice,))
    first = start(client)
    uid = first["upload_id"]
    for n, chunk in ((1, b"aaaaaaaa"), (2, b"bbbbbbbb"), (3, b"cccc")):
        put(client, uid, n, chunk)
    client.post(f"/api/uploads/{uid}/complete", headers=auth())
    conn.execute("UPDATE meetings SET status='processing'")
    before = fake_s3.objects.copy()
    again = start(client)
    assert again == {"upload_id": uid, "part_size": PART, "status": "complete", "parts": [1, 2, 3]}
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "processing"
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 2
    assert fake_s3.objects == before and not fake_s3.multiparts


# ---- ASGI cru: controla o corpo bloco a bloco ----

async def asgi_put(app, path, chunks, *, length, key="key-a", stall=False, gap=0):
    headers = [(b"authorization", f"Bearer {key}".encode()), (b"content-length", str(length).encode())]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT", "path": path,
             "raw_path": path.encode(), "query_string": b"", "headers": headers, "client": ("1.1.1.1", 1),
             "server": ("testserver", 80), "scheme": "http", "root_path": ""}
    messages = [{"type": "http.request", "body": c, "more_body": True} for c in chunks]
    if not stall:
        messages.append({"type": "http.request", "body": b"", "more_body": False})
    never = asyncio.Event()

    async def receive():
        if messages:
            if gap:
                await asyncio.sleep(gap)
            return messages.pop(0)
        await never.wait()
        return {"type": "http.disconnect"}

    out = {}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]

    await app(scope, receive, send)
    return out["status"]


class TrackS3:
    def __init__(self, inner):
        self._inner = inner
        self.finished = threading.Event()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def upload_part(self, *args, **kw):
        try:
            return self._inner.upload_part(*args, **kw)
        finally:
            self.finished.set()


def test_body_longer_than_content_length_400_and_thread_released(settings, conn, alice, fake_s3, clock):
    s3 = TrackS3(fake_s3)
    app = make_app(settings, s3, clock)
    uid = start(TestClient(app))["upload_id"]
    status = asyncio.run(asyncio.wait_for(
        asgi_put(app, f"/api/uploads/{uid}/parts/1", [b"1234", b"5678", b"9999"], length=8), 10))
    assert status == 400
    assert s3.finished.wait(5), "a thread do s3 ficou presa"
    assert conn.execute("SELECT parts_json FROM uploads").fetchone()[0] == "{}"


def test_stalled_body_times_out_408_and_thread_released(settings, conn, alice, fake_s3, clock, monkeypatch):
    monkeypatch.setattr(api, "PART_IDLE_TIMEOUT", 0.3)
    s3 = TrackS3(fake_s3)
    app = make_app(settings, s3, clock)
    uid = start(TestClient(app))["upload_id"]
    status = asyncio.run(asyncio.wait_for(
        asgi_put(app, f"/api/uploads/{uid}/parts/1", [b"1234"], length=8, stall=True), 10))
    assert status == 408
    assert s3.finished.wait(5), "a thread do s3 ficou presa"
    assert conn.execute("SELECT parts_json FROM uploads").fetchone()[0] == "{}"


def test_more_concurrent_parts_than_threads_does_not_wedge(settings, conn, alice, fake_s3, clock):
    import anyio.to_thread

    app = make_app(settings, fake_s3, clock)
    uid = start(TestClient(app))["upload_id"]
    jobs = 12

    async def main():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        # blocos de 1 byte: a fila (4) enche e o alimentador tem de esperar sem usar thread
        one_byte = [bytes([i]) for i in range(8)]
        return await asyncio.gather(*[
            asgi_put(app, f"/api/uploads/{uid}/parts/1", one_byte, length=8) for _ in range(jobs)])

    statuses = asyncio.run(asyncio.wait_for(main(), 20))
    assert statuses == [200] * jobs


def test_slow_trickle_under_idle_timeout_succeeds(settings, conn, alice, fake_s3, clock, monkeypatch):
    monkeypatch.setattr(api, "PART_IDLE_TIMEOUT", 0.3)
    app = make_app(settings, fake_s3, clock)
    uid = start(TestClient(app))["upload_id"]
    # 8 blocos com 0,12 s entre eles: ~1 s no total, bem acima do tempo ocioso, mas nenhuma pausa o atinge
    status = asyncio.run(asyncio.wait_for(asgi_put(
        app, f"/api/uploads/{uid}/parts/1", [bytes([i]) for i in range(8)], length=8, gap=0.12), 20))
    assert status == 200
    assert json.loads(conn.execute("SELECT parts_json FROM uploads").fetchone()[0]).keys() == {"1"}


# ---- revisão final: um envio novo não pode disputar a mesma reunião ----

def complete(client, uid, chunks=(b"aaaaaaaa", b"bbbbbbbb", b"cccc")):
    for n, chunk in enumerate(chunks, 1):
        assert put(client, uid, n, chunk).status_code == 200
    assert client.post(f"/api/uploads/{uid}/complete", headers=auth()).status_code == 200


@pytest.mark.parametrize("over", [{"filename": "outro.mov"}, {"size": 30}])
@pytest.mark.parametrize("meeting_status", ["queued", "processing", "done", "failed"])
def test_new_upload_conflicting_with_complete_one_is_409(client, conn, alice, fake_s3, over, meeting_status):
    uid = start(client)["upload_id"]
    complete(client, uid)
    conn.execute("UPDATE meetings SET status=?", (meeting_status,))
    conn.execute("UPDATE jobs SET status='done'")
    r = client.post("/api/uploads", json=body(**over), headers=auth())
    assert r.status_code == 409
    assert "reunião" in r.json()["error"] and "outro arquivo" in r.json()["error"]
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == meeting_status
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 1
    assert not fake_s3.multiparts


@pytest.mark.parametrize("job_status", ["queued", "processing"])
def test_new_upload_while_job_pending_is_409(client, conn, alice, fake_s3, job_status):
    conn.execute("INSERT INTO meetings(id, user_id, status, created_at) VALUES ('abc_2026', ?, ?, 0)",
                 (alice, job_status))
    conn.execute("INSERT INTO jobs(user_id, meeting_id, status, updated_at) VALUES (?, 'abc_2026', ?, 0)",
                 (alice, job_status))
    r = client.post("/api/uploads", json=body(), headers=auth())
    assert r.status_code == 409
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == job_status
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 0
    assert not fake_s3.multiparts


def test_idempotent_paths_unchanged_by_conflict_rule(client, conn, alice, fake_s3):
    first = start(client)
    put(client, first["upload_id"], 1, b"aaaaaaaa")
    resumed = start(client)                                    # aberto, mesma chave e tamanho: retoma
    assert resumed == {**first, "parts": [1]}
    for n, chunk in ((2, b"bbbbbbbb"), (3, b"cccc")):
        put(client, first["upload_id"], n, chunk)
    assert client.post(f"/api/uploads/{first['upload_id']}/complete", headers=auth()).status_code == 200
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "queued"
    again = start(client)                                      # completo, job na fila: ainda 'complete'
    assert again["status"] == "complete" and again["upload_id"] == first["upload_id"]
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "queued"


def test_upsert_never_moves_finished_meeting_back_to_uploading(client, conn, alice):
    conn.execute("INSERT INTO meetings(id, user_id, status, created_at) VALUES ('abc_2026', ?, 'done', 0)", (alice,))
    start(client)
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "done"
    conn.execute("UPDATE meetings SET status='failed'")
    start(client, filename="novo.mov")
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "uploading"


def test_conflict_is_rechecked_inside_transaction(client, conn, alice, fake_s3, settings):
    uid = start(client)["upload_id"]
    complete(client, uid)
    conn.execute("UPDATE jobs SET status='done'")
    conn.execute("UPDATE uploads SET status='aborted'")  # parece livre na primeira checagem
    real = fake_s3.create_multipart

    def racing_create(*args, **kwargs):
        other = db.connect(settings.DB_PATH)
        other.execute("UPDATE uploads SET status='complete'")
        other.close()
        return real(*args, **kwargs)
    fake_s3.create_multipart = racing_create
    r = client.post("/api/uploads", json=body(filename="outro.mov"), headers=auth())
    assert r.status_code == 409
    assert conn.execute("SELECT count(*) FROM uploads").fetchone()[0] == 1
    assert not fake_s3.multiparts  # o multipart criado foi abortado


def test_overlapping_upload_cannot_complete_after_other_completed(client, conn, alice, fake_s3):
    first = start(client)["upload_id"]
    put(client, first, 1, b"aaaaaaaa")                         # interrompido
    second = start(client, filename="outro.mov")["upload_id"]   # passa: o primeiro ainda não terminou
    for n, chunk in ((2, b"bbbbbbbb"), (3, b"cccc")):
        put(client, first, n, chunk)
    assert client.post(f"/api/uploads/{first}/complete", headers=auth()).status_code == 200
    conn.execute("UPDATE meetings SET status='processing'")
    conn.execute("UPDATE jobs SET status='processing'")
    for n, chunk in enumerate((b"xxxxxxxx", b"yyyyyyyy", b"zzzz"), 1):
        assert put(client, second, n, chunk).status_code == 200
    r = client.post(f"/api/uploads/{second}/complete", headers=auth())
    assert r.status_code == 409
    assert "outro arquivo" in r.json()["error"]
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "processing"
    assert conn.execute("SELECT status FROM uploads WHERE id=?", (second,)).fetchone()[0] == "aborted"
    assert not fake_s3.multiparts                               # multipart do segundo abortado
    assert not any(k.endswith("/outro.mov") for k in fake_s3.objects)


def test_overlapping_complete_conflict_rechecked_inside_transaction(client, conn, alice, fake_s3, settings):
    first = start(client)["upload_id"]
    second = start(client, filename="outro.mov")["upload_id"]
    for uid in (first, second):
        for n, chunk in enumerate((b"aaaaaaaa", b"bbbbbbbb", b"cccc"), 1):
            put(client, uid, n, chunk)
    real = fake_s3.complete_multipart

    def racing_complete(storage, key, upload_id, parts, **kwargs):
        real(storage, key, upload_id, parts, **kwargs)
        if key.endswith("/outro.mov"):                          # o primeiro termina enquanto o S3 conclui o segundo
            other = db.connect(settings.DB_PATH)
            other.execute("UPDATE uploads SET status='complete' WHERE id=?", (first,))
            other.close()
    fake_s3.complete_multipart = racing_complete
    r = client.post(f"/api/uploads/{second}/complete", headers=auth())
    assert r.status_code == 409
    assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM uploads WHERE id=?", (second,)).fetchone()[0] == "aborted"
    assert not any(k.endswith("/outro.mov") for k in fake_s3.objects)  # objeto concluído foi apagado


# ---- revisão final: Content-Length e part_size do envio ----

async def asgi_put_raw(app, path, length_header, body_bytes, key="key-a"):
    headers = [(b"authorization", f"Bearer {key}".encode()), (b"content-length", length_header)]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT", "path": path,
             "raw_path": path.encode(), "query_string": b"", "headers": headers, "client": ("1.1.1.1", 1),
             "server": ("testserver", 80), "scheme": "http", "root_path": ""}
    messages = [{"type": "http.request", "body": body_bytes, "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    out = {}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]

    await app(scope, receive, send)
    return out["status"]


def test_non_ascii_digit_content_length_is_400(settings, conn, alice, fake_s3, clock):
    app = make_app(settings, fake_s3, clock)
    uid = start(TestClient(app))["upload_id"]
    assert "²".isdigit()  # '²' (latin-1 0xB2): isdigit() mas int() falha
    status = asyncio.run(asgi_put_raw(app, f"/api/uploads/{uid}/parts/1", b"\xb2", b"x"))
    assert status == 400


def test_put_part_uses_the_uploads_own_part_size(client, conn, alice, fake_s3):
    uid = start(client)["upload_id"]           # size 20
    conn.execute("UPDATE uploads SET part_size=5 WHERE id=?", (uid,))  # aberto com outro PART_SIZE
    for n, chunk in enumerate((b"aaaaa", b"bbbbb", b"ccccc", b"ddddd"), 1):
        assert put(client, uid, n, chunk).status_code == 200, n
    assert put(client, uid, 5, b"eeeee").status_code == 400  # fora do intervalo do envio
    assert client.post(f"/api/uploads/{uid}/complete", headers=auth()).status_code == 200
    assert next(iter(fake_s3.objects.values())) == b"aaaaabbbbbcccccddddd"
