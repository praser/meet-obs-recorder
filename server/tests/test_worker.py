import json
import os

import pytest

from meetcloud import api, db, links, worker

NOW = 1_800_000_000
KEY = "u/1/room_2026-12-17T10:00/2026-12-17 10-00 Meet abc-defg-hij.mov"
OK_EVENTS = ["audio_extraction.started", "audio_extraction.finished", "transcription.started",
             "transcription.finished", "upload.started", "upload.finished", "upload.started",
             "upload.finished", "processing.finished"]


class FakeSteps:
    def __init__(self, *, fail_extract=False, fail_transcribe=False, detected="pt"):
        self.fail_extract, self.fail_transcribe, self.detected = fail_extract, fail_transcribe, detected
        self.calls = []
        self.dirs = []

    def extract_audio(self, video, audio, extra=()):
        self.calls.append(("extract", open(video, "rb").read()))
        self.dirs.append(os.path.dirname(audio))
        if self.fail_extract:
            raise RuntimeError("ffmpeg falhou secret-token")
        open(audio, "wb").write(b"AUDIO")

    def detect_language(self, audio):
        self.calls.append(("detect",))
        return self.detected

    def transcribe(self, audio, part, language):
        self.calls.append(("transcribe", language))
        if self.fail_transcribe:
            raise RuntimeError("Speaches fora do ar")
        open(part, "w").write("olá mundo")


class FakeLinks:
    def make(self, user_id, key, *, now):
        return f"http://testserver/d/{user_id}:{key}"


@pytest.fixture
def user(conn):
    conn.execute("INSERT INTO users(id, email, created_at) VALUES (1, 'a@x.com', ?)", (NOW,))
    return 1


def add_job(conn, meeting_id="room_2026-12-17T10:00", key=KEY, user_id=1, status="queued", attempts=0):
    conn.execute("INSERT INTO meetings(id, user_id, room, url, mac_path, status, created_at) "
                 "VALUES (?,?,?,?,?,?,?)",
                 (meeting_id, user_id, "abc-defg-hij", "https://meet.google.com/abc-defg-hij",
                  "/Users/me/Movies/x.mov", "processing" if status == "processing" else "queued", NOW))
    conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, status, updated_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (user_id, meeting_id, key, "x", 5, 5, "complete", NOW))
    return conn.execute("INSERT INTO jobs(user_id, meeting_id, status, attempts, updated_at) VALUES (?,?,?,?,?)",
                        (user_id, meeting_id, status, attempts, NOW)).lastrowid


def job_row(conn, job_id):
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def add_hook(conn):
    conn.execute("INSERT INTO webhooks(user_id, url) VALUES (1, 'https://h.example/x')")


def events(conn):
    return [(d["event"], json.loads(d["body"])) for d in conn.execute("SELECT * FROM deliveries ORDER BY id")]


def run(conn, settings, fake_s3, steps, job_id, now=NOW):
    worker.process(conn, settings, job_row(conn, job_id), s3=fake_s3, steps=steps, links=FakeLinks(), now=now)


def setup(conn, fake_s3, **kw):
    add_hook(conn)
    job_id = add_job(conn, **kw)
    fake_s3.objects[KEY] = b"VIDEO"
    return job_id


def test_happy_path_events_and_payload(settings, conn, fake_s3, user):
    job_id = setup(conn, fake_s3)
    steps = FakeSteps()
    run(conn, settings, fake_s3, steps, job_id)
    evs = events(conn)
    assert [e for e, _ in evs] == OK_EVENTS
    assert [b["upload"]["file"] for e, b in evs if e.startswith("upload.")] == ["audio", "audio", "transcript", "transcript"]
    final = evs[-1][1]
    assert final["files"]["video"] == {"path": "/Users/me/Movies/x.mov", "url": f"http://testserver/d/1:{KEY}"}
    assert final["files"]["audio"]["path"] is None and final["files"]["transcript"]["path"] is None
    base = KEY.rpartition(".")[0]
    assert final["files"]["audio"]["url"] == f"http://testserver/d/1:{base}.m4a"
    assert final["files"]["transcript"]["url"] == f"http://testserver/d/1:{base}.txt"
    assert final["transcription"] == {"language": "pt", "model": settings.STT_MODEL}
    assert final["meeting"] == {"id": "room_2026-12-17T10:00", "room": "abc-defg-hij",
                                "url": "https://meet.google.com/abc-defg-hij"}
    assert fake_s3.objects[base + ".m4a"] == b"AUDIO"
    assert fake_s3.objects[base + ".txt"] == "olá mundo".encode()
    assert fake_s3.content_types[base + ".m4a"] == "audio/mp4"
    assert fake_s3.content_types[base + ".txt"] == "text/plain; charset=utf-8"
    assert links.object_key(conn, 1, "room_2026-12-17T10:00", "audio") == base + ".m4a"
    assert links.object_key(conn, 1, "room_2026-12-17T10:00", "transcript") == base + ".txt"
    meeting = conn.execute("SELECT status, language FROM meetings").fetchone()
    assert tuple(meeting) == ("done", "pt")
    assert job_row(conn, job_id)["status"] == "done"
    assert steps.calls[0] == ("extract", b"VIDEO")
    assert not os.path.exists(os.path.join(settings.TMP_DIR, str(job_id)))


