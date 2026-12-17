import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import webhooks as w

NOW = datetime(2026, 12, 17, 14, 3, 22, tzinfo=timezone(timedelta(hours=-3)))


class Sender:
    def __init__(self, statuses):
        self.statuses, self.calls = list(statuses), []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, body, timeout))
        status = self.statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        return status


class WebhooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config = self.dir / "webhooks.json"
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, cfg):
        self.config.write_text(json.dumps(cfg))

    def test_payload_has_event_timestamp_and_data(self):
        p = w.build_payload("meeting.started", {"meeting": {"room": "abc-defg-hij"}}, now=NOW)
        self.assertEqual(p, {"event": "meeting.started", "timestamp": "2026-12-17T14:03:22-03:00",
                             "meeting": {"room": "abc-defg-hij"}})

    def test_matching_hooks(self):
        cfg = {"webhooks": [{"url": "a", "events": ["*"]}, {"url": "b", "events": ["recording.finished"]}, {"url": "c"}]}
        self.assertEqual([h["url"] for h in w.matching_hooks(cfg, "recording.finished")], ["a", "b"])
        self.assertEqual([h["url"] for h in w.matching_hooks(cfg, "meeting.started")], ["a"])

    def test_signed_headers(self):
        body = b'{"event":"x"}'
        h = w.signed_headers({"headers": {"Authorization": "Bearer t"}, "secret": "s3cr3t"}, body)
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(h["Authorization"], "Bearer t")
        self.assertEqual(h["X-Meet-Signature"], "sha256=" + hmac.new(b"s3cr3t", body, hashlib.sha256).hexdigest())
        self.assertNotIn("X-Meet-Signature", w.signed_headers({}, body))

    def test_deliver_retries_then_succeeds(self):
        send, sleeps = Sender([500, OSError("down"), 204]), []
        ok = w.deliver({"url": "https://x/h", "headers": {"X-A": "1"}}, b"{}", event="e", send=send,
                       sleep=sleeps.append, log=self.logs.append)
        self.assertTrue(ok)
        self.assertEqual(sleeps, [2, 8])
        method, url, headers, body, timeout = send.calls[0]
        self.assertEqual((method, url, headers["X-A"], timeout), ("POST", "https://x/h", "1", 10))

    def test_deliver_uses_configured_method_and_stops_on_success(self):
        send = Sender([200])
        w.deliver({"url": "u", "method": "PUT"}, b"{}", event="e", send=send, sleep=lambda s: None, log=self.logs.append)
        self.assertEqual(len(send.calls), 1)
        self.assertEqual(send.calls[0][0], "PUT")

    def test_final_failure_logged_without_secrets(self):
        send = Sender([500, 502, 503])
        ok = w.deliver({"url": "https://x/h", "headers": {"Authorization": "Bearer TOKEN"}, "secret": "SEGREDO"},
                       b"{}", event="recording.finished", send=send, sleep=lambda s: None, log=self.logs.append)
        self.assertFalse(ok)
        line = " ".join(self.logs)
        self.assertIn("https://x ", line)
        self.assertNotIn("https://x/h", line)
        self.assertIn("recording.finished", line)
        self.assertIn("503", line)
        self.assertNotIn("TOKEN", line)
        self.assertNotIn("SEGREDO", line)

    def test_failure_log_hides_url_path_and_query(self):
        url = "https://hooks.slack.com/services/T000/B000/SECRETTOKEN?sig=QUERYSECRET"
        send = Sender([OSError(f"cannot reach {url}")] * 3)
        w.deliver({"url": url}, b"{}", event="e", send=send, sleep=lambda s: None, log=self.logs.append)
        line = " ".join(self.logs)
        self.assertIn("https://hooks.slack.com", line)
        self.assertNotIn("SECRETTOKEN", line)
        self.assertNotIn("QUERYSECRET", line)

    def test_log_file_is_private(self):
        original = w.LOG_PATH
        w.LOG_PATH = self.dir / "logs" / "webhooks.log"
        try:
            w.log_line("x")
            self.assertEqual(w.LOG_PATH.stat().st_mode & 0o777, 0o600)
        finally:
            w.LOG_PATH = original

    def test_emit_sends_to_matching_hooks(self):
        self.write({"webhooks": [{"url": "u1", "events": ["*"]}, {"url": "u2", "events": ["other"]}]})
        send = Sender([200])
        w.emit("meeting.started", {"meeting": None}, config_path=self.config, now=NOW, send=send,
               sleep=lambda s: None, log=self.logs.append)
        self.assertEqual([c[1] for c in send.calls], ["u1"])
        self.assertEqual(json.loads(send.calls[0][3])["event"], "meeting.started")

    def test_missing_or_invalid_config_sends_nothing(self):
        send = Sender([])
        w.emit("e", {}, config_path=self.dir / "nope.json", send=send, sleep=lambda s: None, log=self.logs.append)
        self.config.write_text("{ invalid")
        w.emit("e", {}, config_path=self.config, send=send, sleep=lambda s: None, log=self.logs.append)
        self.assertEqual(send.calls, [])
        self.assertTrue(any("inválido" in l for l in self.logs))

    def test_spawn_emit_detached_with_data_on_stdin(self):
        calls = []

        class FakeProc:
            def __init__(self, argv, **kw):
                calls.append((argv, kw))
                self.stdin = self

            def write(self, data):
                calls.append(data)

            def close(self):
                pass

        w.spawn_emit("recording.started", {"a": 1}, popen=FakeProc)
        argv, kw = calls[0]
        self.assertEqual(argv[1:], [str(Path(w.__file__).resolve()), "emit", "recording.started"])
        self.assertTrue(kw["start_new_session"])
        self.assertEqual(json.loads(calls[1]), {"a": 1})

    def test_cli_delivers_to_real_http_server(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((dict(self.headers), body))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.write({"webhooks": [{"url": f"http://127.0.0.1:{server.server_port}/hook", "events": ["*"], "secret": "k"}]})
        env = {**os.environ, "MEET_WEBHOOKS_CONFIG": str(self.config), "HOME": str(self.dir)}
        subprocess.run([sys.executable, w.__file__, "emit", "meeting.finished"], input=b'{"meeting": {"room": "r"}}',
                       env=env, check=True, timeout=20)
        server.shutdown()
        headers, body = received[0]
        self.assertEqual(json.loads(body)["meeting"], {"room": "r"})
        self.assertEqual(headers["X-Meet-Signature"], "sha256=" + hmac.new(b"k", body, hashlib.sha256).hexdigest())


if __name__ == "__main__":
    unittest.main()
