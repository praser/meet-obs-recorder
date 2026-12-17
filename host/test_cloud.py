import fcntl
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import cloud as c

NOW = datetime(2026, 12, 17, 14, 3, 22, tzinfo=timezone(timedelta(hours=-3)))
PART = 1024
KEY = "mk_super-secret-key-123"


class FakeApi:
    """In-memory server imitating server/meetcloud/api.py (part_size 1 KB)."""

    def __init__(self, part_size=PART):
        self.part_size = part_size
        self.size = None
        self.parts = {}
        self.status = "open"
        self.meeting_status = "done"
        self.calls = []
        self.events = []
        self.fail_put_after = None  # raise OSError once this many PUTs were served
        self.put_count = 0
        self.fail_all = False
        self.events_status = 200
        self.deleting = False
        self.complete_missing_once = None

    def __call__(self, method, path, headers=None, body=None):
        self.calls.append((method, path))
        if self.fail_all:
            raise OSError("rede fora")
        if method == "POST" and path == "/api/uploads":
            if self.deleting:
                return 409, {"error": "reunião está sendo apagada"}
            self.size = body["size"]
            self.start_body = body
            return 200, {"upload_id": 7, "part_size": self.part_size, "status": self.status,
                         "parts": sorted(self.parts)}
        if method == "PUT" and path.startswith("/api/uploads/7/parts/"):
            if self.fail_put_after is not None and self.put_count >= self.fail_put_after:
                raise OSError("conexão caiu")
            n = int(path.rsplit("/", 1)[1])
            data = b"".join(body.chunks())
            assert len(data) == body.length
            assert headers is None or "Authorization" not in headers
            self.put_count += 1
            self.parts[n] = data
            return 200, {"ok": True}
        if method == "POST" and path == "/api/uploads/7/complete":
            total = -(-self.size // self.part_size)
            missing = [n for n in range(1, total + 1) if n not in self.parts]
            if missing:
                return 409, {"error": "faltam partes", "missing": missing}
            self.status = "complete"
            return 200, {"status": "complete"}
        if method == "GET" and path == "/api/uploads/7":
            return 200, {"status": self.status, "parts": sorted(self.parts), "meeting_status": self.meeting_status}
        if method == "POST" and path == "/api/events":
            if self.events_status == 200:
                self.events.append(body)
            return self.events_status, {"ok": True}
        return 404, {}


class CloudTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.state = self.dir / "state"
        self.outbox = self.dir / "outbox"
        self.logs = []
        self.notes = []
        self.sleeps = []
        self.cfg = {"url": "https://meet.example.com", "key": KEY}
        self.video = self.dir / "2026-12-17 14-03 Meet abc-defg-hij.mkv"
        self.content = os.urandom(PART * 3 + 100)  # 4 parts
        self.video.write_bytes(self.content)
        self.meeting = {"id": "abc-defg-hij_2026-12-17T14:03", "room": "abc-defg-hij"}

    def tearDown(self):
        self.tmp.cleanup()

    def upload(self, api, **kw):
        return c.upload(self.video, self.meeting, self.cfg, http=api, state_dir=self.state,
                        sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append, **kw)

    def assembled(self, api):
        return b"".join(api.parts[n] for n in sorted(api.parts))

    # ---- upload ----
    def test_upload_full_and_notifies_ready(self):
        api = FakeApi()
        self.assertEqual(self.upload(api), 7)
        self.assertEqual(self.assembled(api), self.content)
        self.assertEqual(api.start_body["filename"], self.video.name)
        self.assertEqual(api.start_body["meeting"]["id"], self.meeting["id"])
        self.assertEqual(api.start_body["mac_path"], str(self.video))
        self.assertEqual(self.notes, [f"Transcrição pronta: {self.video.name}"])
        self.assertTrue(self.video.exists())

    def test_upload_sends_only_missing_parts(self):
        api = FakeApi()
        api.parts = {1: self.content[:PART], 3: self.content[2 * PART:3 * PART]}
        self.upload(api)
        puts = [p for m, p in api.calls if m == "PUT"]
        self.assertEqual(puts, ["/api/uploads/7/parts/2", "/api/uploads/7/parts/4"])
        self.assertEqual(self.assembled(api), self.content)

    def test_upload_status_complete_skips_to_complete(self):
        api = FakeApi()
        api.status = "complete"
        self.upload(api)
        self.assertFalse([1 for m, _ in api.calls if m == "PUT"])
        self.assertIn(f"Transcrição pronta: {self.video.name}", self.notes)

    def test_resume_after_crash_mid_upload(self):
        api = FakeApi()
        api.fail_put_after = 2
        with self.assertRaises(c.UploadFailed):
            self.upload(api)
        state_files = list(self.state.glob("*.json"))
        self.assertEqual(len(state_files), 1)
        self.assertEqual(json.loads(state_files[0].read_text())["parts_done"], [1, 2])
        api.fail_put_after = None
        api.calls.clear()
        self.upload(api)
        puts = [p for m, p in api.calls if m == "PUT"]
        self.assertEqual(puts, ["/api/uploads/7/parts/3", "/api/uploads/7/parts/4"])
        self.assertEqual(self.assembled(api), self.content)

    def test_network_error_keeps_state_and_notifies(self):
        api = FakeApi()
        api.fail_all = True
        with self.assertRaises(c.UploadFailed):
            self.upload(api)
        self.assertEqual(self.sleeps, [5, 15, 60, 300])
        self.assertEqual(self.notes, [f"Falha no envio: {self.video.name}"])
        self.assertTrue(self.video.exists())

    def test_deleting_meeting_is_permanent_no_retry(self):
        api = FakeApi()
        api.deleting = True
        with self.assertRaises(c.UploadFailed):
            self.upload(api)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(list(self.state.glob("*.json")), [])
        self.assertTrue(self.video.exists())

    def test_complete_missing_resends_those_parts(self):
        api = FakeApi()
        dropped = []

        def http(method, path, headers=None, body=None):
            r = api(method, path, headers, body)
            if method == "PUT" and path.endswith("/parts/2") and not dropped:
                dropped.append(1)
                api.parts.pop(2)  # server "forgot" it
            return r
        self.upload_http(http, api)
        self.assertEqual(self.assembled(api), self.content)
        self.assertEqual([p for m, p in api.calls if p.endswith("/parts/2")], ["/api/uploads/7/parts/2"] * 2)

    def upload_http(self, http, api):
        return c.upload(self.video, self.meeting, self.cfg, http=http, state_dir=self.state,
                        sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append)

    def test_poll_notifies_ready(self):
        api = FakeApi()
        statuses = ["processing", "processing", "done"]
        base = api.__call__

        def http(method, path, headers=None, body=None):
            r = base(method, path, headers, body)
            if method == "GET":
                api.meeting_status = statuses.pop(0) if statuses else "done"
                return 200, {"status": "complete", "meeting_status": api.meeting_status}
            return r
        self.upload_http(http, api)
        self.assertEqual(self.sleeps, [30, 30])
        self.assertEqual(self.notes, [f"Transcrição pronta: {self.video.name}"])

    def test_poll_notifies_failed(self):
        api = FakeApi()
        api.meeting_status = "failed"
        self.upload(api)
        self.assertEqual(self.notes, [f"Falha na transcrição: {self.video.name}"])

    # ---- events / outbox ----
    def send(self, api, event="meeting.started", data=None, now=NOW):
        return c.send_event(event, data or {"meeting": {"id": "m"}}, self.cfg, http=api,
                            outbox_dir=self.outbox, now=now, log=self.logs.append)

    def test_event_sent_directly(self):
        api = FakeApi()
        self.send(api)
        self.assertEqual(api.events, [{"event": "meeting.started", "data": {"meeting": {"id": "m"}},
                                       "timestamp": "2026-12-17T14:03:22-03:00"}])
        self.assertEqual(list(self.outbox.glob("*.json")) if self.outbox.exists() else [], [])

    def test_event_goes_to_outbox_when_offline_and_flush_resends_with_original_timestamp(self):
        api = FakeApi()
        api.fail_all = True
        self.send(api, "meeting.started")
        self.send(api, "recording.started", now=NOW + timedelta(seconds=5))
        files = sorted(self.outbox.glob("*.json"))
        self.assertEqual(len(files), 2)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertEqual(list(self.outbox.glob("*.tmp")), [])
        api.fail_all = False
        c.flush(self.cfg, http=api, outbox_dir=self.outbox, state_dir=self.state, now=NOW + timedelta(minutes=10),
                sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append)
        self.assertEqual([e["event"] for e in api.events], ["meeting.started", "recording.started"])
        self.assertEqual(api.events[0]["timestamp"], "2026-12-17T14:03:22-03:00")
        self.assertEqual(list(self.outbox.glob("*.json")), [])

    def test_failure_keeps_order_new_events_queue_behind(self):
        api = FakeApi()
        api.fail_all = True
        self.send(api, "meeting.started")
        api.fail_all = False
        self.send(api, "recording.started", now=NOW + timedelta(seconds=5))
        self.assertEqual([e["event"] for e in api.events], ["meeting.started", "recording.started"])

    def test_outbox_drops_after_7_days(self):
        api = FakeApi()
        api.fail_all = True
        self.send(api)
        api.fail_all = False
        c.flush(self.cfg, http=api, outbox_dir=self.outbox, state_dir=self.state, now=NOW + timedelta(days=7, seconds=1),
                sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append)
        self.assertEqual(api.events, [])
        self.assertEqual(list(self.outbox.glob("*.json")), [])
        self.assertTrue(any("descartado" in line for line in self.logs))

    def test_rejected_event_is_dropped_and_logged(self):
        api = FakeApi()
        api.events_status = 400
        self.send(api)
        self.assertEqual(list(self.outbox.glob("*.json")) if self.outbox.exists() else [], [])
        self.assertTrue(any("descartado" in line for line in self.logs))

    # ---- flush ----
    def test_flush_resumes_pending_upload(self):
        api = FakeApi()
        api.fail_put_after = 1
        with self.assertRaises(c.UploadFailed):
            self.upload(api)
        api.fail_put_after = None
        self.notes.clear()
        c.flush(self.cfg, http=api, outbox_dir=self.outbox, state_dir=self.state, now=NOW,
                sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append)
        self.assertEqual(self.assembled(api), self.content)
        self.assertEqual(self.notes, [f"Transcrição pronta: {self.video.name}"])

    def test_flush_lock_prevents_parallel(self):
        api = FakeApi()
        api.fail_all = True
        self.send(api)
        api.fail_all = False
        self.state.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.state / "flush.lock", os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            ran = c.flush(self.cfg, http=api, outbox_dir=self.outbox, state_dir=self.state, now=NOW,
                          sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append)
        finally:
            os.close(fd)
        self.assertFalse(ran)
        self.assertEqual(api.events, [])
        self.assertTrue(c.flush(self.cfg, http=api, outbox_dir=self.outbox, state_dir=self.state, now=NOW,
                                sleep=self.sleeps.append, notify=self.notes.append, log=self.logs.append))
        self.assertEqual(len(api.events), 1)

    # ---- config ----
    def write_env(self, text, mode=0o600):
        p = self.dir / "cloud.env"
        p.write_text(text)
        os.chmod(p, mode)
        return p

    def test_load_config_absent_is_none(self):
        self.assertIsNone(c.load_config(self.dir / "nope.env"))

    def test_load_config_reads_values(self):
        p = self.write_env(f'MEET_CLOUD_URL=https://meet.example.com/\nMEET_CLOUD_KEY="{KEY}"  # c\n')
        self.assertEqual(c.load_config(p), {"url": "https://meet.example.com", "key": KEY})

    def test_load_config_refuses_group_or_other_readable(self):
        for mode in (0o640, 0o604, 0o644):
            p = self.write_env(f"MEET_CLOUD_URL=https://x.example\nMEET_CLOUD_KEY={KEY}\n", mode)
            with self.assertRaises(c.ConfigError) as ctx:
                c.load_config(p)
            self.assertNotIn(KEY, str(ctx.exception))

    def test_load_config_requires_https_except_localhost(self):
        bad = self.write_env(f"MEET_CLOUD_URL=http://meet.example.com\nMEET_CLOUD_KEY={KEY}\n")
        with self.assertRaises(c.ConfigError):
            c.load_config(bad)
        for host in ("localhost:8000", "127.0.0.1:8000"):
            ok = self.write_env(f"MEET_CLOUD_URL=http://{host}\nMEET_CLOUD_KEY={KEY}\n")
            self.assertEqual(c.load_config(ok)["url"], f"http://{host}")

    def test_load_config_missing_key_is_error(self):
        p = self.write_env("MEET_CLOUD_URL=https://x.example\n")
        with self.assertRaises(c.ConfigError):
            c.load_config(p)

    def test_key_never_in_argv_or_log(self):
        api = FakeApi()
        api.fail_all = True
        with self.assertRaises(c.UploadFailed):
            self.upload(api)
        self.send(api)
        spawned = []
        c.spawn("upload", [str(self.video), "--meeting-json", json.dumps(self.meeting)], None,
                popen=lambda argv, **kw: spawned.append((argv, kw)))
        self.assertNotIn(KEY, " ".join(spawned[0][0]))
        self.assertFalse(any(KEY in line for line in self.logs))
        self.assertFalse(any(KEY in n for n in self.notes))
        for f in list(self.state.glob("*")) + list(self.outbox.glob("*")):
            self.assertNotIn(KEY, f.read_text())

    def test_log_shows_only_scheme_and_host(self):
        self.assertEqual(c.safe_url("https://meet.example.com/x?k=1"), "https://meet.example.com")
        api = FakeApi()
        api.fail_all = True
        with self.assertRaises(c.UploadFailed):
            self.upload(api)
        self.assertTrue(self.logs)
        self.assertFalse(any("/api/" in line for line in self.logs if "meet.example.com" in line))


class RealHttpTest(unittest.TestCase):
    """make_http against a real local HTTP server: Bearer, exact Content-Length, streaming."""

    def setUp(self):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self):
                n = int(self.headers["Content-Length"])
                body = self.rfile.read(n)
                seen.append((self.path, self.headers.get("Authorization"), n, len(body)))
                out = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n))
                seen.append((self.path, self.headers.get("Authorization"), body))
                out = json.dumps({"echo": body}).encode()
                self.send_response(409)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cfg = {"url": f"http://127.0.0.1:{self.server.server_port}", "key": KEY}
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_put_streams_with_content_length_and_bearer(self):
        f = Path(self.tmp.name) / "v"
        f.write_bytes(b"x" * 3000)
        http = c.make_http(self.cfg)
        status, data = http("PUT", "/api/uploads/1/parts/1", None, c.PartReader(f, 1000, 2000, chunk=300))
        self.assertEqual((status, data), (200, {"ok": True}))
        self.assertEqual(self.seen, [("/api/uploads/1/parts/1", f"Bearer {KEY}", 2000, 2000)])

    def test_post_json_returns_status_and_body(self):
        http = c.make_http(self.cfg)
        status, data = http("POST", "/api/uploads", None, {"a": 1})
        self.assertEqual((status, data), (409, {"echo": {"a": 1}}))

    def test_part_reader_never_loads_whole_part(self):
        f = Path(self.tmp.name) / "v"
        f.write_bytes(b"y" * 5000)
        sizes = [len(ch) for ch in c.PartReader(f, 0, 5000, chunk=2048).chunks()]
        self.assertEqual(sizes, [2048, 2048, 904])


if __name__ == "__main__":
    unittest.main()