def test_user_language_overrides_detection(settings, conn, fake_s3, user):
    conn.execute("UPDATE users SET language='english'")
    job_id = setup(conn, fake_s3)
    steps = FakeSteps(detected="pt")
    run(conn, settings, fake_s3, steps, job_id)
    assert ("detect",) not in steps.calls
    assert ("transcribe", "en") in steps.calls
    assert events(conn)[-1][1]["transcription"]["language"] == "en"
    assert conn.execute("SELECT language FROM meetings").fetchone()[0] == "en"


def test_detected_language_is_passed_to_transcribe(settings, conn, fake_s3, user):
    job_id = setup(conn, fake_s3)
    steps = FakeSteps(detected="portuguese")
    run(conn, settings, fake_s3, steps, job_id)
    assert ("transcribe", "pt") in steps.calls


def test_extract_failure_emits_failed_and_counts_attempt(settings, conn, fake_s3, user, caplog):
    job_id = setup(conn, fake_s3)
    run(conn, settings, fake_s3, FakeSteps(fail_extract=True), job_id)
    evs = events(conn)
    assert [e for e, _ in evs] == ["audio_extraction.started", "audio_extraction.failed"]
    assert "secret-token" not in json.dumps(evs)
    assert "error" in evs[-1][1] and "secret-token" not in caplog.text
    row = job_row(conn, job_id)
    assert (row["status"], row["attempts"]) == ("queued", 1)
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "queued"


def test_transcription_failure_emits_failed(settings, conn, fake_s3, user):
    job_id = setup(conn, fake_s3)
    run(conn, settings, fake_s3, FakeSteps(fail_transcribe=True), job_id)
    assert [e for e, _ in events(conn)][-1] == "transcription.failed"
    assert job_row(conn, job_id)["attempts"] == 1
    assert not any(k.endswith((".m4a", ".txt")) for k in fake_s3.objects)


def test_three_failures_mark_failed_no_retry(settings, conn, fake_s3, user):
    job_id = setup(conn, fake_s3)
    steps = FakeSteps(fail_extract=True)
    for n in range(3):
        assert worker.run_once(conn, settings, s3=fake_s3, steps=steps, links=FakeLinks(), now=NOW + n * 10_000)
    row = job_row(conn, job_id)
    assert (row["status"], row["attempts"]) == ("failed", 3)
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "failed"
    assert worker.run_once(conn, settings, s3=fake_s3, steps=steps, links=FakeLinks(), now=NOW + 99_999) is False
    assert len([c for c in steps.calls if c[0] == "extract"]) == 3


def test_running_job_requeued_on_start(settings, conn, fake_s3, user):
    job_id = add_job(conn, status="processing")
    worker.recover(conn, now=NOW)
    row = job_row(conn, job_id)
    assert (row["status"], row["attempts"]) == ("queued", 1)
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "queued"


def test_job_crashing_worker_repeatedly_ends_failed(settings, conn, fake_s3, user):
    job_id = add_job(conn, status="processing", attempts=2)
    worker.recover(conn, now=NOW)
    assert job_row(conn, job_id)["status"] == "failed"
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "failed"


def test_tmp_dir_removed_on_failure(settings, conn, fake_s3, user):
    job_id = setup(conn, fake_s3)
    steps = FakeSteps(fail_transcribe=True)
    run(conn, settings, fake_s3, steps, job_id)
    assert steps.dirs == [os.path.join(settings.TMP_DIR, str(job_id))]
    assert not os.path.exists(steps.dirs[0])


def test_one_job_at_a_time_oldest_first(settings, conn, fake_s3, user):
    first = add_job(conn, "m1", key="u/1/m1/a.mov")
    second = add_job(conn, "m2", key="u/1/m2/b.mov")
    fake_s3.objects["u/1/m1/a.mov"] = b"A"
    fake_s3.objects["u/1/m2/b.mov"] = b"B"
    steps = FakeSteps()
    assert worker.run_once(conn, settings, s3=fake_s3, steps=steps, links=FakeLinks(), now=NOW)
    assert job_row(conn, first)["status"] == "done"
    assert job_row(conn, second)["status"] == "queued"
    assert [c for c in steps.calls if c[0] == "extract"] == [("extract", b"A")]


def test_claim_is_atomic(settings, conn, user):
    job_id = add_job(conn)
    other = db.connect(settings.DB_PATH)
    first = worker.claim(conn, now=NOW)
    assert first["id"] == job_id
    assert worker.claim(other, now=NOW) is None
    other.close()
    assert job_row(conn, job_id)["status"] == "processing"
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "processing"


def test_missing_video_counts_attempt(settings, conn, fake_s3, user):
    job_id = add_job(conn)  # objeto não existe no bucket
    run(conn, settings, fake_s3, FakeSteps(), job_id)
    assert job_row(conn, job_id)["attempts"] == 1


def test_status_index_exists(conn):
    names = [r["name"] for r in conn.execute("PRAGMA index_list(jobs)")]
    assert "jobs_status_idx" in names


def test_tick_runs_cleanup_hourly(settings, conn, fake_s3, user):
    calls = []
    state = worker.State()
    kwargs = dict(s3=fake_s3, steps=FakeSteps(), links=FakeLinks(),
                  cleanup=lambda c, s3, *, now, storage: calls.append((now, storage)))
    worker.tick(conn, settings, state, now=NOW, **kwargs)
    worker.tick(conn, settings, state, now=NOW + 60, **kwargs)
    worker.tick(conn, settings, state, now=NOW + 3600, **kwargs)
    assert calls == [(NOW, settings.storage), (NOW + 3600, settings.storage)]


def test_cleanup_stale_uploads_real_signature(settings, conn, fake_s3, user, caplog):
    conn.execute("INSERT INTO meetings(id, user_id, created_at) VALUES ('old', 1, ?)", (NOW,))
    upload_id = fake_s3.create_multipart(settings.storage, "u/1/old/v.mov")
    conn.execute("INSERT INTO uploads(user_id, meeting_id, key, s3_upload_id, size, part_size, status, updated_at) "
                 "VALUES (1,'old','u/1/old/v.mov',?,5,5,'open',?)", (upload_id, NOW - 8 * 86400))
    worker.tick(conn, settings, worker.State(), now=NOW, s3=fake_s3, steps=FakeSteps(), links=FakeLinks())
    assert "limpeza de envios falhou" not in caplog.text
    assert upload_id not in fake_s3.multiparts
    assert conn.execute("SELECT status FROM uploads").fetchone()[0] == "aborted"


def test_retry_backoff_and_other_jobs_still_run(settings, conn, fake_s3, user):
    first = add_job(conn, "m1", key="u/1/m1/a.mov")
    second = add_job(conn, "m2", key="u/1/m2/b.mov")
    fake_s3.objects["u/1/m1/a.mov"] = b"A"
    fake_s3.objects["u/1/m2/b.mov"] = b"B"
    kw = dict(s3=fake_s3, links=FakeLinks())
    assert worker.run_once(conn, settings, steps=FakeSteps(fail_extract=True), now=NOW, **kw)
    assert job_row(conn, first)["next_at"] == NOW + 60
    assert worker.run_once(conn, settings, steps=FakeSteps(), now=NOW + 1, **kw)  # o outro segue
    assert job_row(conn, second)["status"] == "done"
    assert worker.run_once(conn, settings, steps=FakeSteps(), now=NOW + 59, **kw) is False
    assert worker.run_once(conn, settings, steps=FakeSteps(fail_extract=True), now=NOW + 60, **kw)
    assert job_row(conn, first)["next_at"] == NOW + 660
    assert worker.run_once(conn, settings, steps=FakeSteps(), now=NOW + 659, **kw) is False
    assert worker.run_once(conn, settings, steps=FakeSteps(), now=NOW + 660, **kw)
    assert job_row(conn, first)["status"] == "done"


def test_recover_keeps_next_at_now(settings, conn, user):
    job_id = add_job(conn, status="processing")
    worker.recover(conn, now=NOW)
    assert job_row(conn, job_id)["next_at"] == NOW


def test_unsupported_fixed_language_falls_back_to_detection(settings, conn, fake_s3, user, caplog):
    conn.execute("UPDATE users SET language='klingon-xyz'")
    job_id = setup(conn, fake_s3)
    steps = FakeSteps(detected="pt")
    run(conn, settings, fake_s3, steps, job_id)
    assert ("detect",) in steps.calls and ("transcribe", "pt") in steps.calls
    assert "idioma fixo não suportado" in caplog.text and "klingon" not in caplog.text
    assert job_row(conn, job_id)["status"] == "done"


def test_supported_fixed_language_code_used_as_is(settings, conn, fake_s3, user):
    conn.execute("UPDATE users SET language='es'")
    job_id = setup(conn, fake_s3)
    steps = FakeSteps()
    run(conn, settings, fake_s3, steps, job_id)
    assert ("detect",) not in steps.calls and ("transcribe", "es") in steps.calls


def test_unexpected_error_in_reads_requeues_job(settings, conn, fake_s3, user):
    job_id = add_job(conn)

    class Boom:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, *args):
            if sql.startswith("SELECT * FROM meetings"):
                raise RuntimeError("db busy")
            return self.inner.execute(sql, *args)

    assert worker.run_once(Boom(conn), settings, s3=fake_s3, steps=FakeSteps(), links=FakeLinks(), now=NOW)
    row = job_row(conn, job_id)
    assert (row["status"], row["attempts"]) == ("queued", 1)


def test_hooks_pump_calls_run_due_until_stopped(settings, conn):
    import threading

    stop = threading.Event()
    seen = []

    def fake_run_due(c, s, *, now):
        seen.append(now)
        stop.set()

    worker.hooks_pump(settings, stop, clock=lambda: 42, run_due=fake_run_due)
    assert seen == [42]


def test_loop_processes_then_sleeps(settings, conn, fake_s3, user):
    job_id = add_job(conn)
    fake_s3.objects[KEY] = b"VIDEO"
    slept = []
    import threading
    stop = threading.Event()

    def sleep(n):
        slept.append(n)
        stop.set()

    worker.loop(settings, clock=lambda: NOW, sleep=sleep, stop=stop, s3=fake_s3, steps=FakeSteps(),
                links=FakeLinks(), start_hooks=False)
    assert job_row(conn, job_id)["status"] == "done"
    assert slept == [worker.POLL_SECONDS]


def test_tick_prunes_finished_deliveries_older_than_7_days(settings, conn, fake_s3, user):
    add_hook(conn)
    day = 86400
    rows = [("done", NOW - 7 * day - 1), ("failed", NOW - 8 * day), ("done", NOW - 7 * day + 60),
            ("pending", NOW - 30 * day), ("failed", NOW - day)]
    for status, created in rows:
        conn.execute("INSERT INTO deliveries(user_id, webhook_id, event, body, status, created_at) "
                     "VALUES (1, 1, 'e', '{}', ?, ?)", (status, created))
    state = worker.State()
    kwargs = dict(s3=fake_s3, steps=FakeSteps(), links=FakeLinks(), cleanup=lambda *a, **k: None)
    worker.tick(conn, settings, state, now=NOW, **kwargs)
    left = sorted(tuple(r) for r in conn.execute("SELECT status, created_at FROM deliveries"))
    assert left == sorted([("done", NOW - 7 * day + 60), ("pending", NOW - 30 * day), ("failed", NOW - day)])


def test_tick_prune_failure_does_not_stop_jobs(settings, conn, fake_s3, user, monkeypatch, caplog):
    job_id = setup(conn, fake_s3)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(worker.hooks, "prune_deliveries", boom)
    assert worker.tick(conn, settings, worker.State(), now=NOW, s3=fake_s3, steps=FakeSteps(), links=FakeLinks(),
                       cleanup=lambda *a, **k: None)
    assert job_row(conn, job_id)["status"] == "done"
    assert "limpeza de entregas falhou" in caplog.text
